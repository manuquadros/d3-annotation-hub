"""D3TextDB class and methods to interact with the database."""

import fcntl
import hashlib
import json
import os
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import UUID

import bcrypt
import pysqlite3
from sqlalchemy import (
    case,
    column,
    create_engine,
    event,
    exists,
    func,
    literal_column,
    or_,
    select,
    text,
    update,
)
from sqlalchemy import delete as sa_delete
from sqlalchemy import label as sa_label
from sqlalchemy import table as sa_table
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateTable
from sqlmodel import SQLModel, col

from .owl import ParsedProperty, ParsedTriple
from .schema import (
    AnnotationSnapshot,
    AnnotationState,
    AnnotatorSnapshot,
    BodyFormat,
    CuratedAnnotation,
    CuratedAnnotationPointer,
    CuratedAnnotationRelation,
    CurationDecision,
    Entity,
    EntityAnnotation,
    EntityName,
    Name,
    Ontology,
    OntologyProperty,
    PdfIngestJob,
    PdfIngestStatus,
    PdfJobProject,
    Pointer,
    Project,
    ProjectMembership,
    ProjectOntology,
    ProjectReference,
    ProposedProperty,
    Reference,
    ReferenceAnnotation,
    Relation,
    SnapshotPointer,
    SnapshotRelation,
    StatePointer,
    StateRelation,
    Triple,
    User,
    UserAuth,
    UserLastProject,
    UserRelationReference,
    Verdict,
)


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode(
        "utf-8"
    )


def _new_id(pk: int | None) -> int:
    """Unwrap an ``INSERT … RETURNING`` primary key, which is never NULL."""
    if pk is None:
        raise RuntimeError("INSERT ... RETURNING produced no primary key")
    return pk


def _content_hash(pointers: list[Pointer], relations: list[Relation]) -> str:
    """Compute a deterministic SHA-256 hash of the annotation content."""
    pointer_data = sorted(
        (p.entity_id, p.field, p.offset, p.length) for p in pointers
    )
    relation_data = sorted(
        (r.predicate, r.subject, r.object) for r in relations
    )
    payload = json.dumps(
        {"pointers": pointer_data, "relations": relation_data}, sort_keys=True
    )
    return hashlib.sha256(payload.encode()).hexdigest()


class OntologyInUseError(Exception):
    """Raised when an ontology cannot be deleted because annotations exist
    that reference its entities."""


def fts_match_expression(query: str) -> str | None:
    """Build an FTS5 MATCH expression from a free-text query.

    Each token (a maximal run of word characters, matching the unicode61
    tokenizer that backs ``name_fts``) becomes a quoted prefix term
    (``"tok"*``) so partial words match as the user types; tokens are ANDed
    together. Quoting neutralises FTS5 query operators. Returns ``None`` when
    the query contains no usable tokens (e.g. only punctuation), for which the
    caller should treat the search as empty.
    """
    tokens = re.findall(r"\w+", query.lower())
    if not tokens:
        return None
    return " ".join(f'"{tok}"*' for tok in tokens)


class DuplicateCurieError(Exception):
    """Raised when renaming an entity to a CURIE that already exists, which
    would violate the ``entity.curie`` UNIQUE constraint."""


# SQLite caps bound parameters per statement (32766 since 3.32); stay well
# under so a multi-row insert / expanded IN clause never overflows. The bulk
# loaders below build one statement per chunk of this many *parameters*.
_MAX_SQL_VARIABLES = 20000

# How long a connection waits for a lock another writer holds before giving
# up with SQLITE_BUSY. This is also pysqlite's own connect() default, spelled
# out so the value is chosen at the engine instead of inherited invisibly.
# Writes here are single statements that finish in milliseconds, so the wait
# swallows a queue of them while staying well under the 30s gunicorn worker
# timeout: a bulk import that holds the lock for minutes still fails fast
# rather than pinning a web worker behind it.
_BUSY_TIMEOUT_MS = 5000


