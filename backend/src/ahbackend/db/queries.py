import uuid

from d3textdb.schema import (
    AnnotationSnapshot,
    AnnotationState,
    AnnotatorSnapshot,
    CuratedAnnotation,
    CurationDecision,
    EntityAnnotation,
    Ontology,
    OntologyProperty,
    PdfIngestJob,
    Pointer,
    Project,
    ProjectReference,
    Reference,
    ReferenceAnnotation,
    Relation,
    SnapshotPointer,
    SnapshotRelation,
    User,
    UserAuth,
    Verdict,
)
from sqlalchemy import select as sa_select
from sqlmodel import Session, col, select

from ..utils import cse_citation, persisted_id
from ._annodb import annodb

REFERENCE_KEY_PREFIX = "ref:"
"""Marks a queue identifier that carries a reference_id rather than a PubMed
id or a DOI. Bare digits stay PubMed ids so URLs handed out before the key
form existed keep resolving to the same article."""


def _clamp_limit(limit: int) -> int:
    """Guard against SQLite's ``LIMIT -1`` (== unbounded) footgun.

    A zero or negative ``limit`` reaching ``.limit()`` returns the entire table.
    This is defense in depth behind the API-layer ``Query(ge=1, le=…)`` bounds:
    the page-size *cap* stays at the boundary (a 422 there tells the caller),
    so this only enforces the non-negative floor for any internal caller.
    """
    return max(1, limit)


def _clamp_offset(offset: int) -> int:
    return max(0, offset)


def get_user(email: str) -> User | None:
    return annodb.get_user(email)


def search_users(query: str, limit: int = 20) -> list[tuple[User, UserAuth]]:
    with Session(annodb.engine) as session:
        rows = session.execute(
            select(User, UserAuth)
            .join(UserAuth, col(UserAuth.user_id) == User.user_id)
            .where(col(User.email).ilike(f"%{query}%"))
            .limit(_clamp_limit(limit))
        ).all()
        return [(u, a) for u, a in rows]


def get_user_auth(user_id: uuid.UUID) -> UserAuth | None:
    return annodb.get_user_auth(user_id)


def user_has_references(user_id: uuid.UUID) -> bool:
    return annodb.user_has_references(user_id)


def get_reference_by_pubmed_id(pubmed_id: int) -> Reference | None:
    return annodb.get_article_by_pubmed_id(pubmed_id)


def get_reference_by_doi(doi: str) -> Reference | None:
    return annodb.get_reference_by_doi(doi)


def get_reference_by_id(reference_id: int) -> Reference | None:
    with Session(annodb.engine) as session:
        return session.get(Reference, reference_id)


def _ascii_int(text: str) -> int | None:
    """``int(text)`` when ``text`` is a plain run of ASCII digits, else None.

    ``str.isdigit()`` on its own is not that test: it also accepts superscripts
    and other numeric characters that ``int()`` rejects, so guarding with it
    alone turns an unresolvable identifier into a ValueError out of the
    resolver instead of a None the caller can answer 404 to.
    """
    return int(text) if text.isascii() and text.isdigit() else None


def _scoped_to_project(
    reference: Reference | None, project_id: int
) -> Reference | None:
    """``reference``, unless ``project_id`` does not hold it.

    Belonging to the project proves nothing about the reference: identifiers
    are client-supplied and the ``ref:`` form walks a dense primary key, so
    without this check a member of one project reaches every row in the
    table. Answering None rather than raising keeps a foreign reference
    indistinguishable from one that does not exist.
    """
    if reference is None or (
        reference.reference_id not in get_project_reference_ids(project_id)
    ):
        return None
    return reference


def resolve_reference(ref_identifier: str, project_id: int) -> Reference | None:
    """Resolve a queue identifier to its reference within a project.

    The single place that decides what a ``ref`` string from the queue (or
    from a bookmarked URL) means: a ``ref:``-tagged primary key, a DOI, or a
    bare PubMed id. The tag is what keeps the key form from being mistaken for
    a PubMed id of the same digits.
    """
    if ref_identifier.startswith(REFERENCE_KEY_PREFIX):
        key = _ascii_int(ref_identifier.removeprefix(REFERENCE_KEY_PREFIX))
        found = None if key is None else get_reference_by_id(key)
    elif ref_identifier.startswith("10."):
        found = get_reference_by_doi(ref_identifier)
    else:
        pubmed_id = _ascii_int(ref_identifier)
        found = (
            None if pubmed_id is None else get_reference_by_pubmed_id(pubmed_id)
        )
    return _scoped_to_project(found, project_id)


def resolve_stored_reference(
    reference: Reference, project_id: int
) -> Reference | None:
    """The row within ``project_id`` that storing ``reference`` would land on.

    ``store_reference`` matches an existing row on pubmed_id, else doi, else
    the primary key; following the same order is what makes this vet the row
    the write actually touches. A reference carrying none of the three names
    no stored row at all, so it is not in any project.
    """
    if reference.pubmed_id is not None:
        found = get_reference_by_pubmed_id(reference.pubmed_id)
    elif reference.doi is not None:
        found = get_reference_by_doi(reference.doi)
    elif reference.reference_id is not None:
        found = get_reference_by_id(reference.reference_id)
    else:
        found = None
    return _scoped_to_project(found, project_id)


def get_project_reference_ids(project_id: int) -> set[int]:
    return annodb.get_project_reference_ids(project_id)


def list_project_references(project_id: int) -> list[Reference]:
    return annodb.list_project_references(project_id)


def search_entities(
    query: str,
    limit: int = 20,
    project_id: int | None = None,
    is_class: bool = False,
) -> list[EntityAnnotation]:
    return annodb.search_entities(
        query, _clamp_limit(limit), project_id, is_class
    )


def get_entities_by_curies(curies: list[str]) -> list[EntityAnnotation]:
    return annodb.get_entities_by_curies(curies)


def get_entity_project_id(curie: str) -> int | None:
    return annodb.get_entity_project_id(curie)


def get_entity_types(query: str = "") -> list[EntityAnnotation]:
    return annodb.get_entity_types(query)


def list_ontologies() -> list[Ontology]:
    return annodb.list_ontologies()


def get_ontology_entities(
    ontology_id: int,
    limit: int = 50,
    offset: int = 0,
    curie_filter: str = "",
    name_filter: str = "",
    type_filter: str = "",
) -> tuple[list[EntityAnnotation], int]:
    return annodb.get_ontology_entities(
        ontology_id,
        _clamp_limit(limit),
        _clamp_offset(offset),
        curie_filter,
        name_filter,
        type_filter,
    )


def get_ontology_triples(
    ontology_id: int,
    limit: int = 50,
    offset: int = 0,
    subject_filter: str = "",
    predicate_filter: str = "",
    object_filter: str = "",
) -> tuple[list[dict], int]:
    return annodb.get_ontology_triples(
        ontology_id,
        _clamp_limit(limit),
        _clamp_offset(offset),
        subject_filter,
        predicate_filter,
        object_filter,
    )


def get_ontology_properties_by_id(ontology_id: int) -> list[OntologyProperty]:
    return annodb.get_ontology_properties_by_id(ontology_id)


def get_project_properties(project_id: int) -> list[OntologyProperty]:
    return annodb.get_project_properties(project_id)


def list_proposed_properties(
    project_id: int, limit: int = 50, offset: int = 0
) -> tuple[list[dict], int]:
    return annodb.list_proposed_properties(
        project_id, _clamp_limit(limit), _clamp_offset(offset)
    )


def list_proposed_entities(
    project_id: int, limit: int = 50, offset: int = 0
) -> tuple[list[dict], int]:
    return annodb.list_proposed_entities(
        project_id, _clamp_limit(limit), _clamp_offset(offset)
    )