@contextmanager
def _schema_lock(path: os.PathLike[str] | None) -> Iterator[None]:
    """Hold an advisory lock over the schema setup for ``path``.

    Every step of that setup is check-then-act against the SQLite catalogue,
    and the DDL it then emits -- ``CREATE TABLE``, ``CREATE INDEX``, ``ALTER
    TABLE ADD COLUMN`` -- raises rather than yielding when the object is
    already there, so two processes opening the same database cold both pass
    the check and the loser's statement fails. SQLite's own write lock cannot
    close that window: the checks are reads, which take no write lock, and the
    FK rebuild has to be a transaction of its own, so the sequence cannot be
    one. The lock therefore lives in a file beside the database, and the
    kernel drops it however the process exits.

    An in-memory database is private to this process: nothing to serialise
    against, and no file to put a lock beside.
    """
    if path is None:
        yield
        return
    with open(f"{path}-schema.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


# A JSON-ready row of scalars handed to the API layer.
type Row = dict[str, str | int | None]


def _chunks[T](seq: list[T], size: int) -> Iterator[list[T]]:
    """Yield successive ``size``-length slices of ``seq`` (size >= 1)."""
    size = max(1, size)
    for start in range(0, len(seq), size):
        yield seq[start : start + size]


def _fk_insertion_order(
    models: Iterable[type[SQLModel]],
) -> list[type[SQLModel]]:
    """Sort ``models`` so foreign-key parents come before their children.

    ``metadata.sorted_tables`` is topologically sorted on the foreign keys
    declared in :mod:`~d3textdb.schema`, so following it guarantees a
    referenced row is written before whatever points at it. A model with no
    table in that metadata raises here instead of being skipped.
    """
    rank = {
        table: position
        for position, table in enumerate(SQLModel.metadata.sorted_tables)
    }

    def rank_of(model: type[SQLModel]) -> int:
        table = getattr(model, "__table__", None)
        if table not in rank:
            raise TypeError(
                f"{model.__name__} has no table in the schema metadata "
                "and cannot be stored."
            )
        return rank[table]

    return sorted(models, key=rank_of)


class D3TextDB:
    def __init__(
        self,
        path: os.PathLike[str] | None = None,
        echo: bool = False,  # noqa: FBT001, FBT002
    ) -> None:
        """Initialize the database layer.

        :param path: Location of the database file. If not provided, start an
            in-memory database.
        :param echo: Flag determining whether to output the SQL commands
            generated by SQLAlchemy.
        """
        if path:
            self.engine = create_engine(
                f"sqlite+pysqlite:///{path}", module=pysqlite3, echo=echo
            )
        else:
            self.engine = create_engine(
                "sqlite+pysqlite://",
                echo=echo,
                connect_args={"check_same_thread": False},
                poolclass=StaticPool,
                module=pysqlite3,
            )

        # busy_timeout is per-connection, so it belongs on the connect hook
        # rather than in one-off setup; it governs writer against writer. WAL
        # is the other half, and not interchangeable: it is what stops a
        # writer locking out every reader for the length of its commit, which
        # the default rollback journal does. journal_mode is a property of
        # the file, so the in-memory database is left on its own mode.
        pragmas = (
            f"pragma foreign_keys=ON; pragma busy_timeout={_BUSY_TIMEOUT_MS};"
        )
        if path:
            pragmas += " pragma journal_mode=WAL;"

        event.listen(
            self.engine,
            "connect",
            lambda dbapi_con, _: dbapi_con.executescript(pragmas),
        )
        with _schema_lock(path):
            SQLModel.metadata.create_all(self.engine)
            self._migrate_fk_on_update_cascade()
            self._migrate_reference_body_format()
            self._migrate_pdf_queue_index()
            self._migrate_pdf_job_filename()
            self._migrate_pdf_job_progress()
            self._migrate_project_curators_annotate()
            self._migrate_user_email_unique()
            self._setup_fts()

    def __del__(self) -> None:
        self.engine.dispose()

    def _setup_fts(self) -> None:
        """Create the FTS5 virtual table and sync triggers for the Name
        table."""
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS name_fts "
                    "USING fts5(label, content='name', content_rowid='id')"
                )
            )
        self._create_fts_triggers()

    def _create_fts_triggers(self) -> None:
        """Create the row-level triggers that keep ``name_fts`` in sync.

        Kept separate from the table creation so the bulk loaders can drop the
        triggers around a large import and rebuild the index once, instead of
        paying per-row trigger cost for millions of rows.
        """
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TRIGGER IF NOT EXISTS name_ai "
                    "AFTER INSERT ON name BEGIN "
                    "INSERT INTO name_fts(rowid, label) "
                    "VALUES (new.id, new.label); "
                    "END"
                )
            )
            conn.execute(
                text(
                    "CREATE TRIGGER IF NOT EXISTS name_au "
                    "AFTER UPDATE ON name BEGIN "
                    "INSERT INTO name_fts(name_fts, rowid, label) "
                    "VALUES ('delete', old.id, old.label); "
                    "INSERT INTO name_fts(rowid, label) "
                    "VALUES (new.id, new.label); "
                    "END"
                )
            )
            conn.execute(
                text(
                    "CREATE TRIGGER IF NOT EXISTS name_ad "
                    "AFTER DELETE ON name BEGIN "
                    "INSERT INTO name_fts(name_fts, rowid, label) "
                    "VALUES ('delete', old.id, old.label); "
                    "END"
                )
            )

    def _drop_fts_triggers(self) -> None:
        """Drop the ``name_fts`` sync triggers (paired with a later rebuild)."""
        with self.engine.begin() as conn:
            for trig in ("name_ai", "name_au", "name_ad"):
                conn.execute(text(f"DROP TRIGGER IF EXISTS {trig}"))

    @contextmanager
    def _fts_bulk_reindex(self) -> Iterator[None]:
        """Suppress the per-row FTS triggers for a bulk write, rebuild
        once after.

        Drops the sync triggers on entry so a large import/delete doesn't pay
        per-row trigger cost, then on exit (even on error) recreates them and
        rebuilds ``name_fts`` from the Name table so the index reflects whatever
        was committed. Triggers are recreated *before* the rebuild so a
        concurrent single-row write during the rebuild is still indexed.
        """
        self._drop_fts_triggers()
        try:
            yield
        finally:
            self._create_fts_triggers()
            self.rebuild_fts()

    def _migrate_fk_on_update_cascade(self) -> None:
        """Rebuild tables whose ``entity.curie`` FK predates ON UPDATE CASCADE.

        Older databases were created with SQLite's default (NO ACTION), which
        forced curie renames to disable FK enforcement. Rebuild those tables so
        a rename cascades with enforcement left on. Idempotent: a no-op once the
        FKs already cascade, so it costs one PRAGMA read per startup on
        already-migrated (and freshly created) databases.
        """
        for table in ("pointer", "relation"):
            if self._entity_fk_needs_cascade(table):
                self._rebuild_table_from_metadata(table)

    def _migrate_reference_body_format(self) -> None:
        """Add ``reference.body_format`` to databases predating the column.

        ``create_all`` creates missing tables, never missing columns, so a
        column added to an existing model needs its own step. Every body
        written before this column existed came from PMC, so the DDL default
        backfills them all correctly and no separate pass is needed.
        """
        with self.engine.begin() as conn:
            columns = conn.exec_driver_sql(
                "PRAGMA table_info('reference')"
            ).fetchall()
            # PRAGMA columns: cid, name, type, notnull, dflt_value, pk
            if any(row[1] == "body_format" for row in columns):
                return
            column = SQLModel.metadata.tables["reference"].c.body_format
            sql_type = column.type.compile(self.engine.dialect)
            conn.exec_driver_sql(
                "ALTER TABLE reference ADD COLUMN body_format "
                f"{sql_type} NOT NULL DEFAULT '{BodyFormat.jats.value}'"
            )

    def _migrate_pdf_queue_index(self) -> None:
        """Add the ingest queue's index to databases that predate it.

        ``create_all`` skips a table it already finds — indexes included — so
        an index added to an existing model needs its own step. Built from the
        model's own metadata so the definition keeps one home.
        """
        table = SQLModel.metadata.tables["pdf_ingest_job"]
        with self.engine.begin() as conn:
            for index in table.indexes:
                index.create(conn, checkfirst=True)

    def _migrate_pdf_job_filename(self) -> None:
        """Add ``pdf_job_project.filename`` to databases predating it.

        ``create_all`` creates missing tables, never missing columns, so a
        column added to an existing model needs its own step. Nullable with no
        backfill: subscriptions written before the column existed never
        recorded a name, and there is nowhere left to recover one from.
        """
        with self.engine.begin() as conn:
            columns = conn.exec_driver_sql(
                "PRAGMA table_info('pdf_job_project')"
            ).fetchall()
            # PRAGMA columns: cid, name, type, notnull, dflt_value, pk
            if any(row[1] == "filename" for row in columns):
                return
            column = SQLModel.metadata.tables["pdf_job_project"].c.filename
            sql_type = column.type.compile(self.engine.dialect)
            conn.exec_driver_sql(
                f"ALTER TABLE pdf_job_project ADD COLUMN filename {sql_type}"
            )

    def _migrate_pdf_job_progress(self) -> None:
        """Add ``pdf_ingest_job.pages_total``/``pages_done`` to older databases.

        ``create_all`` creates missing tables, never missing columns, so
        columns added to an existing model need their own step. No backfill:
        a job already ``done``/``failed`` has nothing left to report progress
        on, and a ``pending``/``leased`` one is picked up by the worker's next
        write.
        """
        table = SQLModel.metadata.tables["pdf_ingest_job"]
        with self.engine.begin() as conn:
            columns = conn.exec_driver_sql(
                "PRAGMA table_info('pdf_ingest_job')"
            ).fetchall()
            # PRAGMA columns: cid, name, type, notnull, dflt_value, pk
            existing = {row[1] for row in columns}
            if "pages_total" not in existing:
                sql_type = table.c.pages_total.type.compile(self.engine.dialect)
                conn.exec_driver_sql(
                    "ALTER TABLE pdf_ingest_job ADD COLUMN pages_total "
                    f"{sql_type}"
                )
            if "pages_done" not in existing:
                sql_type = table.c.pages_done.type.compile(self.engine.dialect)
                conn.exec_driver_sql(
                    "ALTER TABLE pdf_ingest_job ADD COLUMN pages_done "
                    f"{sql_type} NOT NULL DEFAULT 0"
                )

    def _migrate_project_curators_annotate(self) -> None:
        """Add ``project.curators_annotate`` to databases predating it.

        Every existing project was three-tier, so the DDL default of false
        backfills them all correctly.
        """
        with self.engine.begin() as conn:
            columns = conn.exec_driver_sql(
                "PRAGMA table_info('project')"
            ).fetchall()
            # PRAGMA columns: cid, name, type, notnull, dflt_value, pk
            if any(row[1] == "curators_annotate" for row in columns):
                return
            column = SQLModel.metadata.tables["project"].c.curators_annotate
            sql_type = column.type.compile(self.engine.dialect)
            conn.exec_driver_sql(
                "ALTER TABLE project ADD COLUMN curators_annotate "
                f"{sql_type} NOT NULL DEFAULT 0"
            )

    def _migrate_user_email_unique(self) -> None:
        """Make ``user.email`` unique on databases that predate the constraint.

        ``create_user`` names ``email`` as its ON CONFLICT target, which SQLite
        rejects outright unless a unique index covers that column, so without
        this step no user can be created on an older database. A unique index
        is enough for that, and spares a table rebuild. Duplicate emails
        already stored make the CREATE fail loudly rather than be merged.
        """
        with self.engine.begin() as conn:
            # PRAGMA index_list columns: seq, name, unique, origin, partial
            for row in conn.exec_driver_sql("PRAGMA index_list('user')"):
                if not row[2] or row[4]:
                    continue
                # PRAGMA index_info columns: seqno, cid, name
                info = conn.exec_driver_sql(f"PRAGMA index_info('{row[1]}')")
                if [c[2] for c in info] == ["email"]:
                    return
            conn.exec_driver_sql(
                'CREATE UNIQUE INDEX ix_user_email ON "user" (email)'
            )

    def _entity_fk_needs_cascade(self, table: str) -> bool:
        with self.engine.connect() as conn:
            rows = conn.exec_driver_sql(
                f"PRAGMA foreign_key_list('{table}')"
            ).fetchall()
        # PRAGMA columns: id, seq, table, from, to, on_update, on_delete, match
        entity_fks = [row for row in rows if row[2] == "entity"]
        return any(row[5] != "CASCADE" for row in entity_fks)

    def _rebuild_table_from_metadata(self, table: str) -> None:
        """Recreate ``table`` from the current SQLModel definition, copying
        rows.

        SQLite cannot ALTER a foreign key's action, so the only way to change it
        on an existing table is the standard rebuild (rename → create → copy →
        drop). This runs on the raw DBAPI connection in autocommit mode
        (``isolation_level = None``) so an explicit BEGIN/COMMIT makes the whole
        rebuild atomic — pysqlite otherwise issues an implicit COMMIT before
        each DDL statement, which would break a SQLAlchemy transaction. ``PRAGMA
        foreign_keys`` is toggled here too, since SQLite ignores it
        mid-transaction.
        """
        md_table = SQLModel.metadata.tables[table]
        columns = ", ".join(f'"{c.name}"' for c in md_table.columns)
        create_sql = str(CreateTable(md_table).compile(self.engine))
        raw = self.engine.raw_connection()
        try:
            dbapi = raw.dbapi_connection
            if dbapi is None:
                raise RuntimeError("raw connection has no DBAPI connection")
            prior_isolation = dbapi.isolation_level
            dbapi.isolation_level = None
            cursor = dbapi.cursor()
            cursor.execute("PRAGMA foreign_keys = OFF")
            # Other tables (state_pointer, snapshot_pointer, …) hold FKs to the
            # table being rebuilt. legacy_alter_table=ON stops the RENAME from
            # rewriting those references to the temp name and leaving them
            # dangling.
            cursor.execute("PRAGMA legacy_alter_table = ON")
            cursor.execute("BEGIN")
            try:
                cursor.execute(
                    f'ALTER TABLE "{table}" RENAME TO "{table}__old"'
                )
                cursor.execute(create_sql)
                cursor.execute(
                    f'INSERT INTO "{table}" ({columns}) '
                    f'SELECT {columns} FROM "{table}__old"'
                )
                cursor.execute(f'DROP TABLE "{table}__old"')
                violations = cursor.execute(
                    "PRAGMA foreign_key_check"
                ).fetchall()
                if violations:
                    raise RuntimeError(
                        f"foreign_key_check failed after rebuilding "
                        f"{table!r}: {violations}"
                    )
                cursor.execute("COMMIT")
            except BaseException:
                cursor.execute("ROLLBACK")
                raise
            finally:
                cursor.execute("PRAGMA legacy_alter_table = OFF")
                cursor.execute("PRAGMA foreign_keys = ON")
                cursor.close()
                dbapi.isolation_level = prior_isolation
        finally:
            raw.close()

    def _clear_preferred_flags(self, session: Session, entity_id: int) -> None:
        session.execute(
            update(EntityName)
            .where(col(EntityName.entity_id) == entity_id)
            .values(is_preferred=False)
        )

    def search_entities(
        self,
        query: str,
        limit: int = 20,
        project_id: int | None = None,
        is_class: bool = False,
    ) -> list[EntityAnnotation]:
        """Search entities by name/synonym through the ``name_fts`` FTS5 index.

        The query is tokenised into per-word prefix terms, so ``coli`` matches
        the ``coli`` token in "Escherichia coli". Candidate names are found via
        the index (``MATCH``) rather than a full-table ``LIKE '%…%'`` scan.

        Results are ranked: preferred-name exact match → preferred-name prefix
        match → preferred-name contains match → synonym-only match. Within each
        tier, entities whose names prefix-match rank above contains-only
        matches, then by shortest matching name length.

        If `is_class` is True, only OWL classes are returned (for class
        pickers).
        If False (default), only non-class individuals are returned (for
        annotation search).
        If `project_id` is given, results include:
          - confirmed entities whose ontology is assigned to that project, AND
          - unconfirmed (proposed) entities that belong to that project.
        """
        q = query.strip()
        match_expr = fts_match_expression(q)
        if match_expr is None:
            return []

        pref_en = aliased(EntityName)
        pref_name = aliased(Name)
        match_name = aliased(Name)

        prefix_pattern = f"{q}%"
        contains_pattern = f"%{q}%"

        name_fts = sa_table("name_fts", column("rowid"))
        fts_ids = select(name_fts.c.rowid).where(
            text("name_fts MATCH :fts_q").bindparams(fts_q=match_expr)
        )

        preferred_match_tier = func.max(
            case(
                (func.lower(pref_name.label) == q.lower(), 0),
                (col(pref_name.label).ilike(prefix_pattern), 1),
                (col(pref_name.label).ilike(contains_pattern), 2),
                else_=3,
            )
        )

        any_name_prefix = func.min(
            case((col(match_name.label).ilike(prefix_pattern), 0), else_=1)
        )

        stmt = (
            select(
                col(Entity.curie),
                col(Entity.type),
                col(Entity.confirmed),
                # MAX collapses the group; each entity has one preferred name
                func.max(pref_name.label).label("preferred_name"),
                func.min(func.length(match_name.label)).label("best_len"),
            )
            .join(EntityName, col(EntityName.entity_id) == Entity.entity_id)
            .join(match_name, col(match_name.id) == EntityName.name_id)
            .outerjoin(
                pref_en,
                (col(pref_en.entity_id) == Entity.entity_id)
                & col(pref_en.is_preferred),
            )
            .outerjoin(pref_name, col(pref_name.id) == pref_en.name_id)
            .where(col(match_name.id).in_(fts_ids))
            .where(col(Entity.is_class) == is_class)
            .group_by(Entity.curie, Entity.type, col(Entity.confirmed))
            .order_by(
                preferred_match_tier,
                any_name_prefix,
                func.min(func.length(match_name.label)),
            )
            .limit(limit)
        )

        if project_id is not None:
            stmt = stmt.outerjoin(
                ProjectOntology,
                (col(ProjectOntology.ontology_id) == Entity.ontology_id)
                & (col(ProjectOntology.project_id) == project_id),
            ).where(
                # confirmed entity in one of the project's ontologies
                (col(ProjectOntology.project_id) == project_id)
                # OR proposed entity belonging to this project
                | (
                    (col(Entity.confirmed) == False)  # noqa: E712
                    & (col(Entity.project_id) == project_id)
                )
            )

        with Session(self.engine) as session:
            rows = session.execute(stmt).fetchall()

        return [
            EntityAnnotation(
                entity_id=row.curie,
                preferred_name=row.preferred_name or "",
                kind=row.type,
                confirmed=row.confirmed,
            )
            for row in rows
        ]

    def get_entities_by_curies(
        self, curies: list[str]
    ) -> list[EntityAnnotation]:
        """Return EntityAnnotation objects for the given CURIE list.

        Entities not found in the database are silently omitted.
        """
        if not curies:
            return []
        pref_en = aliased(EntityName)
        pref_name = aliased(Name)
        stmt = (
            select(
                col(Entity.curie),
                col(Entity.type),
                col(Entity.confirmed),
                sa_label("preferred_name", col(pref_name.label)),
            )
            .where(col(Entity.curie).in_(curies))
            .outerjoin(
                pref_en,
                (col(pref_en.entity_id) == Entity.entity_id)
                & col(pref_en.is_preferred),
            )
            .outerjoin(pref_name, col(pref_name.id) == pref_en.name_id)
        )
        with Session(self.engine) as session:
            rows = session.execute(stmt).fetchall()
        return [
            EntityAnnotation(
                entity_id=row.curie,
                preferred_name=row.preferred_name or row.curie,
                kind=row.type,
                confirmed=row.confirmed,
            )
            for row in rows
        ]

    def list_proposed_entities(
        self,
        project_id: int,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[Row], int]:
        """Return proposed entities for a project, newest first."""
        pref_en = aliased(EntityName)
        pref_name = aliased(Name)

        base_where = (col(Entity.confirmed) == False) & (  # noqa: E712
            col(Entity.project_id) == project_id
        )
        stmt = (
            select(
                col(Entity.entity_id),
                col(Entity.curie),
                col(Entity.type),
                col(Entity.proposed_by),
                col(Entity.proposal_status),
                col(Entity.proposed_at),
                sa_label("preferred_name", col(pref_name.label)),
            )
            .outerjoin(
                pref_en,
                (col(pref_en.entity_id) == Entity.entity_id)
                & col(pref_en.is_preferred),
            )
            .outerjoin(pref_name, col(pref_name.id) == pref_en.name_id)
            .where(base_where)
        )

        with Session(self.engine) as session:
            total = session.execute(
                select(func.count()).select_from(Entity).where(base_where)
            ).scalar_one()

            rows = session.execute(
                stmt.order_by(col(Entity.proposed_at).desc())
                .limit(limit)
                .offset(offset)
            ).fetchall()

        return [
            {
                "proposal_id": r.entity_id,
                "curie": r.curie,
                "label": r.preferred_name or r.curie,
                "kind": r.type,
                "proposed_by": r.proposed_by,
                "status": r.proposal_status,
                "created_at": r.proposed_at.isoformat()
                if r.proposed_at
                else None,
            }
            for r in rows
        ], total

    def store_proposed_entity(
        self,
        project_id: int,
        label: str,
        curie: str,
        kind: str,
        proposed_by: str | None = None,
    ) -> Row:
        """Insert a new proposed entity into the entity table and return it
        as a dict.

        Raises DuplicateCurieError if ``curie`` already exists (``entity.curie``
        is UNIQUE), so the caller can map it to a 409 rather than a 500.
        """
        now = datetime.now(UTC)
        with Session(self.engine) as session:
            row = Entity(
                curie=curie,
                type=kind,
                confirmed=False,
                project_id=project_id,
                proposed_by=proposed_by,
                proposal_status="pending",
                proposed_at=now,
            )
            session.add(row)
            try:
                session.commit()
            except IntegrityError as exc:
                raise DuplicateCurieError(
                    f"CURIE '{curie}' is already in use"
                ) from exc
            session.refresh(row)
            return {
                "proposal_id": row.entity_id,
                "curie": row.curie,
                "label": label,
                "kind": row.type,
                "proposed_by": row.proposed_by,
                "status": row.proposal_status,
                "created_at": row.proposed_at.isoformat()
                if row.proposed_at
                else None,
            }

    def list_proposed_properties(
        self,
        project_id: int,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[Row], int]:
        """Return proposed properties for a project, newest first."""
        with Session(self.engine) as session:
            total = session.execute(
                select(func.count())
                .select_from(ProposedProperty)
                .where(col(ProposedProperty.project_id) == project_id)
            ).scalar_one()

            rows = (
                session.execute(
                    select(ProposedProperty)
                    .where(col(ProposedProperty.project_id) == project_id)
                    .order_by(col(ProposedProperty.created_at).desc())
                    .limit(limit)
                    .offset(offset)
                )
                .scalars()
                .all()
            )

        return [
            {
                "proposal_id": r.proposal_id,
                "curie": r.curie,
                "label": r.label,
                "domain_curie": r.domain_curie,
                "range_curie": r.range_curie,
                "proposed_by": r.proposed_by,
                "status": r.status,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ], total

    def store_proposed_property(
        self,
        project_id: int,
        label: str,
        curie: str | None = None,
        domain_curie: str | None = None,
        range_curie: str | None = None,
        proposed_by: str | None = None,
    ) -> Row:
        """Insert a new proposed property and return it as a dict."""
        with Session(self.engine) as session:
            row = ProposedProperty(
                project_id=project_id,
                label=label,
                curie=curie,
                domain_curie=domain_curie,
                range_curie=range_curie,
                proposed_by=proposed_by,
            )
            session.add(row)
            session.commit()
            session.refresh(row)
            return {
                "proposal_id": row.proposal_id,
                "curie": row.curie,
                "label": row.label,
                "domain_curie": row.domain_curie,
                "range_curie": row.range_curie,
                "proposed_by": row.proposed_by,
                "status": row.status,
                "created_at": row.created_at.isoformat(),
            }

    def confirm_entity(self, curie: str) -> None:
        """Promote a proposed entity: set confirmed=True and clear proposal
        metadata."""
        with Session(self.engine) as session:
            entity = session.scalars(
                select(Entity).where(col(Entity.curie) == curie)
            ).first()
            if entity:
                entity.confirmed = True
                entity.proposal_status = "accepted"
                entity.project_id = None
                session.add(entity)
                session.commit()

    def get_entity_project_id(self, curie: str) -> int | None:
        """Return the project that owns a proposed entity, else ``None``.

        A dedicated authz lookup: ``None`` means either the entity does not
        exist or it is an unscoped (legacy / confirmed) row. Callers that need
        to tell those apart must establish existence separately — this returns
        the scope only.
        """
        with Session(self.engine) as session:
            return session.scalars(
                select(col(Entity.project_id)).where(col(Entity.curie) == curie)
            ).first()

    def backfill_entity_project(self, curie: str, project_id: int) -> None:
        """Adopt a legacy proposed entity into a project.

        Fills ``project_id`` only when it is currently NULL — a row created
        before the column was populated. A row already scoped to a project is
        left untouched so this can't reassign another project's entity.
        """
        with Session(self.engine) as session:
            entity = session.scalars(
                select(Entity).where(col(Entity.curie) == curie)
            ).first()
            if entity and entity.project_id is None:
                entity.project_id = project_id
                session.add(entity)
                session.commit()

    def delete_entity(self, curie: str) -> None:
        """Delete a proposed entity and all referencing rows."""
        with Session(self.engine) as session:
            entity = session.scalars(
                select(Entity).where(col(Entity.curie) == curie)
            ).first()
            if not entity:
                return

            entity_int_id = entity.entity_id

            # Collect relation_ids that reference this entity
            rel_ids: list[int] = list(
                session.scalars(
                    select(col(Relation.relation_id)).where(
                        or_(
                            col(Relation.subject) == curie,
                            col(Relation.object) == curie,
                        )
                    )
                )
            )

            # Delete association rows for those relations. Curation rows
            # (curated_annotation_relation, curation_decision) FK-reference
            # relation with no ON DELETE CASCADE, so they must go before the
            # Relation rows or the delete raises IntegrityError.
            if rel_ids:
                session.execute(
                    sa_delete(StateRelation).where(
                        col(StateRelation.relation_id).in_(rel_ids)
                    )
                )
                session.execute(
                    sa_delete(SnapshotRelation).where(
                        col(SnapshotRelation.relation_id).in_(rel_ids)
                    )
                )
                session.execute(
                    sa_delete(UserRelationReference).where(
                        col(UserRelationReference.relation_id).in_(rel_ids)
                    )
                )
                session.execute(
                    sa_delete(CuratedAnnotationRelation).where(
                        col(CuratedAnnotationRelation.relation_id).in_(rel_ids)
                    )
                )
                session.execute(
                    sa_delete(CurationDecision).where(
                        col(CurationDecision.relation_id).in_(rel_ids)
                    )
                )
                session.execute(
                    sa_delete(Relation).where(
                        col(Relation.relation_id).in_(rel_ids)
                    )
                )

            # Delete pointer association rows then pointers.
            # curated_annotation_pointer FK-references pointer, so it must go
            # before the Pointer rows.
            session.execute(
                sa_delete(StatePointer).where(
                    col(StatePointer.entity_id) == curie
                )
            )
            session.execute(
                sa_delete(SnapshotPointer).where(
                    col(SnapshotPointer.entity_id) == curie
                )
            )
            session.execute(
                sa_delete(CuratedAnnotationPointer).where(
                    col(CuratedAnnotationPointer.entity_id) == curie
                )
            )
            session.execute(
                sa_delete(Pointer).where(col(Pointer.entity_id) == curie)
            )

            # Delete entity names (collect name_ids first for orphan cleanup)
            name_ids: list[int] = list(
                session.scalars(
                    select(col(EntityName.name_id)).where(
                        col(EntityName.entity_id) == entity_int_id
                    )
                )
            )
            session.execute(
                sa_delete(EntityName).where(
                    col(EntityName.entity_id) == entity_int_id
                )
            )
            if name_ids:
                still_used = set(
                    session.scalars(
                        select(col(EntityName.name_id)).where(
                            col(EntityName.name_id).in_(name_ids)
                        )
                    )
                )
                orphaned = [n for n in name_ids if n not in still_used]
                if orphaned:
                    session.execute(
                        sa_delete(Name).where(col(Name.id).in_(orphaned))
                    )

            session.execute(
                sa_delete(Entity).where(col(Entity.entity_id) == entity_int_id)
            )
            session.commit()
            # The `name_ad` AFTER DELETE trigger keeps `name_fts` in sync as the
            # Name rows above are deleted, so no rebuild is needed here.

    def update_entity_curie(self, old_curie: str, new_curie: str) -> None:
        """Rename an entity's CURIE.

        ``entity.curie`` is referenced by ``pointer``, ``relation.subject`` and
        ``relation.object`` via ON UPDATE CASCADE, so the rename propagates to
        those rows automatically. But ``state_pointer``, ``snapshot_pointer``
        and ``curated_annotation_pointer`` carry a *composite* FK to
        ``pointer`` (including ``entity_id``) **without** ON UPDATE CASCADE, so
        the cascade into ``pointer.entity_id`` would orphan them and trip the FK
        check mid-statement. We defer FK enforcement for the transaction
        (``PRAGMA defer_foreign_keys``) and update those three tables
        explicitly; all constraints are re-checked atomically at COMMIT.

        Raises DuplicateCurieError if ``new_curie`` is already used by another
        entity — the ``entity.curie`` UNIQUE constraint (not a foreign key, so
        unaffected by the deferral) makes the UPDATE raise IntegrityError
        immediately, mapped here with no pre-check / no TOCTOU window. Renaming
        to the same CURIE is a harmless no-op. Raises ValueError if
        ``new_curie`` is empty/whitespace, which would otherwise rename the
        entity and all its references to "".
        """
        if not new_curie or not new_curie.strip():
            raise ValueError("new_curie must be a non-empty CURIE")
        params = {"new": new_curie, "old": old_curie}
        with Session(self.engine) as session:
            # Defer FK checks so the ON UPDATE CASCADE into pointer.entity_id
            # doesn't orphan the composite-FK child rows before we fix them up.
            # Resets automatically at COMMIT.
            session.execute(text("PRAGMA defer_foreign_keys = ON"))
            try:
                session.execute(
                    text("UPDATE entity SET curie = :new WHERE curie = :old"),
                    params,
                )
            except IntegrityError as exc:
                raise DuplicateCurieError(
                    f"CURIE '{new_curie}' is already in use"
                ) from exc
            for child in (
                "state_pointer",
                "snapshot_pointer",
                "curated_annotation_pointer",
            ):
                session.execute(
                    text(
                        f"UPDATE {child} SET entity_id = :new "
                        "WHERE entity_id = :old"
                    ),
                    params,
                )
            session.commit()

    def store_annotation(self, ann: ReferenceAnnotation) -> None:  # noqa: C901
        """Persist an annotation state to the database.

        Stores the reference, pointers (entities must already exist), relations,
        and records a new AnnotationState with associated StatePointer /
        StateRelation rows. If ``ann.completed`` is True an AnnotationSnapshot
        is also recorded.
        """
        reference_id = self.store_reference(ann.reference)

        for pointer in ann.pointers:
            pointer.reference_id = reference_id

        content_hash = _content_hash(ann.pointers, ann.relations)
        now = datetime.now(UTC)

        with Session(self.engine, autoflush=False) as session:
            # Upsert entities before inserting pointers.
            for entity in ann.entities:
                if not entity.confirmed:
                    # Proposed (annotator-coined) entities live in the entity
                    # table with confirmed=False and project-scoping metadata.
                    # on_conflict_do_update with a no-op set lets us always get
                    # the entity_id back (needed to link Name rows), while
                    # leaving existing rows unchanged on re-save.
                    int_entity_id = _new_id(
                        session.execute(
                            insert(Entity)
                            .values(
                                curie=entity.entity_id,
                                type=entity.kind,
                                confirmed=False,
                                project_id=ann.project_id,
                                proposal_status="pending",
                                proposed_at=now,
                            )
                            .on_conflict_do_update(
                                index_elements=["curie"],
                                set_={
                                    "type": Entity.type
                                },  # no-op; keeps existing row
                            )
                            .returning(col(Entity.entity_id))
                        ).scalar_one()
                    )

                    # Store preferred_name so the entity is searchable and the
                    # admin listing has a meaningful label.
                    trimmed = entity.preferred_name.strip()
                    if trimmed:
                        name_id = _new_id(
                            session.execute(
                                insert(Name)
                                .values(label=trimmed)
                                .on_conflict_do_update(
                                    index_elements=["label"],
                                    set_={"label": Name.label},
                                )
                                .returning(col(Name.id))
                            ).scalar_one()
                        )
                        session.execute(
                            insert(EntityName)
                            .values(
                                entity_id=int_entity_id,
                                name_id=name_id,
                                is_preferred=True,
                            )
                            .on_conflict_do_update(
                                index_elements=["entity_id", "name_id"],
                                set_={"is_preferred": True},
                            )
                        )
                    continue

                # Confirmed (ontology) entity — upsert into entity table.
                int_entity_id = _new_id(
                    session.execute(
                        insert(Entity)
                        .values(
                            curie=entity.entity_id,
                            type=entity.kind,
                            confirmed=True,
                        )
                        .on_conflict_do_update(
                            index_elements=["curie"],
                            set_={
                                "type": Entity.type
                            },  # confirmed intentionally omitted
                        )
                        .returning(col(Entity.entity_id))
                    ).scalar_one()
                )

                # Upsert all names (preferred + synonyms) into Name table,
                # then link via EntityName.
                # Exclude any synonym equal to the preferred name so the
                # preferred flag is never overwritten to False.
                all_names = [(entity.preferred_name, True)] + [
                    (s, False)
                    for s in entity.synonyms
                    if s != entity.preferred_name
                ]
                # Clears stale flags when a preferred name changes across
                # imports.
                self._clear_preferred_flags(session, int_entity_id)
                for label, is_preferred in all_names:
                    name_id = _new_id(
                        session.execute(
                            insert(Name)
                            .values(label=label)
                            .on_conflict_do_update(
                                index_elements=["label"],
                                set_={"label": Name.label},
                            )
                            .returning(col(Name.id))
                        ).scalar_one()
                    )
                    session.execute(
                        insert(EntityName)
                        .values(
                            entity_id=int_entity_id,
                            name_id=name_id,
                            is_preferred=is_preferred,
                        )
                        .on_conflict_do_update(
                            index_elements=["entity_id", "name_id"],
                            set_={"is_preferred": is_preferred},
                        )
                    )

            session.flush()

            # Store pointers.
            for pointer in ann.pointers:
                session.execute(
                    insert(Pointer)
                    .values(
                        reference_id=pointer.reference_id,
                        entity_id=pointer.entity_id,
                        offset=pointer.offset,
                        length=pointer.length,
                        field=pointer.field,
                        exact_text=pointer.exact_text,
                        prefix_text=pointer.prefix_text,
                        suffix_text=pointer.suffix_text,
                    )
                    .on_conflict_do_update(
                        index_elements=[
                            "reference_id",
                            "entity_id",
                            "offset",
                            "length",
                            "field",
                        ],
                        set_={
                            "exact_text": pointer.exact_text,
                            "prefix_text": pointer.prefix_text,
                            "suffix_text": pointer.suffix_text,
                        },
                    )
                )

            session.flush()

            # Store relations and UserRelationReference entries.
            relation_ids: list[int] = []
            for relmodel in ann.relations:
                relation_id = _new_id(
                    session.execute(
                        insert(Relation)
                        .values(relmodel.model_dump(exclude_none=True))
                        .on_conflict_do_update(
                            index_elements=["predicate", "subject", "object"],
                            set_={
                                "predicate": Relation.predicate,
                                "subject": Relation.subject,
                                "object": Relation.object,
                            },
                        )
                        .returning(col(Relation.relation_id))
                    ).scalar_one()
                )
                relation_ids.append(relation_id)
                session.execute(
                    insert(UserRelationReference)
                    .values(
                        UserRelationReference(
                            user_id=ann.user.user_id,
                            reference_id=reference_id,
                            relation_id=relation_id,
                        ).model_dump()
                    )
                    .on_conflict_do_nothing()
                )

            # Record the annotation state.
            state_id = session.execute(
                insert(AnnotationState)
                .values(
                    project_id=ann.project_id,
                    user_id=ann.user.user_id,
                    reference_id=reference_id,
                    content_hash=content_hash,
                    recorded_at=now,
                )
                .returning(col(AnnotationState.state_id))
            ).scalar_one()

            for pointer in ann.pointers:
                session.execute(
                    insert(StatePointer)
                    .values(
                        state_id=state_id,
                        reference_id=pointer.reference_id,
                        entity_id=pointer.entity_id,
                        offset=pointer.offset,
                        length=pointer.length,
                        field=pointer.field,
                    )
                    .on_conflict_do_nothing()
                )

            for relation_id in relation_ids:
                session.execute(
                    insert(StateRelation)
                    .values(state_id=state_id, relation_id=relation_id)
                    .on_conflict_do_nothing()
                )

            # Optionally record an immutable snapshot.
            if ann.completed:
                snapshot_id = session.execute(
                    insert(AnnotationSnapshot)
                    .values(
                        project_id=ann.project_id,
                        user_id=ann.user.user_id,
                        reference_id=reference_id,
                        content_hash=content_hash,
                        created_at=now,
                    )
                    .returning(col(AnnotationSnapshot.snapshot_id))
                ).scalar_one()

                for pointer in ann.pointers:
                    session.execute(
                        insert(SnapshotPointer)
                        .values(
                            snapshot_id=snapshot_id,
                            reference_id=pointer.reference_id,
                            entity_id=pointer.entity_id,
                            offset=pointer.offset,
                            length=pointer.length,
                            field=pointer.field,
                        )
                        .on_conflict_do_nothing()
                    )

                for relation_id in relation_ids:
                    session.execute(
                        insert(SnapshotRelation)
                        .values(
                            snapshot_id=snapshot_id, relation_id=relation_id
                        )
                        .on_conflict_do_nothing()
                    )

            session.commit()

    def store_reference(self, reference: Reference) -> int:
        """Store reference and return its primary key.

        Upserts by pubmed_id when set, else by doi when set, else by
        reference_id when the caller already holds one, else plain insert. A
        new row's reference_id is left to the DB; existing rows are matched on
        whichever identifier the reference carries and have every bibliographic
        column refreshed, since a later parse's DOI-resolved metadata is more
        authoritative than an earlier one's OCR guess. ``body``, ``abstract``
        and ``body_format`` are the exception: OCR is non-deterministic, so a
        re-parsed body would shift every offset an existing ``Pointer`` into
        it already carries, and are left unchanged.
        """
        data = reference.model_dump(exclude={"reference_id"}, exclude_none=True)

        if reference.pubmed_id is not None:
            conflict_target = ["pubmed_id"]
        elif reference.doi is not None:
            conflict_target = ["doi"]
        elif reference.reference_id is not None:
            # An article with neither identifier has nothing but its key to be
            # recognised by, so without this every re-save would insert a
            # duplicate and orphan the annotations from the queued reference.
            data["reference_id"] = reference.reference_id
            conflict_target = ["reference_id"]
        else:
            conflict_target = None

        with Session(self.engine) as session:
            if conflict_target:
                updates = {
                    k: v
                    for k, v in data.items()
                    if k not in ("body", "abstract", "body_format")
                }
                stmt = (
                    insert(Reference)
                    .values(data)
                    .on_conflict_do_update(
                        index_elements=conflict_target,
                        set_=updates,
                    )
                    .returning(col(Reference.reference_id))
                )
            else:
                stmt = (
                    insert(Reference)
                    .values(data)
                    .returning(col(Reference.reference_id))
                )

            ref_id: int = session.scalar(stmt)
            session.commit()

        return ref_id

    def store_item(self, item: User | Entity | Reference | Pointer) -> None:
        """Store ``item`` into the database in accordance to its model class."""
        with Session(self.engine) as session:
            session.execute(
                insert(item.__class__)
                .values(item.model_dump(exclude_none=True))
                .on_conflict_do_nothing()
            )
            session.commit()

    def store_items(self, items: Iterable[SQLModel]) -> None:
        """Store ``items`` into the database in accordance to their model
        class."""
        models: dict[type[SQLModel], list[SQLModel]] = {}
        for item in items:
            models.setdefault(item.__class__, []).append(item)

        with Session(self.engine) as session:
            for model in _fk_insertion_order(models):
                for item in models[model]:
                    session.execute(
                        insert(model)
                        .values(item.model_dump(exclude_none=True))
                        .on_conflict_do_nothing()
                    )
            session.commit()

    def get_article_by_pubmed_id(self, pubmed_id: int) -> Reference | None:
        with Session(self.engine) as session:
            return session.scalar(
                select(Reference).where(col(Reference.pubmed_id) == pubmed_id)
            )

    def get_reference_by_doi(self, doi: str) -> Reference | None:
        with Session(self.engine) as session:
            return session.scalar(
                select(Reference).where(col(Reference.doi) == doi)
            )

    def get_project_reference_ids(self, project_id: int) -> set[int]:
        with Session(self.engine) as session:
            rows = session.scalars(
                select(col(ProjectReference.reference_id)).where(
                    col(ProjectReference.project_id) == project_id
                )
            )
            return set(rows)

    def list_project_references(self, project_id: int) -> list[Reference]:
        with Session(self.engine) as session:
            return list(
                session.scalars(
                    select(Reference)
                    .join(
                        ProjectReference,
                        col(Reference.reference_id)
                        == ProjectReference.reference_id,
                    )
                    .where(col(ProjectReference.project_id) == project_id)
                    .order_by(
                        col(Reference.year).desc(),
                        col(Reference.reference_id).desc(),
                    )
                )
            )

    def store_relations(
        self, user: UUID, reference: int, relations: Iterable[Relation]
    ) -> None:
        with Session(self.engine) as session:
            for relmodel in relations:
                relation_id = _new_id(
                    session.execute(
                        insert(Relation)
                        .values(relmodel.model_dump(exclude_none=True))
                        .on_conflict_do_update(
                            index_elements=["predicate", "subject", "object"],
                            set_={
                                "predicate": Relation.predicate,
                                "subject": Relation.subject,
                                "object": Relation.object,
                            },
                        )
                        .returning(col(Relation.relation_id))
                    ).scalar_one()
                )
                session.execute(
                    insert(UserRelationReference)
                    .values(
                        UserRelationReference(
                            user_id=user,
                            reference_id=reference,
                            relation_id=relation_id,
                        ).model_dump()
                    )
                    .on_conflict_do_nothing()
                )
            session.commit()

    def get_user(self, email: str) -> User | None:
        with Session(self.engine) as session:
            return session.scalar(select(User).where(col(User.email) == email))

    def get_user_auth(self, user_id: UUID) -> UserAuth | None:
        with Session(self.engine) as session:
            return session.scalar(
                select(UserAuth).where(col(UserAuth.user_id) == user_id)
            )

    def create_user(
        self,
        user: User,
        password: str,
        is_super_user: bool = False,
        can_manage: bool = False,
    ) -> UUID | None:
        with Session(self.engine) as session:
            user_id: UUID | None = session.scalar(
                insert(User)
                .values(user.model_dump(exclude_none=True))
                .on_conflict_do_nothing(index_elements=["email"])
                .returning(col(User.user_id))
            )
            if user_id is None:
                return None
            user_auth = UserAuth(
                user_id=user_id,
                hashed_password=hash_password(password),
                is_super_user=is_super_user,
                can_manage=can_manage,
            )
            session.execute(
                insert(UserAuth)
                .values(user_auth.model_dump())
                .on_conflict_do_nothing()
            )
            session.commit()

        return user_id

    def user_has_references(self, user_id: UUID) -> bool:
        """Return True if any table other than User/UserAuth references this
        user_id."""
        checks = [
            select(AnnotationState)
            .where(col(AnnotationState.user_id) == user_id)
            .exists(),
            select(AnnotationSnapshot)
            .where(col(AnnotationSnapshot.user_id) == user_id)
            .exists(),
            select(CuratedAnnotation)
            .where(col(CuratedAnnotation.curator_id) == user_id)
            .exists(),
            select(CurationDecision)
            .where(col(CurationDecision.curator_id) == user_id)
            .exists(),
            select(UserRelationReference)
            .where(col(UserRelationReference.user_id) == user_id)
            .exists(),
            select(ProjectMembership)
            .where(col(ProjectMembership.user_id) == user_id)
            .exists(),
            select(UserLastProject)
            .where(col(UserLastProject.user_id) == user_id)
            .exists(),
        ]
        with Session(self.engine) as session:
            return (
                session.scalar(select(literal_column("1")).where(or_(*checks)))
                is not None
            )

    def disable_user(self, user_id: UUID) -> None:
        """Set UserAuth.disabled = True for the given user."""
        with Session(self.engine) as session:
            session.execute(
                update(UserAuth)
                .where(col(UserAuth.user_id) == user_id)
                .values(disabled=True)
            )
            session.commit()

    def delete_user(self, user_id: UUID) -> None:
        """Hard-delete a user with no remaining references.

        Only safe to call after :meth:`user_has_references` returns False.
        """
        with Session(self.engine) as session:
            session.execute(
                sa_delete(UserAuth).where(col(UserAuth.user_id) == user_id)
            )
            session.execute(sa_delete(User).where(col(User.user_id) == user_id))
            session.commit()

    def update_password(self, user_id: UUID, new_password: str) -> None:
        with Session(self.engine) as session:
            user_auth = session.scalar(
                select(UserAuth).where(col(UserAuth.user_id) == user_id)
            )
            if user_auth is None:
                raise ValueError(f"No user_auth found for user_id {user_id}")
            user_auth.hashed_password = hash_password(new_password)
            session.add(user_auth)
            session.commit()

    # ------------------------------------------------------------------
    # Project management
    # ------------------------------------------------------------------

    def create_project(
        self,
        name: str,
        description: str | None = None,
        required_annotators: int = 2,
    ) -> int:
        """Create a new project and return its ``project_id``.

        :param name: Human-readable project name.
        :param description: Optional free-text description.
        :param required_annotators: Completions required before a reference
            becomes available for curation. Default 2.
        """
        with Session(self.engine) as session:
            project_id: int = _new_id(
                session.execute(
                    insert(Project)
                    .values(
                        name=name,
                        description=description,
                        required_annotators=required_annotators,
                    )
                    .returning(col(Project.project_id))
                ).scalar_one()
            )
            session.commit()
        return project_id

    def set_project_curators_annotate(
        self, project_id: int, curators_annotate: bool
    ) -> None:
        """Switch a project between the three- and two-tier workflows."""
        with Session(self.engine) as session:
            session.execute(
                update(Project)
                .where(col(Project.project_id) == project_id)
                .values(curators_annotate=curators_annotate)
            )
            session.commit()

    def archive_project(self, project_id: int) -> list[str]:
        """Soft-delete a project; preserve annotation data, drop
        relational/config rows.

        A PDF-derived reference this project held — either through a
        ``PdfJobProject`` subscription or, for one added by DOI, only
        through a ``ProjectReference`` — can lose its last subscriber or
        reader here. Each such job is dropped the same way
        ``remove_reference_from_project`` drops one, after the rows that
        held it are gone.

        :return: The ``pdf_sha256`` values whose staged PDF and figure crops
            the caller must now delete because this project was the last
            thing holding them. Empty in the common case.
        """
        with Session(self.engine) as session:
            session.execute(
                update(Project)
                .where(col(Project.project_id) == project_id)
                .values(archived_at=datetime.now(UTC))
            )
            session.execute(
                sa_delete(ProjectMembership).where(
                    col(ProjectMembership.project_id) == project_id
                )
            )
            session.execute(
                sa_delete(ProjectOntology).where(
                    col(ProjectOntology.project_id) == project_id
                )
            )
            # Collect, before the bulk deletes below drop the rows that name
            # them, every PDF-ingest job this project holds — via a
            # ProjectReference (which also catches a DOI-added reader with
            # no subscription) or via a PdfJobProject subscription.
            jobs = list(
                session.scalars(
                    select(PdfIngestJob).where(
                        or_(
                            col(PdfIngestJob.reference_id).in_(
                                select(
                                    col(ProjectReference.reference_id)
                                ).where(
                                    col(ProjectReference.project_id)
                                    == project_id
                                )
                            ),
                            col(PdfIngestJob.job_id).in_(
                                select(col(PdfJobProject.job_id)).where(
                                    col(PdfJobProject.project_id) == project_id
                                )
                            ),
                        )
                    )
                ).all()
            )
            session.execute(
                sa_delete(ProjectReference).where(
                    col(ProjectReference.project_id) == project_id
                )
            )
            # Drop this project's PDF-ingest subscriptions; the shared
            # PdfIngestJob rows are global and stay for other projects.
            session.execute(
                sa_delete(PdfJobProject).where(
                    col(PdfJobProject.project_id) == project_id
                )
            )
            session.execute(
                sa_delete(UserLastProject).where(
                    col(UserLastProject.project_id) == project_id
                )
            )
            orphaned_shas = [
                sha
                for job in jobs
                if (sha := self._orphan_pdf_job_if_unheld(session, job))
                is not None
            ]
            session.commit()
            return orphaned_shas

    def get_project(self, project_id: int) -> Project | None:
        """Return the :class:`Project` with the given id, or ``None``."""
        with Session(self.engine) as session:
            return session.get(Project, project_id)

    def list_projects(self) -> list[Project]:
        """Return all active (non-archived) projects."""
        with Session(self.engine) as session:
            return list(
                session.scalars(
                    select(Project).where(col(Project.archived_at).is_(None))
                ).all()
            )

    def list_user_projects(self, user_id: UUID) -> list[Project]:
        """Return all active projects the user has any membership role in."""
        with Session(self.engine) as session:
            return list(
                session.scalars(
                    select(Project)
                    .join(
                        ProjectMembership,
                        col(ProjectMembership.project_id) == Project.project_id,
                    )
                    .where(
                        col(ProjectMembership.user_id) == user_id,
                        col(Project.archived_at).is_(None),
                    )
                    .distinct()
                ).all()
            )

    # ------------------------------------------------------------------
    # Project membership
    # ------------------------------------------------------------------

    def is_project_creator(self, user_id: UUID) -> bool:
        """Return True if the user has the ``can_manage`` permission flag.

        :param user_id: User to check.
        """
        with Session(self.engine) as session:
            auth = session.get(UserAuth, user_id)
            return auth is not None and auth.can_manage

    def add_project_member(
        self, project_id: int, user_id: UUID, role: str
    ) -> None:
        """Assign ``role`` to ``user_id`` in ``project_id``.

        :param role: One of ``"manager"``, ``"annotator"``, ``"curator"``.
        """
        with Session(self.engine) as session:
            session.execute(
                insert(ProjectMembership)
                .values(project_id=project_id, user_id=user_id, role=role)
                .on_conflict_do_nothing()
            )
            session.commit()

    def remove_project_member(
        self, project_id: int, user_id: UUID, role: str
    ) -> None:
        """Remove a specific role from a user within a project."""
        with Session(self.engine) as session:
            session.execute(
                sa_delete(ProjectMembership).where(
                    (col(ProjectMembership.project_id) == project_id)
                    & (col(ProjectMembership.user_id) == user_id)
                    & (col(ProjectMembership.role) == role)
                )
            )
            session.commit()

    def remove_all_project_member_roles(
        self, project_id: int, user_id: UUID
    ) -> None:
        """Remove all roles a user holds within a project."""
        with Session(self.engine) as session:
            session.execute(
                sa_delete(ProjectMembership).where(
                    (col(ProjectMembership.project_id) == project_id)
                    & (col(ProjectMembership.user_id) == user_id)
                )
            )
            session.commit()

    def get_project_members(
        self, project_id: int
    ) -> list[tuple[User, list[str]]]:
        """Return all members of a project with their assigned roles.

        :returns: List of ``(User, [role, ...])`` tuples.
        """
        with Session(self.engine) as session:
            rows = session.execute(
                select(
                    col(ProjectMembership.user_id), col(ProjectMembership.role)
                ).where(col(ProjectMembership.project_id) == project_id)
            ).all()
            user_roles: dict[UUID, list[str]] = {}
            for uid, role in rows:
                user_roles.setdefault(uid, []).append(role)
            result = []
            for uid, roles in user_roles.items():
                user = session.get(User, uid)
                if user is not None:
                    result.append((user, roles))
            return result

    def get_user_project_roles(
        self, user_id: UUID, project_id: int
    ) -> list[str]:
        """Return all roles ``user_id`` holds in ``project_id``."""
        with Session(self.engine) as session:
            return list(
                session.scalars(
                    select(col(ProjectMembership.role)).where(
                        (col(ProjectMembership.user_id) == user_id)
                        & (col(ProjectMembership.project_id) == project_id)
                    )
                ).all()
            )

    # ------------------------------------------------------------------
    # Project ontologies and references
    # ------------------------------------------------------------------

    def assign_ontology_to_project(
        self, project_id: int, ontology_id: int
    ) -> None:
        """Make an ontology available for annotation in a project."""
        with Session(self.engine) as session:
            session.execute(
                insert(ProjectOntology)
                .values(project_id=project_id, ontology_id=ontology_id)
                .on_conflict_do_nothing()
            )
            session.commit()

    def get_project_ontologies(self, project_id: int) -> list[Ontology]:
        """Return all ontologies assigned to a project."""
        with Session(self.engine) as session:
            return list(
                session.scalars(
                    select(Ontology)
                    .join(
                        ProjectOntology,
                        col(Ontology.ontology_id)
                        == ProjectOntology.ontology_id,
                    )
                    .where(col(ProjectOntology.project_id) == project_id)
                )
            )

    def remove_ontology_from_project(
        self, project_id: int, ontology_id: int
    ) -> None:
        """Remove an ontology from a project."""
        with Session(self.engine) as session:
            session.execute(
                sa_delete(ProjectOntology).where(
                    (col(ProjectOntology.project_id) == project_id)
                    & (col(ProjectOntology.ontology_id) == ontology_id)
                )
            )
            session.commit()

    def add_reference_to_project(
        self, project_id: int, reference_id: int
    ) -> None:
        """Add a reference to a project's annotation queue."""
        with Session(self.engine) as session:
            session.execute(
                insert(ProjectReference)
                .values(project_id=project_id, reference_id=reference_id)
                .on_conflict_do_nothing()
            )
            session.commit()

    def _orphan_pdf_job_if_unheld(
        self, session: Session, job: PdfIngestJob
    ) -> str | None:
        """Delete ``job`` if nothing subscribes to or reads its article.

        A parsed article reaches projects that never uploaded it: adding it
        by its DOI matches the same row and links it with no subscription at
        all. Those projects read a body citing the crops, so the last
        subscriber leaving is not enough on its own — both populations must
        be empty before the job, and the files it names, can go.

        Callers must already have removed their own link (a
        ``ProjectReference`` and/or ``PdfJobProject`` row) before calling
        this, and must commit the session themselves.

        :return: The ``pdf_sha256`` whose staged PDF and figure crops the
            caller must now delete, or ``None`` when a subscriber or reader
            remains.
        """
        subscriber = session.scalar(
            select(col(PdfJobProject.project_id))
            .where(col(PdfJobProject.job_id) == job.job_id)
            .limit(1)
        )
        reader = session.scalar(
            select(col(ProjectReference.project_id))
            .where(col(ProjectReference.reference_id) == job.reference_id)
            .limit(1)
        )
        if subscriber is not None or reader is not None:
            return None
        pdf_sha256 = job.pdf_sha256
        session.delete(job)
        return pdf_sha256

    def remove_reference_from_project(
        self, project_id: int, reference_id: int
    ) -> str | None:
        """Remove a reference from a project, giving up its PDF if it can.

        An article a PDF produced also carries this project's subscription to
        the ingest job, which goes with it: the two were written together when
        the parse finished, and a subscription outliving the queue entry would
        keep the article's figures readable by a project that no longer has
        the article.

        The job row is dropped once nothing points at it or at its article,
        because nothing can then ever reach it again: the job is keyed on the
        PDF's hash, so a later upload of the same bytes queues a fresh one.

        :return: The ``pdf_sha256`` whose staged PDF and figure crops the
            caller must now delete, or ``None`` when something still holds
            them — which includes every reference that came from PubMed
            rather than from a PDF.
        :raises ValueError: if ``project_id`` never held ``reference_id`` —
            including a pair that never existed as a link — so a caller
            cannot use a reference id from outside its own project to trigger
            file deletion for a reference it never held.
        """
        with Session(self.engine) as session:
            # ``session.connection().execute`` (Core), not ``session.execute``
            # (ORM): the latter types a bare ``Delete`` as ``Result[Any]``,
            # which has no ``rowcount``.
            result = session.connection().execute(
                sa_delete(ProjectReference).where(
                    (col(ProjectReference.project_id) == project_id)
                    & (col(ProjectReference.reference_id) == reference_id)
                )
            )
            if result.rowcount == 0:
                raise ValueError(
                    f"project {project_id} does not hold reference "
                    f"{reference_id}"
                )
            job = session.scalar(
                select(PdfIngestJob).where(
                    col(PdfIngestJob.reference_id) == reference_id
                )
            )
            if job is None:
                session.commit()
                return None
            session.execute(
                sa_delete(PdfJobProject).where(
                    (col(PdfJobProject.job_id) == job.job_id)
                    & (col(PdfJobProject.project_id) == project_id)
                )
            )
            pdf_sha256 = self._orphan_pdf_job_if_unheld(session, job)
            session.commit()
            return pdf_sha256

    # ------------------------------------------------------------------
    # Last-active project
    # ------------------------------------------------------------------

    def get_user_last_project(self, user_id: UUID) -> int | None:
        """Return the ``project_id`` of the user's last active project."""
        with Session(self.engine) as session:
            row = session.get(UserLastProject, user_id)
            return row.project_id if row is not None else None

    def set_user_last_project(self, user_id: UUID, project_id: int) -> None:
        """Record ``project_id`` as the user's last active project."""
        with Session(self.engine) as session:
            session.execute(
                insert(UserLastProject)
                .values(user_id=user_id, project_id=project_id)
                .on_conflict_do_update(
                    index_elements=["user_id"],
                    set_={"project_id": project_id},
                )
            )
            session.commit()

    # ------------------------------------------------------------------
    # Project-scoped annotation queue
    # ------------------------------------------------------------------

    def get_project_annotation_queue(
        self, project_id: int, user_id: UUID
    ) -> list[str]:
        """Return identifiers of references in the project not yet completed
        by the user.

        :returns: PubMed ID strings where available, otherwise DOIs.
        """
        with Session(self.engine) as session:
            completed = select(col(AnnotationSnapshot.reference_id)).where(
                (col(AnnotationSnapshot.project_id) == project_id)
                & (col(AnnotationSnapshot.user_id) == user_id)
            )
            stmt = (
                select(col(Reference.pubmed_id), col(Reference.doi))
                .join(
                    ProjectReference,
                    col(ProjectReference.reference_id)
                    == Reference.reference_id,
                )
                .where(col(ProjectReference.project_id) == project_id)
                .where(col(Reference.reference_id).not_in(completed))
            )
            return [
                str(pubmed_id) if pubmed_id is not None else doi
                for pubmed_id, doi in session.execute(stmt).all()
            ]

    # ------------------------------------------------------------------
    # Curation
    # ------------------------------------------------------------------

    def get_curation_queue(self, project_id: int) -> list[Reference]:
        """Return references in the project that have reached the required
        number of completed annotator snapshots and are ready for curation.
        """
        with Session(self.engine) as session:
            project = session.get(Project, project_id)
            if project is None:
                return []
            threshold = project.required_annotators
            subq = (
                select(col(AnnotationSnapshot.reference_id))
                .where(col(AnnotationSnapshot.project_id) == project_id)
                .group_by(col(AnnotationSnapshot.reference_id))
                .having(
                    func.count(func.distinct(AnnotationSnapshot.user_id))
                    >= threshold
                )
                .subquery()
            )
            return list(
                session.scalars(
                    select(Reference).join(
                        subq, subq.c.reference_id == Reference.reference_id
                    )
                ).all()
            )

    def get_annotator_snapshots(
        self, project_id: int, reference_id: int
    ) -> list[AnnotatorSnapshot]:
        """Return the completed annotation snapshots for all annotators on a
        reference within a project.

        Used by the curation view to compare annotations across annotators
        and flag disagreements.
        """
        with Session(self.engine) as session:
            all_snaps = list(
                session.scalars(
                    select(AnnotationSnapshot)
                    .where(col(AnnotationSnapshot.project_id) == project_id)
                    .where(col(AnnotationSnapshot.reference_id) == reference_id)
                    .order_by(col(AnnotationSnapshot.snapshot_id))
                ).all()
            )
            # Keep only the latest snapshot per user (highest snapshot_id).
            latest: dict[UUID, AnnotationSnapshot] = {}
            for s in all_snaps:
                latest[s.user_id] = s
            snapshots = list(latest.values())
            result = []
            for snap in snapshots:
                user = session.get(User, snap.user_id)
                if user is None:
                    continue
                pointers = list(
                    session.scalars(
                        select(Pointer)
                        .join(
                            SnapshotPointer,
                            (
                                col(Pointer.reference_id)
                                == SnapshotPointer.reference_id
                            )
                            & (
                                col(Pointer.entity_id)
                                == SnapshotPointer.entity_id
                            )
                            & (col(Pointer.offset) == SnapshotPointer.offset)
                            & (col(Pointer.length) == SnapshotPointer.length)
                            & (col(Pointer.field) == SnapshotPointer.field),
                        )
                        .where(
                            col(SnapshotPointer.snapshot_id) == snap.snapshot_id
                        )
                    ).all()
                )
                relation_ids = list(
                    session.scalars(
                        select(col(SnapshotRelation.relation_id)).where(
                            col(SnapshotRelation.snapshot_id)
                            == snap.snapshot_id
                        )
                    ).all()
                )
                relations = (
                    list(
                        session.scalars(
                            select(Relation).where(
                                col(Relation.relation_id).in_(relation_ids)
                            )
                        ).all()
                    )
                    if relation_ids
                    else []
                )
                result.append(
                    AnnotatorSnapshot(
                        user=user,
                        reference_id=reference_id,
                        pointers=pointers,
                        relations=relations,
                        created_at=snap.created_at,
                    )
                )
            return result

    def save_curated_annotation(
        self,
        project_id: int,
        reference_id: int,
        curator_id: UUID,
        pointers: list[Pointer],
        relations: list[Relation],
    ) -> int:
        """Persist a curator's curated annotation, replacing any previous one.

        :returns: The ``curated_id`` of the stored record.
        """
        content_hash = _content_hash(pointers, relations)
        now = datetime.now(UTC)
        with Session(self.engine) as session:
            existing = session.scalar(
                select(CuratedAnnotation)
                .where(col(CuratedAnnotation.project_id) == project_id)
                .where(col(CuratedAnnotation.reference_id) == reference_id)
                .where(col(CuratedAnnotation.curator_id) == curator_id)
            )
            if existing is not None:
                session.execute(
                    sa_delete(CuratedAnnotationPointer).where(
                        col(CuratedAnnotationPointer.curated_id)
                        == existing.curated_id
                    )
                )
                session.execute(
                    sa_delete(CuratedAnnotationRelation).where(
                        col(CuratedAnnotationRelation.curated_id)
                        == existing.curated_id
                    )
                )
                session.execute(
                    sa_delete(CuratedAnnotation).where(
                        col(CuratedAnnotation.curated_id) == existing.curated_id
                    )
                )
            curated_id: int = _new_id(
                session.execute(
                    insert(CuratedAnnotation)
                    .values(
                        project_id=project_id,
                        reference_id=reference_id,
                        curator_id=curator_id,
                        content_hash=content_hash,
                        created_at=now,
                    )
                    .returning(col(CuratedAnnotation.curated_id))
                ).scalar_one()
            )
            for pointer in pointers:
                session.execute(
                    insert(CuratedAnnotationPointer)
                    .values(
                        curated_id=curated_id,
                        reference_id=pointer.reference_id,
                        entity_id=pointer.entity_id,
                        offset=pointer.offset,
                        length=pointer.length,
                        field=pointer.field,
                    )
                    .on_conflict_do_nothing()
                )
            for rel in relations:
                relation_id: int = _new_id(
                    session.execute(
                        insert(Relation)
                        .values(rel.model_dump(exclude_none=True))
                        .on_conflict_do_update(
                            index_elements=["predicate", "subject", "object"],
                            set_={
                                "predicate": Relation.predicate,
                                "subject": Relation.subject,
                                "object": Relation.object,
                            },
                        )
                        .returning(col(Relation.relation_id))
                    ).scalar_one()
                )
                session.execute(
                    insert(CuratedAnnotationRelation)
                    .values(curated_id=curated_id, relation_id=relation_id)
                    .on_conflict_do_nothing()
                )
            session.commit()
        return curated_id

    def get_curated_annotation(
        self, project_id: int, reference_id: int, curator_id: UUID
    ) -> AnnotatorSnapshot | None:
        """Return a curator's curated annotation as an
        :class:`AnnotatorSnapshot`, or ``None`` if it does not exist yet.
        """
        with Session(self.engine) as session:
            curated = session.scalar(
                select(CuratedAnnotation)
                .where(col(CuratedAnnotation.project_id) == project_id)
                .where(col(CuratedAnnotation.reference_id) == reference_id)
                .where(col(CuratedAnnotation.curator_id) == curator_id)
            )
            if curated is None:
                return None
            curator = session.get(User, curator_id)
            if curator is None:
                return None
            pointers = list(
                session.scalars(
                    select(Pointer)
                    .join(
                        CuratedAnnotationPointer,
                        (
                            col(Pointer.reference_id)
                            == CuratedAnnotationPointer.reference_id
                        )
                        & (
                            col(Pointer.entity_id)
                            == CuratedAnnotationPointer.entity_id
                        )
                        & (
                            col(Pointer.offset)
                            == CuratedAnnotationPointer.offset
                        )
                        & (
                            col(Pointer.length)
                            == CuratedAnnotationPointer.length
                        )
                        & (
                            col(Pointer.field) == CuratedAnnotationPointer.field
                        ),
                    )
                    .where(
                        col(CuratedAnnotationPointer.curated_id)
                        == curated.curated_id
                    )
                ).all()
            )
            relation_ids = list(
                session.scalars(
                    select(col(CuratedAnnotationRelation.relation_id)).where(
                        col(CuratedAnnotationRelation.curated_id)
                        == curated.curated_id
                    )
                ).all()
            )
            relations = (
                list(
                    session.scalars(
                        select(Relation).where(
                            col(Relation.relation_id).in_(relation_ids)
                        )
                    ).all()
                )
                if relation_ids
                else []
            )
            return AnnotatorSnapshot(
                user=curator,
                reference_id=reference_id,
                pointers=pointers,
                relations=relations,
                created_at=curated.created_at,
            )

    def get_relation(
        self, predicate: str, subject: str, object: str
    ) -> Relation | None:
        with Session(self.engine) as session:
            return session.execute(
                select(Relation)
                .where(col(Relation.subject) == subject)
                .where(col(Relation.object) == object)
                .where(col(Relation.predicate) == predicate)
            ).scalar_one_or_none()

    def get_reference_annotation(
        self, reference_id: int, user_id: UUID, project_id: int
    ) -> ReferenceAnnotation:
        """Retrieve reference annotation from the database.

        Returns the annotation corresponding to the latest AnnotationState for
        the given (project, user, reference) triple. ``completed`` is True when
        the latest state's content hash matches the most recent
        AnnotationSnapshot for the same triple.

        :param reference_id: Key of the reference to retrieve annotations for.
        :param user_id: User id to retrieve annotations for.
        :param project_id: Project the annotation belongs to.
        :return: ReferenceAnnotation model for ``reference_id`` and ``user_id``.
        :raises ValueError: If reference or user not found.
        """
        with Session(self.engine) as session:
            reference = session.get(Reference, reference_id)
            if reference is None:
                raise ValueError(
                    f"Reference with reference_id {reference_id} not found"
                )

            user = session.get(User, user_id)
            if user is None:
                raise ValueError(f"User with user_id {user_id} not found")

            # Latest state for this (project, user, reference) triple.
            latest_state = session.scalar(
                select(AnnotationState)
                .where(col(AnnotationState.project_id) == project_id)
                .where(col(AnnotationState.user_id) == user_id)
                .where(
                    col(AnnotationState.reference_id) == reference.reference_id
                )
                .order_by(col(AnnotationState.state_id).desc())
                .limit(1)
            )

            if latest_state is None:
                return ReferenceAnnotation(
                    project_id=project_id,
                    user=User.model_validate(user),
                    reference=Reference.model_validate(reference),
                    pointers=[],
                    relations=[],
                    completed=False,
                    last_updated=datetime.now(UTC),
                )

            # Load pointers via JOIN with StatePointer.
            pointers = list(
                session.scalars(
                    select(Pointer)
                    .join(
                        StatePointer,
                        (col(Pointer.reference_id) == StatePointer.reference_id)
                        & (col(Pointer.entity_id) == StatePointer.entity_id)
                        & (col(Pointer.offset) == StatePointer.offset)
                        & (col(Pointer.length) == StatePointer.length)
                        & (col(Pointer.field) == StatePointer.field),
                    )
                    .where(col(StatePointer.state_id) == latest_state.state_id)
                )
            )

            # Load the entities referenced by those pointers.
            # Pointer.entity_id stores the CURIE; Entity is looked up by curie.
            entity_curies = {p.entity_id for p in pointers}
            entities: list[EntityAnnotation] = []
            if entity_curies:
                entity_rows = list(
                    session.scalars(
                        select(Entity).where(
                            col(Entity.curie).in_(entity_curies)
                        )
                    )
                )

                # Resolve every entity's names in a single query. This is the
                # hottest read path (annotation-open) and an article can
                # reference hundreds of distinct entities; the old code ran two
                # queries per entity (preferred + synonyms) → a 2N N+1.
                internal_ids = [
                    e.entity_id for e in entity_rows if e.entity_id is not None
                ]
                preferred_by_entity: dict[int, str] = {}
                synonyms_by_entity: dict[int, list[str]] = {
                    eid: [] for eid in internal_ids
                }
                if internal_ids:
                    name_rows = session.execute(
                        select(
                            col(EntityName.entity_id),
                            col(Name.label),
                            col(EntityName.is_preferred),
                        )
                        .join(Name, col(Name.id) == EntityName.name_id)
                        .where(col(EntityName.entity_id).in_(internal_ids))
                        .order_by(col(EntityName.entity_id), col(EntityName.id))
                    ).all()
                    for ent_id, label, is_preferred in name_rows:
                        if is_preferred:
                            preferred_by_entity.setdefault(ent_id, label)
                        else:
                            synonyms_by_entity[ent_id].append(label)

                for entity in entity_rows:
                    # A selected row always carries its PK, and these rows
                    # were matched on curie, so neither is really None; the
                    # model types both optional for the pre-flush state.
                    eid = entity.entity_id
                    if eid is None or entity.curie is None:
                        continue
                    entities.append(
                        EntityAnnotation(
                            entity_id=entity.curie,
                            preferred_name=preferred_by_entity.get(eid, ""),
                            kind=entity.type,
                            synonyms=synonyms_by_entity[eid],
                            confirmed=entity.confirmed,
                            is_class=entity.is_class,
                        )
                    )

            # Load relations via JOIN with StateRelation.
            relations = list(
                session.scalars(
                    select(Relation)
                    .join(
                        StateRelation,
                        col(Relation.relation_id) == StateRelation.relation_id,
                    )
                    .where(col(StateRelation.state_id) == latest_state.state_id)
                )
            )

            # Completed when the latest snapshot for this (project, user,
            # reference) triple has the same content hash.
            latest_snapshot = session.scalar(
                select(AnnotationSnapshot)
                .where(col(AnnotationSnapshot.project_id) == project_id)
                .where(col(AnnotationSnapshot.user_id) == user_id)
                .where(
                    col(AnnotationSnapshot.reference_id)
                    == reference.reference_id
                )
                .order_by(col(AnnotationSnapshot.snapshot_id).desc())
                .limit(1)
            )
            completed = (
                latest_snapshot is not None
                and latest_snapshot.content_hash == latest_state.content_hash
            )

            return ReferenceAnnotation(
                project_id=project_id,
                user=User.model_validate(user),
                reference=Reference.model_validate(reference),
                entities=entities,
                pointers=pointers,
                relations=relations,
                completed=completed,
                last_updated=latest_state.recorded_at,
            )

    def store_ontology(
        self,
        name: str,
        prefix: str,
        uri: str,
        version: str | None = None,
    ) -> int:
        """Create or update an Ontology record. Returns ``ontology_id``.

        Conflicts are resolved on ``prefix``, which must be unique.
        """
        with Session(self.engine) as session:
            ontology_id: int = _new_id(
                session.execute(
                    insert(Ontology)
                    .values(name=name, prefix=prefix, uri=uri, version=version)
                    .on_conflict_do_update(
                        index_elements=["prefix"],
                        set_={
                            "name": Ontology.name,
                            "uri": Ontology.uri,
                            "version": Ontology.version,
                        },
                    )
                    .returning(col(Ontology.ontology_id))
                ).scalar_one()
            )
            session.commit()
        return ontology_id

    def load_ontology_entities(
        self,
        ontology_id: int,
        entities: Iterable[EntityAnnotation],
        batch_size: int = 500,
    ) -> int:
        """Bulk-load entities from an ontology into the database.

        Each entity's ``entity_id`` field is treated as the CURIE. Names and
        synonyms are upserted into the ``Name`` / ``EntityName`` tables.

        Rows are committed in batches of ``batch_size`` for memory efficiency.
        The FTS5 sync triggers are suppressed for the duration and the index is
        rebuilt once at the end, which is much faster than paying per-row
        trigger cost for large ontologies.

        Returns the total number of entities processed.
        """
        total = 0
        batch: list[EntityAnnotation] = []
        with self._fts_bulk_reindex():
            for entity in entities:
                batch.append(entity)
                if len(batch) >= batch_size:
                    self._load_entity_batch(ontology_id, batch)
                    total += len(batch)
                    batch = []
            if batch:
                self._load_entity_batch(ontology_id, batch)
                total += len(batch)
        self._refresh_planner_stats()
        return total

    def _refresh_planner_stats(self) -> None:
        """Refresh SQLite's query-planner statistics after a bulk entity load.

        Without stats the planner ignores ``ix_entityname_name_id`` and drives
        ``search_entities`` off a full ``Entity.is_class`` scan — O(entities)
        per search-as-you-type keystroke (~325 ms at 20k entities). ``PRAGMA
        optimize`` makes it seek the FTS match set through ``name_id`` instead
        (~2.5 ms, flat as the ontology grows). ``analysis_limit`` bounds the
        sampling cost so this stays cheap on very large ontologies.
        """
        with self.engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA analysis_limit=1000")
            conn.exec_driver_sql("PRAGMA optimize")

    def _load_entity_batch(  # noqa: C901
        self, ontology_id: int, entities: list[EntityAnnotation]
    ) -> None:
        """Upsert a batch of ontology entities and their names set-at-a-time.

        Each phase is a handful of multi-row statements rather than ~7
        round-trips per entity: upsert every Entity, resolve their ids, upsert
        every distinct Name, reset the batch's preferred flags once, then upsert
        every EntityName link. On conflict an Entity keeps its ``type`` /
        ``ontology_id`` and only refreshes ``is_class`` (as the prior per-row
        upsert did).
        """
        # A multi-row ON CONFLICT DO UPDATE cannot touch the same row twice, so
        # dedupe by curie within the batch (later occurrence wins, matching the
        # old sequential upserts).
        by_curie: dict[str, EntityAnnotation] = {
            entity.entity_id: entity for entity in entities
        }
        deduped = list(by_curie.values())
        if not deduped:
            return

        with Session(self.engine) as session:
            entity_rows = [
                {
                    "curie": entity.entity_id,
                    "type": entity.kind,
                    "ontology_id": ontology_id,
                    "is_class": entity.is_class,
                }
                for entity in deduped
            ]
            for chunk in _chunks(entity_rows, _MAX_SQL_VARIABLES // 4):
                stmt = insert(Entity).values(chunk)
                session.execute(
                    stmt.on_conflict_do_update(
                        index_elements=["curie"],
                        set_={"is_class": stmt.excluded.is_class},
                    )
                )

            curie_to_id: dict[str, int] = {}
            curies = [entity.entity_id for entity in deduped]
            for curie_chunk in _chunks(curies, _MAX_SQL_VARIABLES):
                curie_to_id.update(
                    (k, v)
                    for k, v in session.execute(
                        select(col(Entity.curie), col(Entity.entity_id)).where(
                            col(Entity.curie).in_(curie_chunk)
                        )
                    ).all()
                    if k is not None and v is not None
                )

            # Build the per-entity name lists and the distinct label set. Drop
            # any synonym equal to the preferred name so its EntityName link
            # can't be demoted to is_preferred=False (matches store_annotation).
            names_by_entity: dict[int, list[tuple[str, bool]]] = {}
            distinct_labels: dict[str, None] = {}
            for entity in deduped:
                entity_id = curie_to_id[entity.entity_id]
                labels = [(entity.preferred_name, True)] + [
                    (s, False)
                    for s in entity.synonyms
                    if s != entity.preferred_name
                ]
                names_by_entity[entity_id] = labels
                for label, _ in labels:
                    distinct_labels[label] = None

            label_list = list(distinct_labels)
            for label_chunk in _chunks(label_list, _MAX_SQL_VARIABLES):
                session.execute(
                    insert(Name)
                    .values([{"label": label} for label in label_chunk])
                    .on_conflict_do_nothing(index_elements=["label"])
                )
            label_to_id: dict[str, int] = {}
            for label_chunk in _chunks(label_list, _MAX_SQL_VARIABLES):
                label_to_id.update(
                    (k, v)
                    for k, v in session.execute(
                        select(col(Name.label), col(Name.id)).where(
                            col(Name.label).in_(label_chunk)
                        )
                    ).all()
                    if k is not None and v is not None
                )

            # Reset preferred flags across the batch in one UPDATE so a
            # preferred name changed across re-imports doesn't leave two
            # flagged rows.
            entity_ids = list(names_by_entity)
            for id_chunk in _chunks(entity_ids, _MAX_SQL_VARIABLES):
                session.execute(
                    update(EntityName)
                    .where(col(EntityName.entity_id).in_(id_chunk))
                    .values(is_preferred=False)
                )

            # Collapse duplicate (entity_id, name_id) pairs (e.g. a repeated
            # synonym) into one row, preferring is_preferred=True.
            link_flags: dict[tuple[int, int], bool] = {}
            for entity_id, labels in names_by_entity.items():
                for label, is_preferred in labels:
                    key = (entity_id, label_to_id[label])
                    link_flags[key] = link_flags.get(key, False) or is_preferred
            link_rows = [
                {"entity_id": eid, "name_id": nid, "is_preferred": pref}
                for (eid, nid), pref in link_flags.items()
            ]
            for link_chunk in _chunks(link_rows, _MAX_SQL_VARIABLES // 3):
                stmt = insert(EntityName).values(link_chunk)
                session.execute(
                    stmt.on_conflict_do_update(
                        index_elements=["entity_id", "name_id"],
                        set_={"is_preferred": stmt.excluded.is_preferred},
                    )
                )

            session.commit()

    def rebuild_fts(self) -> None:
        """Rebuild the FTS5 name index from the current Name table contents.

        Used by ``_fts_bulk_reindex`` after a bulk write that ran with the sync
        triggers dropped; not needed for ordinary single-row writes, which the
        triggers keep in sync.
        """
        with self.engine.begin() as conn:
            conn.execute(
                text("INSERT INTO name_fts(name_fts) VALUES ('rebuild')")
            )

    def load_ontology_triples(self, triples: list[ParsedTriple]) -> int:
        """Load ontology triples into the Triple table.

        Resolves CURIE strings to integer entity PKs. Triples whose subject
        or object CURIE is not found in the Entity table are silently skipped
        (this can happen when an ontology imports terms from another ontology
        that has not yet been loaded).

        Returns the number of triples stored.
        """
        if not triples:
            return 0

        with Session(self.engine) as session:
            # Resolve all referenced CURIEs to integer entity IDs, chunking the
            # IN clause so a large ontology can't overflow the parameter limit.
            all_curies = list(
                {t.subject_curie for t in triples}
                | {t.object_curie for t in triples if t.object_curie}
            )
            curie_to_id: dict[str, int] = {}
            for curie_chunk in _chunks(all_curies, _MAX_SQL_VARIABLES):
                curie_to_id.update(
                    (k, v)
                    for k, v in session.execute(
                        select(col(Entity.curie), col(Entity.entity_id)).where(
                            col(Entity.curie).in_(curie_chunk)
                        )
                    ).all()
                    if k is not None and v is not None
                )

            rows: list[Row] = []
            for triple in triples:
                subject_id = curie_to_id.get(triple.subject_curie)
                if subject_id is None:
                    continue
                object_id = (
                    curie_to_id.get(triple.object_curie)
                    if triple.object_curie
                    else None
                )
                rows.append(
                    {
                        "subject_id": subject_id,
                        "predicate": triple.predicate,
                        "object_id": object_id,
                        "object_literal": triple.object_literal,
                    }
                )

            for row_chunk in _chunks(rows, _MAX_SQL_VARIABLES // 4):
                session.execute(
                    insert(Triple).values(row_chunk).on_conflict_do_nothing()
                )

            session.commit()
        return len(rows)

    def load_ontology_properties(
        self, ontology_id: int, properties: list[ParsedProperty]
    ) -> int:
        """Load OWL object properties into the OntologyProperty table.

        Upserts on (ontology_id, curie): re-importing an ontology refreshes
        labels, domain, and range without creating duplicates.

        Returns the number of properties stored.
        """
        if not properties:
            return 0
        # Dedupe by curie within the batch (later wins) for the multi-row
        # upsert, which cannot touch the same (ontology_id, curie) row twice.
        by_curie: dict[str, ParsedProperty] = {
            prop.curie: prop for prop in properties
        }
        rows = [
            {
                "ontology_id": ontology_id,
                "curie": prop.curie,
                "label": prop.label,
                "domain_curie": prop.domain_curie,
                "range_curie": prop.range_curie,
            }
            for prop in by_curie.values()
        ]
        with Session(self.engine) as session:
            for chunk in _chunks(rows, _MAX_SQL_VARIABLES // 5):
                stmt = insert(OntologyProperty).values(chunk)
                session.execute(
                    stmt.on_conflict_do_update(
                        index_elements=["ontology_id", "curie"],
                        set_={
                            "label": stmt.excluded.label,
                            "domain_curie": stmt.excluded.domain_curie,
                            "range_curie": stmt.excluded.range_curie,
                        },
                    )
                )
            session.commit()
        return len(properties)

    def get_project_properties(self, project_id: int) -> list[OntologyProperty]:
        """Return all OWL object properties from ontologies assigned to a
        project."""
        with Session(self.engine) as session:
            rows = list(
                session.scalars(
                    select(OntologyProperty)
                    .join(
                        ProjectOntology,
                        col(OntologyProperty.ontology_id)
                        == ProjectOntology.ontology_id,
                    )
                    .where(col(ProjectOntology.project_id) == project_id)
                    .order_by(OntologyProperty.label)
                )
            )
            return rows

    def list_ontologies(self) -> list[Ontology]:
        """Return all ontologies stored in the database."""
        with Session(self.engine) as session:
            return list(session.scalars(select(Ontology)))

    def get_entity_types(self, query: str = "") -> list[EntityAnnotation]:
        """Return all entity classes available for annotation.

        Returns every entity in the ontology (leaf nodes included), optionally
        filtered by ``query`` against preferred name or CURIE.
        Results are sorted by preferred name.
        """
        pref_en = aliased(EntityName)
        pref_name = aliased(Name)

        stmt = (
            select(
                col(Entity.curie),
                col(Entity.type),
                sa_label("preferred_name", col(pref_name.label)),
            )
            .outerjoin(
                pref_en,
                (col(pref_en.entity_id) == Entity.entity_id)
                & col(pref_en.is_preferred),
            )
            .outerjoin(pref_name, col(pref_name.id) == pref_en.name_id)
            .where(col(Entity.curie).isnot(None), col(Entity.is_class) == True)  # noqa: E712
        )

        if query:
            q = f"%{query}%"
            stmt = stmt.where(
                or_(
                    col(pref_name.label).ilike(q),
                    col(Entity.curie).ilike(q),
                )
            )

        with Session(self.engine) as session:
            rows = session.execute(stmt).fetchall()

        q_lower = query.strip().lower()

        def rank(e: EntityAnnotation) -> tuple[int, str]:
            name = e.preferred_name.lower()
            if name == q_lower:
                return (0, name)
            if name.startswith(q_lower):
                return (1, name)
            return (2, name)

        return sorted(
            [
                EntityAnnotation(
                    entity_id=row.curie,
                    preferred_name=row.preferred_name or row.curie or "",
                    kind=row.type or "",
                    synonyms=[],
                    is_class=True,
                )
                for row in rows
            ],
            key=rank,
        )

    def get_ontology_entities(
        self,
        ontology_id: int,
        limit: int = 50,
        offset: int = 0,
        curie_filter: str = "",
        name_filter: str = "",
        type_filter: str = "",
    ) -> tuple[list[EntityAnnotation], int]:
        """Return a page of entities for an ontology and the total count."""
        with Session(self.engine) as session:
            pref_en = aliased(EntityName)
            pref_name = aliased(Name)

            base = (
                select(
                    col(Entity.entity_id),
                    col(Entity.curie),
                    col(Entity.type),
                    sa_label("preferred_name", col(pref_name.label)),
                )
                .outerjoin(
                    pref_en,
                    (col(pref_en.entity_id) == Entity.entity_id)
                    & col(pref_en.is_preferred),
                )
                .outerjoin(pref_name, col(pref_name.id) == pref_en.name_id)
                .where(col(Entity.ontology_id) == ontology_id)
            )

            if curie_filter:
                base = base.where(col(Entity.curie).ilike(f"%{curie_filter}%"))
            if name_filter:
                base = base.where(
                    col(pref_name.label).ilike(f"%{name_filter}%")
                )
            if type_filter:
                base = base.where(col(Entity.type).ilike(f"%{type_filter}%"))

            total: int = (
                session.scalar(
                    select(func.count()).select_from(base.subquery())
                )
                or 0
            )

            rows = session.execute(
                base.order_by(Entity.type, col(Entity.entity_id))
                .limit(limit)
                .offset(offset)
            ).fetchall()

            return [
                EntityAnnotation(
                    entity_id=row.curie or str(row.entity_id),
                    preferred_name=row.preferred_name or "",
                    kind=row.type,
                    synonyms=[],
                )
                for row in rows
            ], total

    def get_ontology_triples(
        self,
        ontology_id: int,
        limit: int = 50,
        offset: int = 0,
        subject_filter: str = "",
        predicate_filter: str = "",
        object_filter: str = "",
    ) -> tuple[list[Row], int]:
        """Return a page of triples whose subject belongs to the ontology.

        Each dict has: subject_curie, subject_name, predicate, object_curie,
        object_name, object_literal.  Returns (rows, total_count).
        """
        with Session(self.engine) as session:
            subject_ent = aliased(Entity)
            object_ent = aliased(Entity)

            base = (
                select(
                    col(Triple.predicate),
                    col(Triple.object_literal),
                    sa_label("subject_curie", col(subject_ent.curie)),
                    sa_label("object_curie", col(object_ent.curie)),
                )
                .join(
                    subject_ent, col(Triple.subject_id) == subject_ent.entity_id
                )
                .outerjoin(
                    object_ent, col(Triple.object_id) == object_ent.entity_id
                )
                .where(col(subject_ent.ontology_id) == ontology_id)
            )

            if subject_filter:
                base = base.where(
                    col(subject_ent.curie).ilike(f"%{subject_filter}%")
                )
            if predicate_filter:
                base = base.where(
                    col(Triple.predicate).ilike(f"%{predicate_filter}%")
                )
            if object_filter:
                base = base.where(
                    or_(
                        col(object_ent.curie).ilike(f"%{object_filter}%"),
                        col(Triple.object_literal).ilike(f"%{object_filter}%"),
                    )
                )

            total: int = (
                session.scalar(
                    select(func.count()).select_from(base.subquery())
                )
                or 0
            )

            rows = session.execute(
                base.order_by(subject_ent.curie, Triple.predicate)
                .limit(limit)
                .offset(offset)
            ).fetchall()

            # Resolve preferred names for all referenced CURIEs in one query
            all_curies = {r.subject_curie for r in rows if r.subject_curie} | {
                r.object_curie for r in rows if r.object_curie
            }
            curie_to_name: dict[str, str] = {}
            if all_curies:
                pref_name = aliased(Name)
                for curie, label in session.execute(
                    select(col(Entity.curie), col(pref_name.label))
                    .join(
                        EntityName,
                        col(EntityName.entity_id) == Entity.entity_id,
                    )
                    .join(pref_name, col(pref_name.id) == EntityName.name_id)
                    .where(
                        col(EntityName.is_preferred) == True,  # noqa: E712
                        col(Entity.curie).in_(all_curies),
                    )
                ).fetchall():
                    if curie:
                        curie_to_name[curie] = label

            return [
                {
                    "subject_curie": r.subject_curie,
                    "subject_name": curie_to_name.get(
                        r.subject_curie or "", ""
                    ),
                    "predicate": r.predicate,
                    "object_curie": r.object_curie,
                    "object_name": (
                        curie_to_name.get(r.object_curie, "")
                        if r.object_curie
                        else None
                    ),
                    "object_literal": r.object_literal,
                }
                for r in rows
            ], total

    def get_ontology_properties_by_id(
        self, ontology_id: int
    ) -> list[OntologyProperty]:
        """Return all object properties defined in a specific ontology."""
        with Session(self.engine) as session:
            return list(
                session.scalars(
                    select(OntologyProperty)
                    .where(col(OntologyProperty.ontology_id) == ontology_id)
                    .order_by(OntologyProperty.label)
                )
            )

    def delete_ontology(self, ontology_id: int) -> None:
        """Delete an ontology and cascade-remove its entities, names, and
        triples.

        Raises OntologyInUseError if any Pointer or Relation rows reference the
        ontology's entities — the ontology must be free of annotations first.
        """
        with Session(self.engine) as session:
            entity_curies = select(col(Entity.curie)).where(
                col(Entity.ontology_id) == ontology_id
            )
            annotation_count = session.scalar(
                select(func.count()).where(
                    or_(
                        exists(
                            select(col(Pointer.entity_id)).where(
                                col(Pointer.entity_id).in_(entity_curies)
                            )
                        ),
                        exists(
                            select(col(Relation.relation_id)).where(
                                or_(
                                    col(Relation.subject).in_(entity_curies),
                                    col(Relation.object).in_(entity_curies),
                                )
                            )
                        ),
                    )
                )
            )
            if annotation_count:
                raise OntologyInUseError(
                    "This ontology has annotations referencing its entities "
                    "and cannot be deleted. Remove the annotations first."
                )

            entity_ids: list[int] = list(
                session.scalars(
                    select(col(Entity.entity_id)).where(
                        col(Entity.ontology_id) == ontology_id
                    )
                )
            )

            if entity_ids:
                session.execute(
                    sa_delete(Triple).where(
                        or_(
                            col(Triple.subject_id).in_(entity_ids),
                            col(Triple.object_id).in_(entity_ids),
                        )
                    )
                )

                name_ids: list[int] = list(
                    session.scalars(
                        select(col(EntityName.name_id)).where(
                            col(EntityName.entity_id).in_(entity_ids)
                        )
                    )
                )

                session.execute(
                    sa_delete(EntityName).where(
                        col(EntityName.entity_id).in_(entity_ids)
                    )
                )

                if name_ids:
                    still_used = set(
                        session.scalars(
                            select(col(EntityName.name_id)).where(
                                col(EntityName.name_id).in_(name_ids)
                            )
                        )
                    )
                    orphaned = [n for n in name_ids if n not in still_used]
                    if orphaned:
                        session.execute(
                            sa_delete(Name).where(col(Name.id).in_(orphaned))
                        )

                session.execute(
                    sa_delete(Entity).where(
                        col(Entity.entity_id).in_(entity_ids)
                    )
                )

            session.execute(
                sa_delete(OntologyProperty).where(
                    col(OntologyProperty.ontology_id) == ontology_id
                )
            )
            session.execute(
                sa_delete(ProjectOntology).where(
                    col(ProjectOntology.ontology_id) == ontology_id
                )
            )
            session.execute(
                sa_delete(Ontology).where(
                    col(Ontology.ontology_id) == ontology_id
                ),
            )
            session.commit()
            # The `name_ad` trigger removes each deleted Name from `name_fts` as
            # part of the bulk delete above, so no rebuild is needed here.

    def set_curation_decision(
        self,
        project_id: int,
        relation_id: int,
        curator_id: UUID,
        verdict: Verdict,
    ) -> None:
        """Upsert a curator's accept/reject verdict on a relation triple."""
        from datetime import datetime

        with Session(self.engine) as session:
            existing = session.get(
                CurationDecision, (project_id, relation_id, curator_id)
            )
            if existing:
                existing.verdict = verdict
                existing.decided_at = datetime.now(UTC)
            else:
                session.add(
                    CurationDecision(
                        project_id=project_id,
                        relation_id=relation_id,
                        curator_id=curator_id,
                        verdict=verdict,
                        decided_at=datetime.now(UTC),
                    )
                )
            session.commit()

    def get_curation_decisions(
        self, project_id: int, curator_id: UUID
    ) -> dict[int, Verdict]:
        """Return all verdicts a curator has recorded for a project.

        Returns a mapping of relation_id → Verdict.
        """
        with Session(self.engine) as session:
            rows = session.scalars(
                select(CurationDecision).where(
                    col(CurationDecision.project_id) == project_id,
                    col(CurationDecision.curator_id) == curator_id,
                )
            ).all()
        return {row.relation_id: row.verdict for row in rows}

    # ------------------------------------------------------------------
    # PDF ingest queue
    # ------------------------------------------------------------------

    def enqueue_pdf_job(
        self,
        pdf_sha256: str,
        source_path: str,
        project_id: int,
        filename: str | None = None,
    ) -> tuple[PdfIngestJob, bool]:
        """Queue a PDF for parsing and subscribe ``project_id`` to the result.

        A job whose parse already finished links its reference into the
        project here, since no later event will: the worker links the
        subscribers it can see when it commits ``done``, and this
        subscription arrived after that.

        :param pdf_sha256: Hash of the *source* bytes, which is the identity
            of the job; OCR output is non-deterministic, so the render cannot
            be hashed.
        :param filename: What this project's uploader called the file. It
            overwrites whatever an earlier upload to the same project
            recorded, so the name shown is the one the manager last sent —
            the one they would look for to re-upload.
        :return: The job, and whether this call is what created it.
        """
        with Session(self.engine, expire_on_commit=False) as session:
            job_id = session.scalar(
                insert(PdfIngestJob)
                .values(pdf_sha256=pdf_sha256, source_path=source_path)
                .on_conflict_do_nothing(index_elements=["pdf_sha256"])
                .returning(col(PdfIngestJob.job_id))
            )
            created = job_id is not None
            job = (
                session.get(PdfIngestJob, job_id)
                if job_id is not None
                else session.scalar(
                    select(PdfIngestJob).where(
                        col(PdfIngestJob.pdf_sha256) == pdf_sha256
                    )
                )
            )
            if job is None:
                raise RuntimeError(f"PDF job for {pdf_sha256} went missing")
            session.execute(
                insert(PdfJobProject)
                .values(
                    job_id=job.job_id,
                    project_id=project_id,
                    filename=filename,
                )
                .on_conflict_do_update(
                    index_elements=["job_id", "project_id"],
                    set_={"filename": filename},
                )
            )
            if (
                job.status is PdfIngestStatus.done
                and job.reference_id is not None
            ):
                session.execute(
                    insert(ProjectReference)
                    .values(
                        project_id=project_id, reference_id=job.reference_id
                    )
                    .on_conflict_do_nothing()
                )
            session.commit()
            return job, created

    def lease_next_pdf_job(self) -> PdfIngestJob | None:
        """Claim the oldest pending job for this worker, or return ``None``.

        The claim is one conditional UPDATE rather than a read followed by a
        write: SQLite serializes the two statements, so a second worker racing
        for the queue re-runs the subquery against the first one's result and
        picks a different row or none at all.

        The ``attempts`` on the returned job is the lease's epoch, which the
        terminal transitions fence on: see :meth:`complete_pdf_job`.
        """
        oldest_pending = (
            select(col(PdfIngestJob.job_id))
            .where(col(PdfIngestJob.status) == PdfIngestStatus.pending)
            .order_by(col(PdfIngestJob.created_at), col(PdfIngestJob.job_id))
            .limit(1)
            .scalar_subquery()
        )
        with Session(self.engine, expire_on_commit=False) as session:
            job_id = session.scalar(
                update(PdfIngestJob)
                .where(col(PdfIngestJob.job_id) == oldest_pending)
                .values(
                    status=PdfIngestStatus.leased,
                    leased_at=datetime.now(UTC),
                    attempts=col(PdfIngestJob.attempts) + 1,
                )
                .returning(col(PdfIngestJob.job_id))
            )
            if job_id is None:
                return None
            job = session.get(PdfIngestJob, job_id)
            session.commit()
            return job

    def complete_pdf_job(
        self, job_id: int, reference_id: int, attempt: int
    ) -> bool:
        """Record a finished parse and queue its article in every subscriber.

        The link-up shares a transaction with the status change so a project
        subscribing concurrently cannot fall between the two: it is either
        already visible here, or it reads ``done`` and links itself.

        :param attempt: ``attempts`` as the lease reported it. A reclaim that
            hands the job to a second worker bumps that counter, so the
            reclaimed worker's completion matches no row here instead of
            overwriting the reference the second one recorded — which would
            leave the first worker's ``ProjectReference`` rows behind and the
            article twice in every subscriber's queue.
        :return: Whether the job was still this caller's to finish. ``False``
            wrote nothing at all.
        """
        with Session(self.engine) as session:
            matched = session.scalar(
                update(PdfIngestJob)
                .where(
                    col(PdfIngestJob.job_id) == job_id,
                    col(PdfIngestJob.attempts) == attempt,
                )
                .values(
                    status=PdfIngestStatus.done,
                    reference_id=reference_id,
                    leased_at=None,
                    error=None,
                )
                .returning(col(PdfIngestJob.job_id))
            )
            if matched is None:
                return False
            subscribers = session.scalars(
                select(col(PdfJobProject.project_id)).where(
                    col(PdfJobProject.job_id) == job_id
                )
            ).all()
            for project_id in subscribers:
                session.execute(
                    insert(ProjectReference)
                    .values(project_id=project_id, reference_id=reference_id)
                    .on_conflict_do_nothing()
                )
            session.commit()
            return True

    def fail_pdf_job(self, job_id: int, error: str, attempt: int) -> bool:
        """Record a parse that will not be retried.

        :param attempt: the lease's epoch, as :meth:`complete_pdf_job`.
        :return: Whether the job was still this caller's to fail.
        """
        with Session(self.engine) as session:
            matched = session.scalar(
                update(PdfIngestJob)
                .where(
                    col(PdfIngestJob.job_id) == job_id,
                    col(PdfIngestJob.attempts) == attempt,
                )
                .values(
                    status=PdfIngestStatus.failed, error=error, leased_at=None
                )
                .returning(col(PdfIngestJob.job_id))
            )
            session.commit()
            return matched is not None

    def set_pdf_job_progress(
        self, job_id: int, attempt: int, pages_done: int, pages_total: int
    ) -> bool:
        """Record how far the worker has gotten OCRing this job's pages.

        Best-effort telemetry, not a correctness path: a manager watching the
        import page reads it, nothing else does. Fenced by ``attempt`` like
        the terminal transitions, so a reclaimed worker's stray write matches
        no row and is silently dropped rather than clobbering the replacement
        worker's progress.

        :param attempt: the lease's epoch, as :meth:`complete_pdf_job`.
        :return: Whether the job was still this caller's to update.
        """
        with Session(self.engine) as session:
            matched = session.scalar(
                update(PdfIngestJob)
                .where(
                    col(PdfIngestJob.job_id) == job_id,
                    col(PdfIngestJob.attempts) == attempt,
                )
                .values(pages_done=pages_done, pages_total=pages_total)
                .returning(col(PdfIngestJob.job_id))
            )
            session.commit()
            return matched is not None

    def requeue_pdf_job(self, job_id: int, attempt: int) -> bool:
        """Return a job to the queue for another attempt.

        ``attempts`` is left alone: the lease counts the tries, so clearing it
        here would let a job that fails on every attempt cycle forever — and
        the terminal transitions fence on that same counter.

        :param attempt: the lease's epoch, as :meth:`complete_pdf_job`. A
            reclaimed worker must not return a job to the queue while the
            worker that replaced it is still parsing it.
        :return: Whether the job was still this caller's to requeue.
        """
        with Session(self.engine) as session:
            matched = session.scalar(
                update(PdfIngestJob)
                .where(
                    col(PdfIngestJob.job_id) == job_id,
                    col(PdfIngestJob.attempts) == attempt,
                )
                .values(
                    status=PdfIngestStatus.pending, leased_at=None, error=None
                )
                .returning(col(PdfIngestJob.job_id))
            )
            session.commit()
            return matched is not None

    def reclaim_leases(
        self, max_attempts: int, error: str
    ) -> tuple[list[str], int]:
        """Settle every outstanding lease, failing the ones out of attempts.

        For callers that reclaim at start-up, where an outstanding lease is
        by construction held by nobody. ``attempts`` survives a hard kill and
        is never reset, so it is what bounds a document that keeps taking a
        lease without ever finishing a parse: one at ``max_attempts`` is
        failed with ``error`` instead of going back, so the queue drains past
        it and a manager sees it.

        The failing UPDATE runs first so that the requeueing one needs no
        attempt predicate: the rows it would have to exclude have already
        left ``leased``. Both share a transaction, and SQLite admits one
        writer at a time, so no other worker sees the state between them and
        a crash between them commits neither.

        :return: The ``pdf_sha256`` of every lease that was failed — so a
            caller can also clear the figure crops a failed document's last
            attempt left behind, which nothing else ever will — and how many
            were requeued.
        """
        with Session(self.engine) as session:
            spent = session.scalars(
                update(PdfIngestJob)
                .where(
                    col(PdfIngestJob.status) == PdfIngestStatus.leased,
                    col(PdfIngestJob.attempts) >= max_attempts,
                )
                .values(
                    status=PdfIngestStatus.failed, error=error, leased_at=None
                )
                .returning(col(PdfIngestJob.pdf_sha256))
            ).all()
            requeued = session.scalars(
                update(PdfIngestJob)
                .where(col(PdfIngestJob.status) == PdfIngestStatus.leased)
                .values(
                    status=PdfIngestStatus.pending, leased_at=None, error=None
                )
                .returning(col(PdfIngestJob.job_id))
            ).all()
            session.commit()
            return list(spent), len(requeued)

    def pdf_job_project_ids(self, pdf_sha256: str) -> list[int]:
        """Return the projects that may see what this PDF's parse produced.

        Two ways in: subscribed via ``PdfJobProject`` (uploaded/queued the
        PDF directly), or holding a ``ProjectReference`` to the Reference the
        parse produced (added the same article by DOI/PubMed after the fact).
        Either lets a project read the article body, so both let it read the
        figures the body cites.
        """
        with Session(self.engine) as session:
            subscribed = (
                select(col(PdfJobProject.project_id))
                .join(
                    PdfIngestJob,
                    col(PdfIngestJob.job_id) == PdfJobProject.job_id,
                )
                .where(col(PdfIngestJob.pdf_sha256) == pdf_sha256)
            )
            via_reference = (
                select(col(ProjectReference.project_id))
                .join(
                    PdfIngestJob,
                    col(PdfIngestJob.reference_id)
                    == ProjectReference.reference_id,
                )
                .where(col(PdfIngestJob.pdf_sha256) == pdf_sha256)
            )
            return list(session.scalars(subscribed.union(via_reference)).all())

    def list_pdf_jobs_for_project(
        self, project_id: int
    ) -> list[tuple[PdfIngestJob, str | None]]:
        """Return every PDF ingest job the project is subscribed to.

        :return: Each job with the filename *this* project uploaded it under,
            which lives on the subscription because the job is shared.
        """
        with Session(self.engine) as session:
            return [
                (job, filename)
                for job, filename in session.execute(
                    select(PdfIngestJob, col(PdfJobProject.filename))
                    .join(
                        PdfJobProject,
                        col(PdfJobProject.job_id) == PdfIngestJob.job_id,
                    )
                    .where(col(PdfJobProject.project_id) == project_id)
                    .order_by(
                        col(PdfIngestJob.created_at),
                        col(PdfIngestJob.job_id),
                    )
                ).all()
            ]