def get_project(project_id: int) -> Project | None:
    return annodb.get_project(project_id)


def list_projects() -> list[Project]:
    return annodb.list_projects()


def list_user_projects(user_id: uuid.UUID) -> list[Project]:
    return annodb.list_user_projects(user_id)


def is_project_creator(user_id: uuid.UUID) -> bool:
    return annodb.is_project_creator(user_id)


def list_users() -> list[tuple[User, UserAuth]]:
    with Session(annodb.engine) as session:
        rows = session.execute(
            select(User, UserAuth).join(
                UserAuth, col(UserAuth.user_id) == User.user_id
            )
        ).all()
        return [(u, a) for u, a in rows]


def get_project_members(project_id: int) -> list[tuple[User, list[str]]]:
    return annodb.get_project_members(project_id)


def get_user_project_roles(user_id: uuid.UUID, project_id: int) -> list[str]:
    return annodb.get_user_project_roles(user_id, project_id)


def get_project_ontologies(project_id: int) -> list[Ontology]:
    return annodb.get_project_ontologies(project_id)


def get_user_last_project(user_id: uuid.UUID) -> int | None:
    return annodb.get_user_last_project(user_id)


def get_project_annotation_queue(
    project_id: int, user_id: uuid.UUID
) -> list[str]:
    return annodb.get_project_annotation_queue(project_id, user_id)


def get_curation_queue(project_id: int) -> list[Reference]:
    return annodb.get_curation_queue(project_id)


def get_annotator_snapshots(
    project_id: int, reference_id: int
) -> list[AnnotatorSnapshot]:
    return annodb.get_annotator_snapshots(project_id, reference_id)


def get_curation_claims(  # noqa: C901
    project_id: int,
) -> tuple[
    dict[tuple[str, str, str], dict[int, dict[str, set[tuple[int, int]]]]],
    dict[int, Reference],
    set[str],
    dict[tuple[str, str, str], int],
]:
    """Return unique relations from all annotator snapshots for a project.

    Returns a 4-tuple:
    - claims_map: (subject, predicate, object) -> {reference_id -> {
          'subject_pointers': set of (offset, length),
          'object_pointers': set of (offset, length)
      }}
    - refs: reference_id -> Reference
    - entity_curies: CURIEs appearing in any claim
    - relation_ids: (subject, predicate, object) -> relation_id
    """
    with Session(annodb.engine) as session:
        snapshots = session.scalars(
            select(AnnotationSnapshot).where(
                AnnotationSnapshot.project_id == project_id
            )
        ).all()

        if not snapshots:
            return {}, {}, set(), {}

        snapshot_ids = [s.snapshot_id for s in snapshots]
        snap_to_ref: dict[int, int] = {
            persisted_id(s.snapshot_id): s.reference_id for s in snapshots
        }

        rel_rows = session.execute(
            select(Relation, SnapshotRelation.snapshot_id)
            .join(
                SnapshotRelation,
                col(Relation.relation_id) == SnapshotRelation.relation_id,
            )
            .where(col(SnapshotRelation.snapshot_id).in_(snapshot_ids))
        ).all()

        ptr_rows = session.scalars(
            select(SnapshotPointer).where(
                col(SnapshotPointer.snapshot_id).in_(snapshot_ids)
            )
        ).all()

        ptrs_by_snapshot: dict[int, list[SnapshotPointer]] = {}
        for p in ptr_rows:
            ptrs_by_snapshot.setdefault(p.snapshot_id, []).append(p)

        claims_map: dict[
            tuple[str, str, str], dict[int, dict[str, set[tuple[int, int]]]]
        ] = {}
        relation_ids: dict[tuple[str, str, str], int] = {}
        entity_curies: set[str] = set()

        for relation, snap_id in rel_rows:
            key = (relation.subject, relation.predicate, relation.object)
            ref_id = snap_to_ref[snap_id]
            entity_curies.update([relation.subject, relation.object])

            if key not in claims_map:
                claims_map[key] = {}
                relation_ids[key] = relation.relation_id
            if ref_id not in claims_map[key]:
                claims_map[key][ref_id] = {
                    "subject_pointers": set(),
                    "object_pointers": set(),
                }

            for p in ptrs_by_snapshot.get(snap_id, []):
                ptr = (p.offset, p.length)
                if p.entity_id == relation.subject:
                    claims_map[key][ref_id]["subject_pointers"].add(ptr)
                elif p.entity_id == relation.object:
                    claims_map[key][ref_id]["object_pointers"].add(ptr)

        ref_ids = {
            ref_id for evidence in claims_map.values() for ref_id in evidence
        }
        refs: dict[int, Reference] = {}
        if ref_ids:
            for ref in session.scalars(
                select(Reference).where(
                    col(Reference.reference_id).in_(ref_ids)
                )
            ).all():
                refs[persisted_id(ref.reference_id)] = ref

        return claims_map, refs, entity_curies, relation_ids


def get_curation_decisions(
    project_id: int, curator_id: uuid.UUID
) -> dict[int, Verdict]:
    return annodb.get_curation_decisions(project_id, curator_id)


def get_reference_annotation(
    ref_identifier: str, user_id: str, project_id: int
) -> ReferenceAnnotation:
    reference = resolve_reference(ref_identifier, project_id)
    if reference is None:
        raise ValueError(f"Reference {ref_identifier} not found")
    return annodb.get_reference_annotation(
        persisted_id(reference.reference_id), uuid.UUID(user_id), project_id
    )


def _queue_label(authors: str, year: int, title: str) -> str:
    """What the annotation queue shows for a reference.

    The CSE key wherever there is one to build. An article imported as a PDF
    whose DOI resolved to nothing has neither author nor year, and a key of
    "0" names nothing, so its title stands in.
    """
    if authors or year:
        return cse_citation(authors, year)
    return title


def _queue_identifier(
    pubmed_id: int | None, doi: str | None, reference_id: int
) -> str:
    if pubmed_id is not None:
        return str(pubmed_id)
    if doi is not None:
        return doi
    return f"{REFERENCE_KEY_PREFIX}{reference_id}"


def get_project_queue_with_status(
    project_id: int, user_id: uuid.UUID
) -> list[tuple[str, str, bool]]:
    """Return all project references with completion status for the user.

    Returns a list of (identifier, citation, completed) tuples where identifier
    is the pubmed_id string when available, otherwise the doi, otherwise the
    ``ref:``-tagged reference_id, and citation is a CSE-style key (e.g. "Smith
    et al. 2004"), the title of a reference with no author or year to build one
    from, or the identifier itself when it has no title either.
    """
    with Session(annodb.engine) as session:
        completed_ref_ids = set(
            session.scalars(
                select(AnnotationSnapshot.reference_id).where(
                    (AnnotationSnapshot.project_id == project_id)
                    & (AnnotationSnapshot.user_id == user_id)
                )
            ).all()
        )
        # sqlmodel's select() is only overloaded up to four entities; this
        # five-column list needs SQLAlchemy's own, which Session.execute
        # takes just the same.
        rows = session.execute(
            sa_select(
                col(Reference.pubmed_id),
                col(Reference.doi),
                col(Reference.reference_id),
                col(Reference.authors),
                col(Reference.year),
                col(Reference.title),
            )
            .join(
                ProjectReference,
                col(ProjectReference.reference_id) == Reference.reference_id,
            )
            .where(col(ProjectReference.project_id) == project_id)
        ).all()
        queue = []
        for pubmed_id, doi, ref_id, authors, year, title in rows:
            identifier = _queue_identifier(pubmed_id, doi, ref_id)
            queue.append(
                (
                    identifier,
                    _queue_label(authors, year, title) or identifier,
                    ref_id in completed_ref_ids,
                )
            )
        return queue


def get_project_annotation_progress(
    project_id: int,
) -> list[
    tuple[str, int, int | None, str | None, str, list[str], list[str]]
]:
    """Return every project reference with who has completed and who has
    started it.

    Returns (identifier, reference_id, pubmed_id, doi, citation, completed,
    started) tuples, where
    ``completed`` holds the emails of annotators with a completion snapshot
    and ``started`` those with saved work but no snapshot, both sorted.
    """
    with Session(annodb.engine) as session:
        completed: dict[int, set[str]] = {}
        for ref_id, email in session.execute(
            sa_select(col(AnnotationSnapshot.reference_id), col(User.email))
            .join(User, col(User.user_id) == AnnotationSnapshot.user_id)
            .where(col(AnnotationSnapshot.project_id) == project_id)
        ).all():
            completed.setdefault(ref_id, set()).add(email)
        started: dict[int, set[str]] = {}
        for ref_id, email in session.execute(
            sa_select(col(AnnotationState.reference_id), col(User.email))
            .join(User, col(User.user_id) == AnnotationState.user_id)
            .where(col(AnnotationState.project_id) == project_id)
        ).all():
            started.setdefault(ref_id, set()).add(email)
        rows = session.execute(
            sa_select(
                col(Reference.pubmed_id),
                col(Reference.doi),
                col(Reference.reference_id),
                col(Reference.authors),
                col(Reference.year),
                col(Reference.title),
            )
            .join(
                ProjectReference,
                col(ProjectReference.reference_id) == Reference.reference_id,
            )
            .where(col(ProjectReference.project_id) == project_id)
        ).all()
        progress = []
        for pubmed_id, doi, ref_id, authors, year, title in rows:
            identifier = _queue_identifier(pubmed_id, doi, ref_id)
            done = completed.get(ref_id, set())
            progress.append(
                (
                    identifier,
                    ref_id,
                    pubmed_id,
                    doi,
                    _queue_label(authors, year, title) or identifier,
                    sorted(done),
                    sorted(started.get(ref_id, set()) - done),
                )
            )
        return progress


def get_curated_annotation(
    project_id: int, reference_id: int, curator_id: uuid.UUID
) -> tuple[list[Pointer], list[Relation]]:
    result = annodb.get_curated_annotation(project_id, reference_id, curator_id)
    if result is None:
        return [], []
    return result.pointers, result.relations


def get_curated_annotations(
    project_id: int, reference_id: int
) -> list[AnnotatorSnapshot]:
    """Return every curator's curated annotation of a reference."""
    with Session(annodb.engine) as session:
        curator_ids = session.scalars(
            select(CuratedAnnotation.curator_id)
            .where(col(CuratedAnnotation.project_id) == project_id)
            .where(col(CuratedAnnotation.reference_id) == reference_id)
        ).all()
    return [
        curated
        for curator_id in curator_ids
        if (
            curated := annodb.get_curated_annotation(
                project_id, reference_id, curator_id
            )
        )
        is not None
    ]


def get_relation_verdicts(
    project_id: int, relation_ids: list[int]
) -> list[tuple[int, str, Verdict]]:
    """Return (relation_id, curator email, verdict) for every recorded
    verdict on the given relations."""
    with Session(annodb.engine) as session:
        rows = session.execute(
            sa_select(
                col(CurationDecision.relation_id),
                col(User.email),
                col(CurationDecision.verdict),
            )
            .join(User, col(User.user_id) == CurationDecision.curator_id)
            .where(col(CurationDecision.project_id) == project_id)
            .where(col(CurationDecision.relation_id).in_(relation_ids))
        ).all()
    return [(rel_id, email, verdict) for rel_id, email, verdict in rows]


def list_pdf_jobs_for_project(
    project_id: int,
) -> list[tuple[PdfIngestJob, str | None]]:
    return annodb.list_pdf_jobs_for_project(project_id)


def pdf_job_project_ids(pdf_sha256: str) -> list[int]:
    return annodb.pdf_job_project_ids(pdf_sha256)
