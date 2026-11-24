import asyncio
import contextlib
import hashlib
import json
import os
import pathlib
import re
import secrets
import shutil
import string
import tempfile
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated, Literal, Protocol, runtime_checkable

from apiadapters.ncbi import NCBIAdapter
from d3textdb import DuplicateCurieError, OntologyInUseError
from d3textdb.owl import (
    MAX_PEEK_BYTES,
    OntologyStreamParser,
    peek_ontology_metadata,
)
from d3textdb.schema import (
    AnnotatorSnapshot,
    BodyFormat,
    EntityAnnotation,
    Ontology,
    PdfIngestStatus,
    Pointer,
    Reference,
    ReferenceAnnotation,
    Relation,
    User,
    Verdict,
)
from fastapi import (
    Depends,
    FastAPI,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from starlette.datastructures import Headers
from starlette.datastructures import UploadFile as StreamedUpload
from starlette.staticfiles import NotModifiedResponse
from starlette.types import ASGIApp, Receive, Scope, Send
from xkcdpass import xkcd_password as xp
from xmlparser import (
    XMLSyntaxError,
    transform_article,
)

from ahbackend import users
from ahbackend.config import PDF_ASSET_DIR, PDF_STAGING_DIR
from ahbackend.db import UserAuth
from ahbackend.db.operations import (
    add_project_member,
    add_reference_to_project,
    archive_project,
    assign_ontology_to_project,
    backfill_entity_project,
    confirm_entity,
    create_project,
    create_user,
    delete_entity,
    delete_ontology,
    delete_user,
    disable_user,
    enqueue_pdf_job,
    load_entities_bulk,
    load_properties_bulk,
    load_triples_bulk,
    mark_annotation_complete,
    mark_annotation_incomplete,
    rebuild_fts,
    remove_all_project_roles,
    remove_ontology_from_project,
    remove_project_member,
    remove_reference_from_project,
    requeue_pdf_job,
    save_curated_annotation,
    set_curation_decision,
    set_project_curators_annotate,
    set_user_last_project,
    set_user_permissions,
    store_ontology_metadata,
    store_proposed_entity,
    store_proposed_property,
    store_reference,
    update_entity_curie,
    upsert_annotation,
)
from ahbackend.db.queries import (
    get_annotator_snapshots,
    get_curated_annotation,
    get_curated_annotations,
    get_curation_claims,
    get_curation_decisions,
    get_curation_queue,
    get_entities_by_curies,
    get_entity_project_id,
    get_entity_types,
    get_ontology_entities,
    get_ontology_properties_by_id,
    get_ontology_triples,
    get_project,
    get_project_annotation_progress,
    get_project_members,
    get_project_ontologies,
    get_project_properties,
    get_project_queue_with_status,
    get_project_reference_ids,
    get_reference_annotation,
    get_reference_by_doi,
    get_reference_by_id,
    get_reference_by_pubmed_id,
    get_relation_verdicts,
    get_user,
    get_user_auth,
    get_user_last_project,
    get_user_project_roles,
    list_ontologies,
    list_pdf_jobs_for_project,
    list_project_references,
    list_projects,
    list_proposed_entities,
    list_proposed_properties,
    list_user_projects,
    list_users,
    pdf_job_project_ids,
    resolve_reference,
    resolve_stored_reference,
    search_entities,
    search_users,
    user_has_references,
)
from ahbackend.fetch import fetch_reference_from_ncbi
from ahbackend.utils import persisted_id


@runtime_checkable
class _NamedRoute(Protocol):
    """What ``generate_unique_id_function`` is actually handed.

    FastAPI documents the parameter as ``APIRoute`` but passes a private
    wrapper around one, and beartype checks the annotation at run time — so
    match on the single attribute this needs rather than the concrete class.
    """

    name: str


def _operation_id(route: _NamedRoute) -> str:
    """Use the endpoint's own name as the OpenAPI operationId.

    Client generators derive function names from operationId; FastAPI's default
    appends the path and method ("fetch_annotation_reference__get"), which makes
    every generated call site unreadable. Endpoint names are unique across the
    app, so the bare name is enough to disambiguate.
    """
    return route.name


app = FastAPI(generate_unique_id_function=_operation_id)

# slowapi rate limiting: the limiter lives in the users module (it decorates
# /token and /change-password); the app just needs the instance on its state
# and the 429 handler registered.
app.state.limiter = users.limiter


def _rate_limit_handler(request: Request, exc: Exception) -> Response:
    # Starlette types every handler as taking a bare Exception; slowapi's
    # takes the concrete one, so the narrowing happens here.
    if not isinstance(exc, RateLimitExceeded):
        raise exc
    return _rate_limit_exceeded_handler(request, exc)


app.add_exception_handler(RateLimitExceeded, _rate_limit_handler)


@app.exception_handler(DuplicateCurieError)
def _duplicate_curie_handler(
    request: Request, exc: DuplicateCurieError
) -> JSONResponse:
    """Map the domain-level duplicate-CURIE error to a 409 for every route
    that renames a CURIE, so callers don't each repeat the translation."""
    return JSONResponse(status_code=409, content={"detail": str(exc)})


VALID_ROLES: frozenset[str] = frozenset({"manager", "annotator", "curator"})
EXCLUSIVE_ROLES: frozenset[str] = frozenset({"annotator", "curator"})

_TRIPLE_CHUNK = 500

# Shared pagination bounds for every list endpoint. `le` caps the page size so a
# single request can't materialize an entire table; `ge=1` blocks SQLite's
# `LIMIT -1` (== unbounded) footgun that a negative `limit` would otherwise hit.
MAX_PAGE_SIZE = 200
LimitParam = Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)]
OffsetParam = Annotated[int, Query(ge=0)]


def _sse(event: str, data: object) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def reference_body_xml(ref: Reference) -> str:
    """Wrap a body fragment with the minimal article envelope needed by
    the XSL."""
    pmc_tag = (
        f'<article-id pub-id-type="pmcid">PMC{ref.pmc_id}</article-id>'
        if ref.pmc_id
        else ""
    )
    return (
        f"<article><front><article-meta>{pmc_tag}</article-meta></front>"
        f"{ref.body or ''}</article>"
    )


BODY_UNAVAILABLE = "The stored text of this article could not be displayed."


def render_reference_body(ref: Reference) -> str | None:
    """Render a reference body as the HTML every view displays, or ``None``
    when the reference has no body.

    :raises HTTPException: 422, when a JATS body will not parse. Falling back
        to an empty body hands the annotator a blank article and no hint that
        anything went wrong.
    """
    if not ref.body:
        return None
    if ref.body_format is BodyFormat.html:
        return ref.body
    try:
        return transform_article(reference_body_xml(ref))
    except XMLSyntaxError as e:
        raise HTTPException(
            status_code=422,
            detail=(
                f"The body of reference {ref.reference_id} is not "
                "well-formed XML and could not be rendered."
            ),
        ) from e


def render_reference_abstract(ref: Reference) -> str | None:
    """Render a reference abstract as the HTML every view displays, or
    ``None`` when the reference has no abstract.

    ``body_format`` records the markup of the whole reference, abstract
    included: an HTML one is display-ready, and running it through the JATS
    XSL returns something unusable without raising, so the annotator would be
    handed mangled text with nothing to show anything went wrong.
    """
    if not ref.abstract:
        return None
    if ref.body_format is BodyFormat.html:
        return ref.abstract
    try:
        return transform_article(ref.abstract)
    except XMLSyntaxError:
        return ref.abstract


def render_reference_body_or_reason(
    ref: Reference,
) -> tuple[str | None, str | None]:
    """Render a body as :func:`render_reference_body` does, but report a
    failure instead of raising it.

    :return: ``(html, None)``, or ``(None, reason)`` when the body will not
        render.

    For the views that fan out over a whole project, where aborting costs the
    curator every *other* reference too. Deliberately catches anything the
    transform can raise: one unrenderable body is worth one missing snippet,
    never the page.
    """
    try:
        return render_reference_body(ref), None
    except Exception:
        return None, BODY_UNAVAILABLE


# Only the PDF batch endpoint. A full match, not a search: a sub-resource
# added under this path later, or a mount prefix in front of it, must not
# inherit a cap written for the batch upload.
_PDF_UPLOAD_PATH = re.compile(r"/projects/\d+/pdfs")


class DeclaredBodyLimit:
    """Refuse an over-cap PDF batch before its body is read.

    FastAPI resolves a ``list[UploadFile]`` parameter by calling
    ``request.form()`` before it solves the route's dependencies and before it
    calls the handler, so every part is parsed — and rolled out of memory onto
    the temp filesystem past 1 MiB — before anything a route can express runs.
    A layer in front of routing is the only place early enough to stop that
    write.

    Only the declared length, which is the client's word: a request that
    understates it, or a chunked one that declares none, still reaches the
    parser. This raises the floor; :func:`_stage_pdf`, which measures the bytes
    as it writes them, remains the ceiling.

    The ontology import endpoint is deliberately left uncapped: it promises to
    take NCBITaxon at 1.5 GB+, already spools in bounded chunks through a
    streaming parser, and a number invented here would be a product limit
    nobody has asked for.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        if scope["type"] == "http" and _PDF_UPLOAD_PATH.fullmatch(
            scope["path"]
        ):
            declared = Headers(scope=scope).get("content-length")
            # The cap is read at call time so that it keeps one home below.
            if (
                declared is not None
                and declared.isdigit()
                and int(declared) > MAX_PDF_BATCH_BYTES
            ):
                response = JSONResponse(
                    status_code=413,
                    content={"detail": _batch_too_large_reason()},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


app.add_middleware(DeclaredBodyLimit)

origins = ["http://localhost:5173"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=True,
)
app.include_router(users.router, generate_unique_id_function=_operation_id)


class ReferenceOut(BaseModel):
    """A stored reference. Unlike the table model, the key is assigned."""

    model_config = ConfigDict(from_attributes=True)

    reference_id: int
    pubmed_id: int | None
    pmc_id: int | None
    pmc_open: bool | None
    doi: str | None
    authors: str
    title: str
    journal: str
    volume: str
    number: str | None
    pages: str
    year: int
    abstract: str | None
    body: str | None


class EntityAnnotationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    entity_id: str
    preferred_name: str
    uri: str | None
    kind: str
    synonyms: list[str]
    confirmed: bool
    is_class: bool


class PointerOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    reference_id: int
    entity_id: str
    offset: int
    length: int
    field: Literal["abstract", "body"]
    exact_text: str
    prefix_text: str
    suffix_text: str


class RelationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    # Null only for a relation the client has coined but not yet saved.
    relation_id: int | None
    predicate: str
    subject: str
    object: str


class ReferenceAnnotationOut(BaseModel):
    """An annotation as read back from the database.

    The request model (``ReferenceAnnotationIn``) leaves anything with a
    default optional, which is right for a client that omits it but wrong for
    a response, where every field has been filled in. Declaring the read shape
    separately is what lets the generated frontend types be exact.
    """

    model_config = ConfigDict(from_attributes=True)

    user: User
    reference: ReferenceOut
    entities: list[EntityAnnotationOut]
    pointers: list[PointerOut]
    relations: list[RelationOut]
    completed: bool
    last_updated: datetime | None
    project_id: int


class UserIn(BaseModel):
    """The annotator a client names on a write.

    The handler always overwrites it with the authenticated user; it is
    declared so the identity a client does send has to be well formed.
    """

    user_id: uuid.UUID
    email: EmailStr


class ReferenceIn(BaseModel):
    """A reference as submitted with an annotation.

    ``reference_id`` is accepted because a client posts back what
    ``/reference/`` handed it, but the store matches on the natural
    identifier and assigns the key itself.
    """

    reference_id: int | None = None
    pubmed_id: int | None = None
    pmc_id: int | None = None
    pmc_open: bool | None = None
    doi: str | None = None
    authors: str
    title: str
    journal: str
    volume: str
    number: str | None = None
    pages: str
    year: int
    abstract: str | None = None
    body: str | None = None


class PointerIn(BaseModel):
    """A pointer as submitted by a client.

    The response models are strict because a stored pointer has every field;
    a client may leave the defaulted ones out.
    """

    reference_id: int
    entity_id: str
    offset: int
    length: int
    field: Literal["abstract", "body"] = "body"
    exact_text: str = ""
    prefix_text: str = ""
    suffix_text: str = ""


class RelationIn(BaseModel):
    relation_id: int | None = None
    predicate: str
    subject: str
    object: str


class ReferenceAnnotationIn(BaseModel):
    """An annotation as submitted on ``POST /save/``.

    SQLModel turns Pydantic validation off on ``table=True`` models, so a body
    typed with the storage model (``ReferenceAnnotation``, which embeds
    ``Reference``, ``Pointer`` and ``Relation``) reached the database with its
    nested objects unchecked. Restating the write shape in plain Pydantic is
    what puts them back under validation.
    """

    user: UserIn
    reference: ReferenceIn
    entities: list[EntityAnnotation] = []
    pointers: list[PointerIn] = []
    relations: list[RelationIn] = []
    completed: bool = False
    last_updated: datetime | None = None
    project_id: int

    def to_annotation(self, user: User) -> ReferenceAnnotation:
        """Build the storage model, attributed to ``user``."""
        return ReferenceAnnotation(
            user=user,
            reference=Reference(**self.reference.model_dump()),
            entities=self.entities,
            pointers=[Pointer(**p.model_dump()) for p in self.pointers],
            relations=[Relation(**r.model_dump()) for r in self.relations],
            completed=self.completed,
            last_updated=self.last_updated,
            project_id=self.project_id,
        )


@app.get("/reference/")
def fetch_annotation(
    ref_identifier: str,
    project_id: int,
    current_user: Annotated[User, Depends(users.get_current_active_user)],
    user_auth: Annotated[UserAuth | None, Depends(users.get_current_user_auth)],
) -> ReferenceAnnotationOut:
    _require_project_member(project_id, current_user, user_auth)
    try:
        reference_annotation = get_reference_annotation(
            ref_identifier, str(current_user.user_id), project_id
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e

    ref = reference_annotation.reference

    abstract = render_reference_abstract(ref)
    body = render_reference_body(ref)

    return ReferenceAnnotationOut.model_validate(
        reference_annotation.model_copy(
            update={
                "reference": ref.model_copy(
                    update={"abstract": abstract, "body": body}
                )
            }
        )
    )


class UserInfo(BaseModel):
    user_id: str
    email: str
    is_super_user: bool
    can_manage: bool
    disabled: bool = False


@app.get("/me")
def get_me(
    current_user: Annotated[User, Depends(users.get_current_active_user)],
    user_auth: Annotated[UserAuth | None, Depends(users.get_current_user_auth)],
) -> UserInfo:
    """Return the authenticated user's profile and role."""
    return UserInfo(
        user_id=str(current_user.user_id),
        email=str(current_user.email),
        is_super_user=user_auth.is_super_user if user_auth else False,
        can_manage=user_auth.can_manage if user_auth else False,
    )


class LastProjectResponse(BaseModel):
    project_id: int | None


@app.get("/me/last-project")
def get_last_project(
    current_user: Annotated[User, Depends(users.get_current_active_user)],
) -> LastProjectResponse:
    """Return the user's last active project id, or null if none."""
    return LastProjectResponse(
        project_id=get_user_last_project(current_user.user_id)
    )


@app.put("/me/last-project", status_code=204)
def set_last_project(
    project_id: int,
    current_user: Annotated[User, Depends(users.get_current_active_user)],
) -> None:
    """Record the user's last active project."""
    if get_project(project_id) is None:
        raise HTTPException(status_code=404, detail="Project not found")
    set_user_last_project(current_user.user_id, project_id)


class ProjectRolesResponse(BaseModel):
    roles: list[str]
    #: What the roles let the user do here, which depends on the project's
    #: workflow: clients gate on these, never on role names.
    can_annotate: bool
    can_curate: bool


@app.get("/me/project-roles")
def get_project_roles(
    project_id: int,
    current_user: Annotated[User, Depends(users.get_current_active_user)],
) -> ProjectRolesResponse:
    """Return the current user's roles in a specific project."""
    roles = get_user_project_roles(current_user.user_id, project_id)
    return ProjectRolesResponse(
        roles=roles,
        can_annotate=can_annotate_project(project_id, roles),
        can_curate=can_curate_project(project_id, roles),
    )


@app.get("/admin/ontologies")
def get_ontologies(
    current_user: Annotated[User, Depends(users.get_current_admin)],
) -> list[Ontology]:
    """List all ontologies loaded into the database."""
    return list_ontologies()


class OntologyPeek(BaseModel):
    name: str | None = None
    prefix: str | None = None
    base_iri: str | None = None
    version: str | None = None


@app.post("/admin/ontology/peek")
async def peek_ontology(
    current_user: Annotated[User, Depends(users.get_current_admin)],
    file: UploadFile,
) -> OntologyPeek:
    """Extract ontology metadata from an uploaded OWL file without
    importing it."""
    # Non-XML serializations (Turtle, RDF/XML, JSON-LD) require a complete
    # document to parse, so read the whole file up to the cap. Reading one extra
    # byte lets us detect files that exceed it and skip the (potentially slow)
    # parse rather than truncating and failing.
    content = await file.read(MAX_PEEK_BYTES + 1)
    if len(content) > MAX_PEEK_BYTES:
        return OntologyPeek()
    meta = await run_in_threadpool(peek_ontology_metadata, content)
    return OntologyPeek(
        name=meta.name,
        prefix=meta.prefix,
        base_iri=meta.base_iri,
        version=meta.version,
    )


@app.post("/admin/ontology/import")
async def import_ontology(  # noqa: C901
    current_user: Annotated[User, Depends(users.get_current_admin)],
    file: UploadFile,
    name: str = Form(...),
    prefix: str = Form(...),
    base_iri: str = Form(default=""),
    version: str | None = Form(default=None),
) -> StreamingResponse:
    """Upload an OWL file and stream import progress as SSE events.

    The upload is spooled to a temp file and parsed with a streaming parser
    (``OntologyStreamParser``), so peak memory stays bounded even for very
    large ontologies (e.g. NCBITaxon at 1.5 GB+) instead of materializing the
    whole graph. Entity/triple counts are therefore not known up front, so
    ``total`` is reported as 0 (the client shows a running count).
    """
    # Spool the upload to disk in bounded-size chunks rather than reading the
    # whole (potentially multi-GB) file into memory.
    tmp = tempfile.NamedTemporaryFile(  # noqa: SIM115
        suffix=".owl", delete=False
    )
    try:
        while chunk := await file.read(1024 * 1024):
            tmp.write(chunk)
    finally:
        tmp.close()
    tmp_path = tmp.name

    async def _stream():  # noqa: C901
        loop = asyncio.get_running_loop()

        async def _load_phase(
            step: str, worker, out: list[int]
        ) -> AsyncIterator[str]:
            """Run ``worker(report)`` in a thread, streaming SSE progress.

            ``worker`` reports running counts via its ``report`` callback and
            returns the final total, which is appended to ``out``. Progress
            uses ``total: 0`` because the stream size is unknown until the
            parse completes.
            """
            queue: asyncio.Queue[int] = asyncio.Queue()

            def report(count: int) -> None:
                loop.call_soon_threadsafe(queue.put_nowait, count)

            task = asyncio.create_task(asyncio.to_thread(worker, report))
            while not task.done():
                try:
                    loaded = await asyncio.wait_for(queue.get(), timeout=0.5)
                    yield _sse(
                        "progress",
                        {"step": step, "loaded": loaded, "total": 0},
                    )
                except TimeoutError:
                    pass
            await asyncio.sleep(0)  # flush call_soon_threadsafe callbacks
            while not queue.empty():
                yield _sse(
                    "progress",
                    {"step": step, "loaded": queue.get_nowait(), "total": 0},
                )
            total = await task
            out.append(total)
            yield _sse("progress", {"step": step, "loaded": total, "total": 0})

        try:
            # 1. Build the streaming parser (cheap: reads only the header).
            yield _sse("progress", {"step": "parse", "loaded": 0, "total": 1})
            try:
                parser = OntologyStreamParser(
                    path=tmp_path, prefix=prefix, base_iri=base_iri
                )
            except Exception as exc:
                yield _sse("error", {"detail": f"OWL parse error: {exc}"})
                return
            yield _sse("progress", {"step": "parse", "loaded": 1, "total": 1})

            # 2. Store ontology metadata
            yield _sse(
                "progress", {"step": "store_ontology", "loaded": 0, "total": 1}
            )
            try:
                ontology_id = store_ontology_metadata(
                    name, prefix, base_iri, version
                )
            except Exception as exc:
                yield _sse("error", {"detail": str(exc)})
                return
            yield _sse(
                "progress", {"step": "store_ontology", "loaded": 1, "total": 1}
            )

            # 3. Load entities — streamed and batched in a worker thread.
            def _entities_worker(report) -> int:
                def tracked():
                    for count, entity in enumerate(parser.iter_entities(), 1):
                        if count % 500 == 0:
                            report(count)
                        yield entity

                return load_entities_bulk(ontology_id, tracked())

            entity_out: list[int] = []
            try:
                async for event in _load_phase(
                    "load_entities", _entities_worker, entity_out
                ):
                    yield event
            except Exception as exc:
                yield _sse("error", {"detail": f"Entity loading error: {exc}"})
                delete_ontology(ontology_id)
                return
            entity_count = entity_out[0]

            # 4. Load triples — streamed and batched in a worker thread.
            def _triples_worker(report) -> int:
                total = 0
                batch: list = []
                for triple in parser.iter_triples():
                    batch.append(triple)
                    if len(batch) >= _TRIPLE_CHUNK:
                        total += load_triples_bulk(batch)
                        report(total)
                        batch = []
                if batch:
                    total += load_triples_bulk(batch)
                return total

            triple_out: list[int] = []
            try:
                async for event in _load_phase(
                    "load_triples", _triples_worker, triple_out
                ):
                    yield event
            except Exception as exc:
                yield _sse("error", {"detail": f"Triple loading error: {exc}"})
                delete_ontology(ontology_id)
                return
            triple_count = triple_out[0]

            # 5. Load properties — single shot (small; collected during pass 3).
            yield _sse(
                "progress",
                {"step": "load_properties", "loaded": 0, "total": 0},
            )
            try:
                property_count = await asyncio.to_thread(
                    load_properties_bulk, ontology_id, parser.properties
                )
            except Exception as exc:
                yield _sse("error", {"detail": str(exc)})
                delete_ontology(ontology_id)
                return

            yield _sse(
                "progress",
                {
                    "step": "load_properties",
                    "loaded": property_count,
                    "total": 0,
                },
            )
            yield _sse(
                "complete",
                {
                    "ontology_id": ontology_id,
                    "entities": entity_count,
                    "triples": triple_count,
                    "properties": property_count,
                },
            )
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class OntologyEntityPage(BaseModel):
    entities: list[EntityAnnotationOut]
    total: int


@app.get("/admin/ontologies/{ontology_id}/entities")
def list_ontology_entities(
    ontology_id: int,
    current_user: Annotated[User, Depends(users.get_current_admin)],
    limit: LimitParam = 50,
    offset: OffsetParam = 0,
    curie_filter: str = "",
    name_filter: str = "",
    type_filter: str = "",
) -> OntologyEntityPage:
    """Return a page of entities for an ontology plus the total count."""
    entities, total = get_ontology_entities(
        ontology_id, limit, offset, curie_filter, name_filter, type_filter
    )
    return OntologyEntityPage(
        entities=[EntityAnnotationOut.model_validate(e) for e in entities],
        total=total,
    )


class OntologyTripleOut(BaseModel):
    subject_curie: str
    subject_name: str
    predicate: str
    object_curie: str | None
    object_name: str | None
    object_literal: str | None


class OntologyTriplePage(BaseModel):
    triples: list[OntologyTripleOut]
    total: int


@app.get("/admin/ontologies/{ontology_id}/triples")
def list_ontology_triples(
    ontology_id: int,
    current_user: Annotated[User, Depends(users.get_current_admin)],
    limit: LimitParam = 50,
    offset: OffsetParam = 0,
    subject_filter: str = "",
    predicate_filter: str = "",
    object_filter: str = "",
) -> OntologyTriplePage:
    """Return a page of triples for an ontology plus the total count."""
    rows, total = get_ontology_triples(
        ontology_id,
        limit,
        offset,
        subject_filter,
        predicate_filter,
        object_filter,
    )
    return OntologyTriplePage(
        triples=[OntologyTripleOut(**r) for r in rows], total=total
    )


class StatusResponse(BaseModel):
    status: str


@app.post("/admin/fts/rebuild")
def rebuild_fts_index(
    current_user: Annotated[User, Depends(users.get_current_admin)],
) -> StatusResponse:
    """Rebuild the FTS5 name search index from the current Name table
    contents."""
    rebuild_fts()
    return StatusResponse(status="ok")


class PropertyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    curie: str
    label: str
    domain_curie: str | None
    range_curie: str | None


@app.get("/admin/ontologies/{ontology_id}/properties")
def list_ontology_properties(
    ontology_id: int,
    current_user: Annotated[User, Depends(users.get_current_admin)],
) -> list[PropertyResponse]:
    """Return all object properties defined in a specific ontology."""
    return [
        PropertyResponse.model_validate(p)
        for p in get_ontology_properties_by_id(ontology_id)
    ]


class ProposedEntityOut(BaseModel):
    proposal_id: int
    curie: str | None
    label: str | None
    kind: str
    proposed_by: str | None
    status: str | None
    created_at: str | None


class ProposedEntityPage(BaseModel):
    entities: list[ProposedEntityOut]
    total: int


@app.get("/admin/entities/proposed")
def get_proposed_entities_admin(
    project_id: int,
    current_user: Annotated[User, Depends(users.get_current_admin)],
    limit: LimitParam = 50,
    offset: OffsetParam = 0,
) -> ProposedEntityPage:
    """Return proposed entities for a project (admin/curator view)."""
    entities, total = list_proposed_entities(project_id, limit, offset)
    return ProposedEntityPage.model_validate(
        {"entities": entities, "total": total}
    )


class UpdateCurieRequest(BaseModel):
    new_curie: str

    @field_validator("new_curie")
    @classmethod
    def _non_empty(cls, v: str) -> str:
        # An empty CURIE would rename the entity and all its pointers/relations
        # to "", corrupting the annotations. Reject it at the boundary.
        stripped = v.strip()
        if not stripped:
            raise ValueError("new_curie must be a non-empty CURIE")
        return stripped


class OkResponse(BaseModel):
    ok: bool = True


@app.post("/admin/entities/{curie:path}/confirm")
def confirm_proposed_entity(
    curie: str,
    current_user: Annotated[User, Depends(users.get_current_admin)],
) -> OkResponse:
    """Confirm (accept) a proposed entity."""
    confirm_entity(curie)
    return OkResponse()


@app.delete("/admin/entities/{curie:path}")
def remove_proposed_entity(
    curie: str,
    current_user: Annotated[User, Depends(users.get_current_admin)],
) -> OkResponse:
    """Delete a proposed entity and all its annotations."""
    delete_entity(curie)
    return OkResponse()


@app.patch("/admin/entities/{curie:path}/curie")
def rename_entity_curie(
    curie: str,
    body: UpdateCurieRequest,
    current_user: Annotated[User, Depends(users.get_current_admin)],
) -> OkResponse:
    """Rename an entity's CURIE across all tables."""
    update_entity_curie(curie, body.new_curie)
    return OkResponse()


@app.delete("/admin/ontologies/{ontology_id}")
def remove_ontology(
    ontology_id: int,
    current_user: Annotated[User, Depends(users.get_current_admin)],
) -> OkResponse:
    """Delete an ontology and all its entities, names, and triples."""
    try:
        delete_ontology(ontology_id)
    except OntologyInUseError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return OkResponse()


class SetPermissionsRequest(BaseModel):
    is_super_user: bool
    can_manage: bool


@app.put("/admin/users/{username}/permissions", status_code=204)
def update_user_permissions(
    username: str,
    body: SetPermissionsRequest,
    _: Annotated[User, Depends(users.get_current_superuser)],
) -> None:
    """Set system-level permission flags for a user (superuser only)."""
    user = get_user(username)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    set_user_permissions(user.user_id, body.is_super_user, body.can_manage)


class RemoveUserResponse(BaseModel):
    action: Literal["disabled", "deleted"]


@app.delete("/admin/users/{username}")
def remove_user_account(
    username: str,
    current_user: Annotated[User, Depends(users.get_current_superuser)],
) -> RemoveUserResponse:
    """Disable or delete a user account (superuser only).

    If the user has any associated data (annotations, memberships, etc.) they
    are disabled rather than deleted, preserving referential integrity. If no
    references exist the account is hard-deleted.
    """
    if str(current_user.email) == username:
        raise HTTPException(
            status_code=400, detail="Cannot remove your own account"
        )
    user = get_user(username)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    if user_has_references(user.user_id):
        disable_user(user.user_id)
        return RemoveUserResponse(action="disabled")
    delete_user(user.user_id)
    return RemoveUserResponse(action="deleted")


@app.get("/admin/users")
def get_all_users(
    _: Annotated[User, Depends(users.get_current_superuser)],
) -> list[UserInfo]:
    """List all users with their system roles."""
    return [
        UserInfo(
            user_id=str(u.user_id),
            email=str(u.email),
            is_super_user=a.is_super_user,
            can_manage=a.can_manage,
            disabled=a.disabled,
        )
        for u, a in list_users()
    ]


class CreateUserRequest(BaseModel):
    email: EmailStr
    password: str | None = None


class CreateUserResponse(UserInfo):
    generated_password: str | None = None


@app.post("/admin/users", status_code=201)
def create_new_user(
    body: CreateUserRequest,
    _: Annotated[User, Depends(users.get_current_superuser)],
) -> CreateUserResponse:
    """Create a new user account (superuser only)."""
    if get_user(body.email) is not None:
        raise HTTPException(
            status_code=409, detail="A user with this email already exists"
        )

    generated_password = None
    password = body.password if body.password else _generate_passphrase()
    if not body.password:
        generated_password = password

    from d3textdb.schema import User as DbUser

    create_user(DbUser(email=body.email), password)
    user = get_user(body.email)
    if user is None:
        raise HTTPException(status_code=500, detail="Failed to create user")

    user_auth = get_user_auth(user.user_id)
    return CreateUserResponse(
        user_id=str(user.user_id),
        email=str(user.email),
        is_super_user=user_auth.is_super_user if user_auth else False,
        can_manage=user_auth.can_manage if user_auth else False,
        generated_password=generated_password,
    )


@app.get("/admin/passphrase-suggestion")
def passphrase_suggestion(
    _: Annotated[User, Depends(users.get_current_active_user)],
) -> str:
    """Return a suggested passphrase for use as an initial password."""
    return _generate_passphrase()


@app.get("/entity/types")
def list_entity_types(
    current_user: Annotated[User, Depends(users.get_current_active_user)],
    q: str = "",
) -> list[EntityAnnotationOut]:
    """Return entity classes available as annotation types."""
    return [EntityAnnotationOut.model_validate(e) for e in get_entity_types(q)]


@app.get("/entity/search")
def entity_search(
    q: str,
    current_user: Annotated[User, Depends(users.get_current_active_user)],
    user_auth: Annotated[UserAuth | None, Depends(users.get_current_user_auth)],
    limit: LimitParam = 20,
    project_id: int | None = None,
    is_class: bool = False,
) -> list[EntityAnnotationOut]:
    """Search entities by name or synonym prefix."""
    # A project scope surfaces that project's unconfirmed (proposed) entities,
    # so it may only be used by a member; the unscoped search stays open.
    if project_id is not None:
        _require_project_member(project_id, current_user, user_auth)
    return [
        EntityAnnotationOut.model_validate(e)
        for e in search_entities(q, limit, project_id, is_class)
    ]


@app.post("/save/")
def store_annotation(
    annotation: ReferenceAnnotationIn,
    current_user: Annotated[User, Depends(users.get_current_active_user)],
    user_auth: Annotated[UserAuth | None, Depends(users.get_current_user_auth)],
) -> None:
    """Update annotation in the database"""
    roles = get_user_project_roles(current_user.user_id, annotation.project_id)
    if not can_access_project(user_auth, roles):
        raise HTTPException(status_code=403, detail="Access denied")
    # Persist under the authenticated identity; a client-supplied user/project
    # must never let the caller impersonate another annotator or write into a
    # project they don't belong to.
    to_store = annotation.to_annotation(current_user)
    # Membership is only half the check: the reference is named by the client
    # too, and the store upserts on whichever identifier it carries, so a
    # member could otherwise write state against any row in the table.
    if (
        resolve_stored_reference(to_store.reference, annotation.project_id)
        is None
    ):
        raise HTTPException(status_code=404, detail="Reference not found")
    upsert_annotation(to_store)


def _generate_password(length: int = 16) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


_passphrase_wordlist = xp.generate_wordlist(
    wordfile=xp.locate_wordfile(), min_length=4, max_length=8
)


def _generate_passphrase(numwords: int = 4) -> str:
    return xp.generate_xkcdpassword(
        _passphrase_wordlist, numwords=numwords, delimiter="-"
    )


class CreateProjectRequest(BaseModel):
    name: str
    description: str | None = None
    required_annotators: int = 2


class ProjectResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    project_id: int
    name: str
    description: str | None
    required_annotators: int
    curators_annotate: bool


@app.post("/projects", status_code=201)
def create_new_project(
    body: CreateProjectRequest,
    current_user: Annotated[User, Depends(users.get_current_admin)],
) -> ProjectResponse:
    """Create a new annotation project (admin only)."""
    project_id = create_project(
        body.name, body.description, body.required_annotators
    )
    add_project_member(project_id, current_user.user_id, "manager")
    project = get_project(project_id)
    return ProjectResponse.model_validate(project)


@app.delete("/projects/{project_id}", status_code=204)
def archive_one_project(
    project_id: int,
    current_user: Annotated[User, Depends(users.get_current_admin)],
) -> None:
    """Soft-delete (archive) a project. Requires the can_manage permission.

    Also drops the staged PDF and figure crops of any imported article this
    was the last project holding — the same cleanup a manual reference
    removal already does for one reference at a time.
    """
    project = get_project(project_id)
    if project is None or project.archived_at is not None:
        raise HTTPException(status_code=404, detail="Project not found")
    for pdf_sha256 in archive_project(project_id):
        _delete_pdf_files(pdf_sha256)


@app.get("/projects")
def list_all_projects(
    current_user: Annotated[User, Depends(users.get_current_active_user)],
    user_auth: Annotated[UserAuth | None, Depends(users.get_current_user_auth)],
) -> list[ProjectResponse]:
    """List projects. Superusers see all; other users see only their own."""
    if user_auth and (user_auth.can_manage or user_auth.is_super_user):
        projects = list_projects()
    else:
        projects = list_user_projects(current_user.user_id)
    return [ProjectResponse.model_validate(p) for p in projects]


@app.get("/projects/{project_id}")
def get_one_project(
    project_id: int,
    current_user: Annotated[User, Depends(users.get_current_active_user)],
    user_auth: Annotated[UserAuth | None, Depends(users.get_current_user_auth)],
) -> ProjectResponse:
    """Return a single project. Accessible to any member or superuser."""
    project = get_project(project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    if not (user_auth and (user_auth.can_manage or user_auth.is_super_user)):
        roles = get_user_project_roles(current_user.user_id, project_id)
        if not roles:
            raise HTTPException(status_code=403, detail="Access denied")
    return ProjectResponse.model_validate(project)


@app.delete("/projects/{project_id}/roles/annotator", status_code=204)
def delete_annotator_role(
    project_id: int,
    _: Annotated[User, Depends(users.require_manager)],
) -> None:
    """Drop the annotator role: curators annotate and managers curate."""
    if get_project(project_id) is None:
        raise HTTPException(status_code=404, detail="Project not found")
    # Annotators would keep a role that no longer lets them annotate.
    annotators = [
        u.email
        for u, roles in get_project_members(project_id)
        if "annotator" in roles
    ]
    if annotators:
        raise HTTPException(
            status_code=409,
            detail="Remove the annotator role from "
            f"{', '.join(sorted(annotators))} first.",
        )
    set_project_curators_annotate(project_id, True)


@app.post("/projects/{project_id}/roles/annotator", status_code=204)
def restore_annotator_role(
    project_id: int,
    _: Annotated[User, Depends(users.require_manager)],
) -> None:
    """Restore the annotator role: annotators annotate, curators curate."""
    if get_project(project_id) is None:
        raise HTTPException(status_code=404, detail="Project not found")
    set_project_curators_annotate(project_id, False)


class AddMemberRequest(BaseModel):
    email: EmailStr
    role: str  # "manager" | "annotator" | "curator"
    password: str | None = None  # if set, used when creating a new user


class UserLookupResponse(BaseModel):
    exists: bool
    user_id: str | None = None
    email: str | None = None


class UserSearchResult(BaseModel):
    user_id: str
    email: str


class MemberInfo(BaseModel):
    user_id: str
    email: str
    roles: list[str]
    generated_password: str | None = None


@app.get("/projects/{project_id}/members")
def list_project_members(
    project_id: int,
    _: Annotated[User, Depends(users.require_manager)],
) -> list[MemberInfo]:
    """Return all members of a project with their roles."""
    members = get_project_members(project_id)
    return [
        MemberInfo(user_id=str(u.user_id), email=str(u.email), roles=roles)
        for u, roles in members
    ]


@app.get("/projects/{project_id}/members/lookup")
def lookup_user_for_project(
    project_id: int,
    email: str,
    _: Annotated[User, Depends(users.require_manager)],
) -> UserLookupResponse:
    """Check whether a user with the given email exists in the database."""
    user = get_user(email)
    if user is None:
        return UserLookupResponse(exists=False)
    return UserLookupResponse(
        exists=True,
        user_id=str(user.user_id),
        email=str(user.email),
    )


@app.get("/projects/{project_id}/users/search")
def search_project_users(
    project_id: int,
    q: str,
    _: Annotated[User, Depends(users.require_manager)],
    limit: LimitParam = 20,
) -> list[UserSearchResult]:
    results = search_users(q, limit)
    return [
        UserSearchResult(user_id=str(u.user_id), email=str(u.email))
        for u, a in results
        if not a.disabled
    ]


@app.post("/projects/{project_id}/members", status_code=201)
def add_member_to_project(
    project_id: int,
    body: AddMemberRequest,
    _: Annotated[User, Depends(users.require_manager)],
) -> MemberInfo:
    """Add a user to a project.

    If the user does not exist they are created. If ``body.password`` is
    provided it is used as the initial password; otherwise one is generated and
    returned in ``generated_password`` (shown only once).
    """
    if get_project(project_id) is None:
        raise HTTPException(status_code=404, detail="Project not found")

    if body.role not in VALID_ROLES:
        raise HTTPException(
            status_code=422,
            detail=f"role must be one of {sorted(VALID_ROLES)}",
        )
    if body.role == "annotator" and _curators_annotate(project_id):
        raise HTTPException(
            status_code=422,
            detail="This project has no annotator role: curators annotate.",
        )

    generated_password: str | None = None
    user = get_user(body.email)
    if user is None:
        password = body.password if body.password else _generate_password()
        if not body.password:
            generated_password = password
        from d3textdb.schema import User as DbUser

        create_user(DbUser(email=body.email), password)
        user = get_user(body.email)
        if user is None:
            raise HTTPException(status_code=500, detail="Failed to create user")

    if body.role in EXCLUSIVE_ROLES:
        for other in EXCLUSIVE_ROLES - {body.role}:
            remove_project_member(project_id, user.user_id, other)

    add_project_member(project_id, user.user_id, body.role)
    roles = get_user_project_roles(user.user_id, project_id)
    return MemberInfo(
        user_id=str(user.user_id),
        email=str(user.email),
        roles=roles,
        generated_password=generated_password,
    )


@app.delete("/projects/{project_id}/members/{user_id}", status_code=204)
def remove_member_from_project_all_roles(
    project_id: int,
    user_id: uuid.UUID,
    _: Annotated[User, Depends(users.require_manager)],
) -> None:
    """Remove a user from a project entirely (all roles)."""
    remove_all_project_roles(project_id, user_id)


@app.delete("/projects/{project_id}/members/{user_id}/{role}", status_code=204)
def remove_member_from_project(
    project_id: int,
    user_id: uuid.UUID,
    role: str,
    _: Annotated[User, Depends(users.require_manager)],
) -> None:
    """Remove a specific role from a user within a project."""
    remove_project_member(project_id, user_id, role)


@app.get("/projects/{project_id}/ontologies")
def list_project_ontologies(
    project_id: int,
    _: Annotated[User, Depends(users.require_manager)],
) -> list[Ontology]:
    """List ontologies assigned to a project."""
    return get_project_ontologies(project_id)


@app.post("/projects/{project_id}/ontologies/{ontology_id}", status_code=204)
def assign_ontology(
    project_id: int,
    ontology_id: int,
    _: Annotated[User, Depends(users.require_manager)],
) -> None:
    """Make an ontology available for annotation within a project."""
    if get_project(project_id) is None:
        raise HTTPException(status_code=404, detail="Project not found")
    assign_ontology_to_project(project_id, ontology_id)


@app.get("/projects/{project_id}/properties")
def list_project_properties(
    project_id: int,
    current_user: Annotated[User, Depends(users.get_current_active_user)],
    user_auth: Annotated[UserAuth | None, Depends(users.get_current_user_auth)],
) -> list[PropertyResponse]:
    """Return OWL object properties plus pending proposed properties for
    the project."""
    _require_project_member(project_id, current_user, user_auth)
    owl_props = [
        PropertyResponse.model_validate(p)
        for p in get_project_properties(project_id)
    ]
    proposed, _ = list_proposed_properties(project_id, limit=500, offset=0)
    proposed_props = [
        PropertyResponse(
            curie=p["curie"],
            label=p["label"],
            domain_curie=p["domain_curie"],
            range_curie=p["range_curie"],
        )
        for p in proposed
        if p["status"] == "pending" and p["curie"]
    ]
    # Deduplicate: OWL properties take precedence over proposed ones with
    # the same curie.
    seen = {p.curie for p in owl_props}
    return owl_props + [p for p in proposed_props if p.curie not in seen]


class ProposedEntityRequest(BaseModel):
    label: str
    curie: str
    kind: str

    @field_validator("curie")
    @classmethod
    def _non_empty_curie(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped:
            raise ValueError("curie must be a non-empty CURIE")
        return stripped


class ProposedPropertyRequest(BaseModel):
    label: str
    curie: str | None = None
    domain_curie: str | None = None
    range_curie: str | None = None

    @field_validator("curie")
    @classmethod
    def _blank_curie_is_none(cls, v: str | None) -> str | None:
        # curie is optional for properties; normalize a whitespace-only value
        # to None rather than storing a blank identifier.
        if v is None:
            return None
        stripped = v.strip()
        return stripped or None


@app.get("/projects/{project_id}/proposed-entities")
def get_project_proposed_entities(
    project_id: int,
    current_user: Annotated[User, Depends(users.get_current_admin)],
    limit: LimitParam = 50,
    offset: OffsetParam = 0,
) -> ProposedEntityPage:
    """Return proposed entities for a project (curator/manager view)."""
    entities, total = list_proposed_entities(project_id, limit, offset)
    return ProposedEntityPage.model_validate(
        {"entities": entities, "total": total}
    )


@app.post("/projects/{project_id}/proposed-entities", status_code=201)
def create_project_proposed_entity(
    project_id: int,
    body: ProposedEntityRequest,
    current_user: Annotated[User, Depends(users.get_current_active_user)],
    user_auth: Annotated[UserAuth | None, Depends(users.get_current_user_auth)],
) -> ProposedEntityOut:
    """Record an annotator-proposed entity for the project."""
    _require_project_member(project_id, current_user, user_auth)
    return ProposedEntityOut.model_validate(
        store_proposed_entity(
            project_id,
            label=body.label,
            curie=body.curie,
            kind=body.kind,
            proposed_by=current_user.email,
        )
    )


class ProposedPropertyOut(BaseModel):
    proposal_id: int
    curie: str | None
    label: str
    domain_curie: str | None
    range_curie: str | None
    proposed_by: str | None
    status: str
    created_at: str


class ProposedPropertyPage(BaseModel):
    properties: list[ProposedPropertyOut]
    total: int


@app.get("/projects/{project_id}/proposed-properties")
def get_project_proposed_properties(
    project_id: int,
    current_user: Annotated[User, Depends(users.get_current_admin)],
    limit: LimitParam = 50,
    offset: OffsetParam = 0,
) -> ProposedPropertyPage:
    """Return proposed properties for a project (curator/manager view)."""
    properties, total = list_proposed_properties(project_id, limit, offset)
    return ProposedPropertyPage.model_validate(
        {"properties": properties, "total": total}
    )


@app.post("/projects/{project_id}/proposed-properties", status_code=201)
def create_project_proposed_property(
    project_id: int,
    body: ProposedPropertyRequest,
    current_user: Annotated[User, Depends(users.get_current_active_user)],
    user_auth: Annotated[UserAuth | None, Depends(users.get_current_user_auth)],
) -> ProposedPropertyOut:
    """Record an annotator-proposed property for the project."""
    _require_project_member(project_id, current_user, user_auth)
    return ProposedPropertyOut.model_validate(
        store_proposed_property(
            project_id,
            label=body.label,
            curie=body.curie,
            domain_curie=body.domain_curie,
            range_curie=body.range_curie,
            proposed_by=current_user.email,
        )
    )


@app.delete("/projects/{project_id}/ontologies/{ontology_id}", status_code=204)
def unassign_ontology(
    project_id: int,
    ontology_id: int,
    _: Annotated[User, Depends(users.require_manager)],
) -> None:
    """Remove an ontology from a project."""
    remove_ontology_from_project(project_id, ontology_id)


#: A batch above this size serialises into 2+ NCBI round-trips per id under
#: one threadpool worker; 100 keeps a single import well short of starving
#: Starlette's shared sync threadpool.
_MAX_IDENTIFIERS_PER_BATCH = 100


class AddReferencesRequest(BaseModel):
    identifiers: list[str] = Field(max_length=_MAX_IDENTIFIERS_PER_BATCH)


class AddReferencesResponse(BaseModel):
    imported: int
    already_in_project: int
    not_found: list[str]


def _is_doi(identifier: str) -> bool:
    return identifier.startswith("10.")


class ReferenceInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    reference_id: int
    pubmed_id: int | None
    doi: str | None
    title: str
    authors: str
    year: int
    abstract: str | None = None
    body: str | None = None


@app.get("/projects/{project_id}/references")
def get_project_references(
    project_id: int,
    _: Annotated[User, Depends(users.require_manager)],
) -> list[ReferenceInfo]:
    """List references associated with a project."""
    if get_project(project_id) is None:
        raise HTTPException(status_code=404, detail="Project not found")
    return [
        ReferenceInfo.model_validate(r)
        for r in list_project_references(project_id)
    ]


AnnotationStatus = Literal["not_started", "in_progress", "ready_for_curation"]


class AnnotationProgressItem(BaseModel):
    ref: str
    reference_id: int
    pubmed_id: int | None
    doi: str | None
    citation: str
    completed_by: list[str]
    in_progress_by: list[str]
    status: AnnotationStatus


class AnnotationProgress(BaseModel):
    required_annotators: int
    documents: list[AnnotationProgressItem]


@app.get("/projects/{project_id}/annotation-progress")
def project_annotation_progress(
    project_id: int,
    _: Annotated[User, Depends(users.require_manager)],
) -> AnnotationProgress:
    """Return each project reference's annotation status, for managers."""
    project = get_project(project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    required = project.required_annotators
    documents = []
    for (
        ref,
        reference_id,
        pubmed_id,
        doi,
        citation,
        completed,
        started,
    ) in get_project_annotation_progress(project_id):
        status: AnnotationStatus
        # Same threshold the curation queue admits a reference at.
        if len(completed) >= required:
            status = "ready_for_curation"
        elif completed or started:
            status = "in_progress"
        else:
            status = "not_started"
        documents.append(
            AnnotationProgressItem(
                ref=ref,
                reference_id=reference_id,
                pubmed_id=pubmed_id,
                doi=doi,
                citation=citation,
                completed_by=completed,
                in_progress_by=started,
                status=status,
            )
        )
    return AnnotationProgress(required_annotators=required, documents=documents)


class ProvenanceOut(BaseModel):
    """Who made an annotation and how curators judged it (emails, sorted)."""

    annotated_by: list[str]
    approved_by: list[str]
    rejected_by: list[str]


class ReferenceProvenanceOut(BaseModel):
    """Every annotation made to a reference, merged across annotators and
    curators.

    ``pointer_provenance[i]`` describes ``annotation.pointers[i]``, and
    ``relation_provenance[i]`` describes ``annotation.relations[i]``.
    """

    annotation: ReferenceAnnotationOut
    pointer_provenance: list[ProvenanceOut]
    relation_provenance: list[ProvenanceOut]


class _Provenance:
    def __init__(self) -> None:
        self.annotated_by: set[str] = set()
        self.approved_by: set[str] = set()
        self.rejected_by: set[str] = set()

    def out(self) -> ProvenanceOut:
        return ProvenanceOut(
            annotated_by=sorted(self.annotated_by),
            approved_by=sorted(self.approved_by),
            rejected_by=sorted(self.rejected_by),
        )


def merge_provenance(
    snapshots: list[AnnotatorSnapshot],
    curated: list[AnnotatorSnapshot],
    verdicts: list[tuple[int, str, Verdict]],
) -> tuple[
    list[tuple[Pointer, ProvenanceOut]], list[tuple[Relation, ProvenanceOut]]
]:
    """Merge annotators' completed snapshots, curators' curated annotations
    and relation verdicts into one deduplicated set of attributed
    annotations.

    Inclusion in a curated annotation or an accepted verdict counts as
    approval; a rejected verdict as rejection.
    """
    pointers: dict[tuple[str, int, int, str], tuple[Pointer, _Provenance]] = {}
    relations: dict[int, tuple[Relation, _Provenance]] = {}

    def attribute(snap: AnnotatorSnapshot, curator: bool) -> None:
        email = str(snap.user.email)
        for p in snap.pointers:
            key = (p.entity_id, p.offset, p.length, p.field)
            prov = pointers.setdefault(key, (p, _Provenance()))[1]
            (prov.approved_by if curator else prov.annotated_by).add(email)
        for r in snap.relations:
            rel_id = persisted_id(r.relation_id)
            prov = relations.setdefault(rel_id, (r, _Provenance()))[1]
            (prov.approved_by if curator else prov.annotated_by).add(email)

    for snap in snapshots:
        attribute(snap, curator=False)
    for snap in curated:
        attribute(snap, curator=True)
    for rel_id, email, verdict in verdicts:
        if rel_id in relations:
            prov = relations[rel_id][1]
            if verdict is Verdict.accepted:
                prov.approved_by.add(email)
            else:
                prov.rejected_by.add(email)
    return (
        [(p, prov.out()) for p, prov in pointers.values()],
        [(r, prov.out()) for r, prov in relations.values()],
    )


@app.get("/projects/{project_id}/provenance")
def reference_provenance(
    project_id: int,
    ref_identifier: str,
    current_user: Annotated[User, Depends(users.require_manager)],
) -> ReferenceProvenanceOut:
    """Return a reference's annotations with who made and approved each,
    for managers.

    Annotators count once they have completed the reference; work still in
    progress is not shown.
    """
    ref = resolve_reference(ref_identifier, project_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="Reference not found")
    reference_id = persisted_id(ref.reference_id)
    snapshots = get_annotator_snapshots(project_id, reference_id)
    curated = get_curated_annotations(project_id, reference_id)
    relation_ids = [
        persisted_id(r.relation_id)
        for snap in (*snapshots, *curated)
        for r in snap.relations
    ]
    pointers, relations = merge_provenance(
        snapshots, curated, get_relation_verdicts(project_id, relation_ids)
    )
    curies = {p.entity_id for p, _ in pointers} | {
        curie for r, _ in relations for curie in (r.subject, r.object)
    }
    reference = ref.model_copy(
        update={
            "abstract": render_reference_abstract(ref),
            "body": render_reference_body(ref),
        }
    )
    annotation = ReferenceAnnotationOut(
        user=current_user,
        reference=ReferenceOut.model_validate(reference),
        entities=[
            EntityAnnotationOut.model_validate(e)
            for e in get_entities_by_curies(sorted(curies))
        ],
        pointers=[PointerOut.model_validate(p) for p, _ in pointers],
        relations=[RelationOut.model_validate(r) for r, _ in relations],
        completed=False,
        last_updated=None,
        project_id=project_id,
    )
    return ReferenceProvenanceOut(
        annotation=annotation,
        pointer_provenance=[prov for _, prov in pointers],
        relation_provenance=[prov for _, prov in relations],
    )


@app.post("/projects/{project_id}/references")
def add_references(
    project_id: int,
    body: AddReferencesRequest,
    _: Annotated[User, Depends(users.require_manager)],
) -> AddReferencesResponse:
    """Add references to a project by PubMed ID or DOI."""
    if get_project(project_id) is None:
        raise HTTPException(status_code=404, detail="Project not found")

    existing_ids = get_project_reference_ids(project_id)
    imported = 0
    already_in_project = 0
    not_found: list[str] = []
    # One adapter (one httpx.Client) for the whole batch, so its connection
    # pool and rate-limiter state span every identifier instead of resetting
    # per call.
    ncbi_adapter = NCBIAdapter()

    for identifier in body.identifiers:
        identifier = identifier.strip()
        if not identifier:
            continue
        if _is_doi(identifier):
            ref = get_reference_by_doi(identifier)
            pubmed_id = None
        else:
            try:
                pubmed_id = int(identifier)
            except ValueError:
                not_found.append(identifier)
                continue
            ref = get_reference_by_pubmed_id(pubmed_id)

        if ref is None and pubmed_id is not None:
            fetched = fetch_reference_from_ncbi(pubmed_id, ncbi_adapter)
            if fetched is not None:
                ref_id = store_reference(fetched)
                add_reference_to_project(project_id, ref_id)
                existing_ids.add(ref_id)
                imported += 1
                continue

        if ref is None:
            not_found.append(identifier)
        elif ref.reference_id in existing_ids:
            already_in_project += 1
        else:
            reference_id = persisted_id(ref.reference_id)
            add_reference_to_project(project_id, reference_id)
            existing_ids.add(reference_id)
            imported += 1

    return AddReferencesResponse(
        imported=imported,
        already_in_project=already_in_project,
        not_found=not_found,
    )


MAX_PDF_BYTES = 64 * 1024 * 1024
MAX_PDF_BATCH_BYTES = 512 * 1024 * 1024
_PDF_CHUNK = 1024 * 1024
_PDF_MAGIC = b"%PDF-"
# A multipart filename is whatever the client wrote in the header, so it is
# capped before it is stored. 255 is what a filesystem would have allowed the
# uploader anyway, so a name a manager can recognise always survives whole.
_MAX_FILENAME_CHARS = 255


class RejectedPdf(BaseModel):
    filename: str
    #: User-facing prose: the Import PDFs page shows it to the manager as-is.
    reason: str


class UploadPdfsResponse(BaseModel):
    queued: int
    already_queued: int
    already_parsed: int
    rejected: list[RejectedPdf]


class PdfJobOut(BaseModel):
    job_id: int
    status: PdfIngestStatus
    error: str | None
    reference_id: int | None
    #: What this project uploaded the PDF under, or ``None`` for a job queued
    #: before the name was recorded. Shown as text, never joined onto a path.
    filename: str | None
    #: Pages OCR'd so far, and the PDF's page count once rendering has found
    #: it. Both are 0/``None`` until the worker leases the job; ``pages_total``
    #: stays ``None`` for a job that finishes (or fails) before the worker
    #: gets that far.
    pages_done: int
    pages_total: int | None


def _upload_filename(file: StreamedUpload) -> str | None:
    """The name to show this upload under, or ``None`` if it carries none.

    Truncated rather than refused: the name is decoration on a progress row,
    so an absurd one is not worth failing an otherwise valid PDF over, and an
    unbounded client string does not belong in a stored column. Annotated
    with Starlette's ``UploadFile`` for the reason :func:`_stage_pdf` is.
    """
    name = (file.filename or "").strip()
    return name[:_MAX_FILENAME_CHARS] or None


def _batch_too_large_reason() -> str:
    """Explain a batch turned away whole, before any of it was read."""
    return (
        "This upload is larger than the "
        f"{MAX_PDF_BATCH_BYTES // 1024 // 1024} MB one batch may carry. "
        "Nothing was queued — send the files in smaller batches."
    )


def _size_limit_reason(budget: int) -> str:
    """Explain which of the two size caps turned a file away."""
    if budget < MAX_PDF_BYTES:
        return (
            f"Over the {MAX_PDF_BATCH_BYTES // 1024 // 1024} MB limit for one "
            "upload — send this file in a separate batch."
        )
    return (
        f"Larger than the {MAX_PDF_BYTES // 1024 // 1024} MB limit for one "
        "file — split it or upload a smaller scan."
    )


async def _stage_pdf(
    file: StreamedUpload, budget: int
) -> tuple[pathlib.Path, str, int] | str:
    """Copy an upload into the staging directory under its SHA-256.

    The client-supplied name and content type are not evidence of anything, so
    the file is identified by its header bytes and measured as it is written.
    Annotated with Starlette's ``UploadFile`` rather than FastAPI's subclass
    because that is what the multipart parser actually constructs.

    :class:`DeclaredBodyLimit` turns a batch away on its declared length
    before any of this runs, but a client that understates ``Content-Length``
    or sends a chunked request declaring none gets here anyway, so the
    accounting below is what actually bounds what is written.

    :param budget: Bytes still available to this batch; the copy is abandoned
        when either it or the per-file cap is passed.
    :return: The staged path, hex digest and byte count, or the reason the
        upload was refused.
    """
    header = await file.read(len(_PDF_MAGIC))
    if header != _PDF_MAGIC:
        return "Not a PDF — save the document as a PDF and upload it again."

    PDF_STAGING_DIR.mkdir(parents=True, exist_ok=True)
    cap = min(MAX_PDF_BYTES, budget)
    digest = hashlib.sha256()
    written = 0
    fd, tmp_path = tempfile.mkstemp(dir=PDF_STAGING_DIR, suffix=".part")
    complete = False
    try:
        with os.fdopen(fd, "wb") as staged:
            chunk = header
            while chunk:
                written += len(chunk)
                if written > cap:
                    return _size_limit_reason(budget)
                digest.update(chunk)
                staged.write(chunk)
                chunk = await file.read(_PDF_CHUNK)
        complete = True
    finally:
        if not complete:
            os.unlink(tmp_path)

    # Naming the staged copy after the hash — which is also the job key — is
    # what lets a re-upload restore the bytes where the worker looks for them:
    # it derives the path from the staging directory it is configured with now,
    # so only the name has to agree, not the directory the row was written in.
    sha256 = digest.hexdigest()
    final = PDF_STAGING_DIR / f"{sha256}.pdf"
    os.replace(tmp_path, final)
    return final, sha256, written


@app.post("/projects/{project_id}/pdfs")
async def upload_project_pdfs(
    project_id: int,
    files: list[UploadFile],
    _: Annotated[User, Depends(users.require_manager)],
) -> UploadPdfsResponse:
    """Stage uploaded PDFs and queue each one for the ingest worker.

    Returns once the files are on disk; each article joins the project's
    annotation queue as the worker finishes it, not when the batch does. A PDF
    the worker already parsed is linked into the project immediately, and one
    whose parse failed is returned to the queue for another attempt.
    """
    if get_project(project_id) is None:
        raise HTTPException(status_code=404, detail="Project not found")

    queued = 0
    already_queued = 0
    already_parsed = 0
    rejected: list[RejectedPdf] = []
    budget = MAX_PDF_BATCH_BYTES

    for file in files:
        staged = await _stage_pdf(file, budget)
        if isinstance(staged, str):
            rejected.append(
                RejectedPdf(filename=file.filename or "", reason=staged)
            )
            continue
        path, sha256, written = staged
        budget -= written
        job, created = enqueue_pdf_job(
            sha256, str(path), project_id, _upload_filename(file)
        )
        if created:
            queued += 1
        elif job.status is PdfIngestStatus.failed:
            # A requeue the lease fence turns away means another upload got
            # there first and a worker already holds the job.
            if requeue_pdf_job(persisted_id(job.job_id), job.attempts):
                queued += 1
            else:
                already_queued += 1
        elif job.status is PdfIngestStatus.done:
            already_parsed += 1
        else:
            already_queued += 1

    return UploadPdfsResponse(
        queued=queued,
        already_queued=already_queued,
        already_parsed=already_parsed,
        rejected=rejected,
    )


@app.get("/projects/{project_id}/pdf-jobs")
def get_project_pdf_jobs(
    project_id: int,
    _: Annotated[User, Depends(users.require_manager)],
) -> list[PdfJobOut]:
    """Report the PDF ingest jobs this project is waiting on."""
    if get_project(project_id) is None:
        raise HTTPException(status_code=404, detail="Project not found")
    return [
        PdfJobOut(
            job_id=persisted_id(job.job_id),
            status=job.status,
            error=job.error,
            reference_id=job.reference_id,
            filename=filename,
            pages_done=job.pages_done,
            pages_total=job.pages_total,
        )
        for job, filename in list_pdf_jobs_for_project(project_id)
    ]


# A served segment is only ever a job key and a counter the sink generated;
# both shapes are checked before either reaches the filesystem, so nothing a
# client sends is ever joined onto a path.
_PDF_SHA_RE = re.compile(r"[0-9a-f]{64}")
_PDF_ASSET_RE = re.compile(r"[0-9]{3,}\.png")

# A crop is immutable for the life of its path: the sink empties the whole
# document directory per parse, and the job it is keyed on is unique per PDF
# and never leased again once done — so no directory a served article points
# at is ever rewritten. A week rather than a year all the same, so that a
# directory rewritten out from under a live article heals by itself.
# ``private`` because the response is member-gated: a shared cache holding one
# member's copy would hand it to whoever asked next.
_CROP_CACHE_CONTROL = "private, max-age=604800"


@app.get("/pdf-assets/{pdf_sha256}/{asset}", response_class=FileResponse)
def fetch_pdf_asset(
    pdf_sha256: str,
    asset: str,
    request: Request,
    current_user: Annotated[User, Depends(users.get_current_active_user)],
    user_auth: Annotated[UserAuth | None, Depends(users.get_current_user_auth)],
) -> Response:
    """Serve one figure crop carved out of a parsed PDF.

    Gated like the article it belongs to: the crop is part of the body a
    member reads through ``/reference/``, so anyone who may open the article
    may load its figures and nobody else. The URL carries no project — it is
    written into stored HTML that outlives any one project's interest in the
    file — so the projects are read back from the job the hash keys, and a
    hash no job claims is refused rather than reported as missing.
    """
    if not _PDF_SHA_RE.fullmatch(pdf_sha256) or not _PDF_ASSET_RE.fullmatch(
        asset
    ):
        raise HTTPException(status_code=404, detail="Asset not found")
    if not any(
        can_access_project(
            user_auth, get_user_project_roles(current_user.user_id, project_id)
        )
        for project_id in pdf_job_project_ids(pdf_sha256)
    ):
        raise HTTPException(status_code=403, detail="Access denied")
    crop = PDF_ASSET_DIR / pdf_sha256 / asset
    if not crop.is_file():
        raise HTTPException(status_code=404, detail="Asset not found")
    response = FileResponse(
        crop,
        media_type="image/png",
        stat_result=crop.stat(),
        headers={"cache-control": _CROP_CACHE_CONTROL},
    )
    # ``FileResponse`` publishes an etag but never honours one back, so a
    # revalidation costs the whole body unless it is answered here. The weaker
    # ``If-Modified-Since`` is ignored: an etag is always there to be sent, so
    # nothing ever falls back to the date.
    if request.headers.get("if-none-match") == response.headers["etag"]:
        return NotModifiedResponse(response.headers)
    return response


def _delete_pdf_files(pdf_sha256: str) -> None:
    """Delete the staged PDF and the figure crops of one imported document.

    Called once the rows are already gone, so an interrupted removal leaves
    files nothing points at rather than an article whose figures have gone
    missing. A staged PDF left behind that way is taken by the retention sweep
    the deployment guide describes; nothing sweeps the crops.

    Best-effort on each: an operator sweep may have taken either already, and
    a file that is gone is the state this is reaching for, so a missing one
    must not fail the removal that called it.
    """
    (PDF_STAGING_DIR / f"{pdf_sha256}.pdf").unlink(missing_ok=True)
    shutil.rmtree(PDF_ASSET_DIR / pdf_sha256, ignore_errors=True)


@app.delete("/projects/{project_id}/references/{reference_id}", status_code=204)
def remove_reference(
    project_id: int,
    reference_id: int,
    _: Annotated[User, Depends(users.require_manager)],
) -> None:
    """Remove a reference from a project, with its PDF if it held the last.

    An article imported from a PDF keeps the uploaded file and a directory of
    figure crops. Both are deleted once no project holds the article any
    more, since nothing can ever reach them again.
    """
    try:
        orphaned = remove_reference_from_project(project_id, reference_id)
    except ValueError as e:
        raise HTTPException(
            status_code=404, detail="Reference not found"
        ) from e
    if orphaned is not None:
        _delete_pdf_files(orphaned)


class QueueItem(BaseModel):
    ref: str
    citation: str
    completed: bool


@app.get("/projects/{project_id}/queue")
def project_annotation_queue(
    project_id: int,
    current_user: Annotated[User, Depends(users.get_current_active_user)],
    user_auth: Annotated[UserAuth | None, Depends(users.get_current_user_auth)],
) -> list[QueueItem]:
    """Return the annotation queue for the current user within a project."""
    roles = get_user_project_roles(current_user.user_id, project_id)
    if not can_access_project(user_auth, roles):
        raise HTTPException(status_code=403, detail="Access denied")
    items = get_project_queue_with_status(project_id, current_user.user_id)
    return [
        QueueItem(ref=ref, citation=citation, completed=completed)
        for ref, citation, completed in items
    ]


@app.post("/projects/{project_id}/queue/complete", status_code=204)
def complete_queue_item(
    project_id: int,
    ref: str,
    current_user: Annotated[User, Depends(users.get_current_active_user)],
    user_auth: Annotated[UserAuth | None, Depends(users.get_current_user_auth)],
) -> None:
    """Mark a reference as complete for the current user within a project."""
    roles = get_user_project_roles(current_user.user_id, project_id)
    if not can_access_project(user_auth, roles):
        raise HTTPException(status_code=403, detail="Access denied")
    mark_annotation_complete(project_id, current_user.user_id, ref)


@app.delete("/projects/{project_id}/queue/complete", status_code=204)
def uncomplete_queue_item(
    project_id: int,
    ref: str,
    current_user: Annotated[User, Depends(users.get_current_active_user)],
    user_auth: Annotated[UserAuth | None, Depends(users.get_current_user_auth)],
) -> None:
    """Mark a reference as incomplete for the current user within a project."""
    roles = get_user_project_roles(current_user.user_id, project_id)
    if not can_access_project(user_auth, roles):
        raise HTTPException(status_code=403, detail="Access denied")
    mark_annotation_incomplete(project_id, current_user.user_id, ref)


@app.patch("/projects/{project_id}/curation/entity-curie", status_code=204)
def curator_rename_entity_curie(
    project_id: int,
    curie: str,
    body: UpdateCurieRequest,
    current_user: Annotated[User, Depends(users.get_current_active_user)],
    user_auth: Annotated[UserAuth | None, Depends(users.get_current_user_auth)],
) -> None:
    """Rename a proposed entity's CURIE (curator access).

    Only unconfirmed (proposed) entities may be renamed via this endpoint.
    """
    _require_curator(project_id, current_user, user_auth)
    entities = get_entities_by_curies([curie])
    if not entities:
        raise HTTPException(status_code=404, detail="Entity not found")
    entity = entities[0]
    if entity.confirmed:
        raise HTTPException(
            status_code=409,
            detail="Only proposed (unconfirmed) entities can be renamed",
        )
    # The lookup and rename are global by CURIE; scope to this project so a
    # curator cannot rename another project's proposed entity. A legacy row
    # predating the project_id column carries a NULL project_id; adopt it into
    # the current project rather than leaving it permanently un-renamable.
    entity_project_id = get_entity_project_id(curie)
    if entity_project_id is None:
        backfill_entity_project(curie, project_id)
    elif entity_project_id != project_id:
        raise HTTPException(status_code=404, detail="Entity not found")
    update_entity_curie(curie, body.new_curie)


@app.get("/projects/{project_id}/curation/queue")
def curation_queue(
    project_id: int,
    current_user: Annotated[User, Depends(users.get_current_active_user)],
    user_auth: Annotated[UserAuth | None, Depends(users.get_current_user_auth)],
) -> list[ReferenceInfo]:
    """Return references ready for curation (have enough annotator
    completions)."""
    roles = get_user_project_roles(current_user.user_id, project_id)
    if not can_curate_project(project_id, roles):
        raise HTTPException(status_code=403, detail="Curator access required")
    refs = get_curation_queue(project_id)
    return [
        ReferenceInfo(
            reference_id=persisted_id(r.reference_id),
            pubmed_id=r.pubmed_id,
            doi=r.doi,
            title=r.title,
            authors=r.authors,
            year=r.year,
        )
        for r in refs
    ]


class EntityOut(BaseModel):
    entity_id: str
    preferred_name: str
    kind: str
    confirmed: bool


class EvidencePointerItem(BaseModel):
    offset: int
    length: int


class EvidenceItem(BaseModel):
    reference_id: int
    pubmed_id: int | None
    title: str
    body: str | None
    # A null body is the ordinary case of a reference with no stored text; a
    # curator needs to tell that apart from text that failed to render.
    body_error: str | None = None
    subject_pointers: list[EvidencePointerItem]
    object_pointers: list[EvidencePointerItem]


class ClaimItem(BaseModel):
    relation_id: int
    subject: str
    predicate: str
    object: str
    verdict: Verdict | None = None
    evidence: list[EvidenceItem]


class ClaimsResponse(BaseModel):
    claims: list[ClaimItem]
    entities: dict[str, EntityOut]


@app.get("/projects/{project_id}/curation/claims")
def curation_claims(
    project_id: int,
    current_user: Annotated[User, Depends(users.get_current_active_user)],
    user_auth: Annotated[UserAuth | None, Depends(users.get_current_user_auth)],
) -> ClaimsResponse:
    """Return all unique relations from completed annotations, with evidence."""
    roles = get_user_project_roles(current_user.user_id, project_id)
    if not can_curate_project(project_id, roles):
        raise HTTPException(status_code=403, detail="Curator access required")

    claims_map, refs, entity_curies, relation_ids = get_curation_claims(
        project_id
    )
    decisions = get_curation_decisions(project_id, current_user.user_id)

    entity_list = get_entities_by_curies(list(entity_curies))
    entities = {
        e.entity_id: EntityOut(
            entity_id=e.entity_id,
            preferred_name=e.preferred_name,
            kind=e.kind,
            confirmed=e.confirmed,
        )
        for e in entity_list
    }

    claims: list[ClaimItem] = []
    for (subject, predicate, object_), evidence_map in claims_map.items():
        relation_id = relation_ids[(subject, predicate, object_)]
        evidence_items: list[EvidenceItem] = []
        for ref_id, ptrs in evidence_map.items():
            ref = refs.get(ref_id)
            if ref is None:
                continue
            body_html, body_error = render_reference_body_or_reason(ref)
            evidence_items.append(
                EvidenceItem(
                    reference_id=ref_id,
                    pubmed_id=ref.pubmed_id,
                    title=ref.title,
                    body=body_html,
                    body_error=body_error,
                    subject_pointers=[
                        EvidencePointerItem(offset=offset, length=length)
                        for offset, length in ptrs["subject_pointers"]
                    ],
                    object_pointers=[
                        EvidencePointerItem(offset=offset, length=length)
                        for offset, length in ptrs["object_pointers"]
                    ],
                )
            )
        claims.append(
            ClaimItem(
                relation_id=relation_id,
                subject=subject,
                predicate=predicate,
                object=object_,
                verdict=decisions.get(relation_id),
                evidence=evidence_items,
            )
        )

    return ClaimsResponse(claims=claims, entities=entities)


class VerdictBody(BaseModel):
    verdict: Verdict


@app.post(
    "/projects/{project_id}/curation/claims/{relation_id}/verdict",
    status_code=204,
)
def set_claim_verdict(
    project_id: int,
    relation_id: int,
    body: VerdictBody,
    current_user: Annotated[User, Depends(users.get_current_active_user)],
    user_auth: Annotated[UserAuth | None, Depends(users.get_current_user_auth)],
) -> None:
    """Record the current curator's accept/reject verdict on a relation."""
    roles = get_user_project_roles(current_user.user_id, project_id)
    if not can_curate_project(project_id, roles):
        raise HTTPException(status_code=403, detail="Curator access required")
    set_curation_decision(
        project_id, relation_id, current_user.user_id, body.verdict
    )


class AnnotatorSnapshotResponse(BaseModel):
    user_id: str
    email: str
    reference_id: int
    pointers: list[PointerOut]
    relations: list[RelationOut]
    created_at: str


class SnapshotsResponse(BaseModel):
    """Snapshot collection enriched with entity metadata.

    ``entities`` maps each CURIE that appears in any pointer to its display
    name and kind, so the frontend doesn't need a separate lookup.
    ``reference`` carries the reference title and metadata for display.
    ``curated_pointers`` and ``curated_relations`` carry this curator's
    previously saved curated annotation (empty lists if none yet).
    """

    reference: ReferenceInfo
    entities: dict[str, EntityOut]
    snapshots: list[AnnotatorSnapshotResponse]
    curated_pointers: list[PointerOut] = []
    curated_relations: list[RelationOut] = []


def can_access_project(user_auth: UserAuth | None, roles: list[str]) -> bool:
    """Return True if the user has any project role or the can_manage flag."""
    return bool(roles) or (
        user_auth is not None
        and (user_auth.can_manage or user_auth.is_super_user)
    )


def _curators_annotate(project_id: int) -> bool:
    project = get_project(project_id)
    return project is not None and project.curators_annotate


def can_annotate_project(project_id: int, roles: list[str]) -> bool:
    """Return True if the roles annotate in this project's workflow."""
    role = "curator" if _curators_annotate(project_id) else "annotator"
    return role in roles


def can_curate_project(project_id: int, roles: list[str]) -> bool:
    """Return True if the roles curate in this project's workflow."""
    role = "manager" if _curators_annotate(project_id) else "curator"
    return role in roles


def _require_project_member(
    project_id: int, current_user: User, user_auth: UserAuth | None
) -> None:
    roles = get_user_project_roles(current_user.user_id, project_id)
    if not can_access_project(user_auth, roles):
        raise HTTPException(status_code=403, detail="Access denied")


def _require_curator(
    project_id: int, current_user: User, user_auth: UserAuth | None
) -> None:
    roles = get_user_project_roles(current_user.user_id, project_id)
    if not can_curate_project(project_id, roles):
        raise HTTPException(status_code=403, detail="Curator access required")


@app.get("/projects/{project_id}/curation/{reference_id}/snapshots")
def annotator_snapshots(
    project_id: int,
    reference_id: int,
    current_user: Annotated[User, Depends(users.get_current_active_user)],
    user_auth: Annotated[UserAuth | None, Depends(users.get_current_user_auth)],
) -> SnapshotsResponse:
    """Return each annotator's completed snapshot for a reference.

    Also includes entity metadata (name, kind) for every CURIE referenced in
    any pointer, so the frontend can display meaningful labels.
    """
    _require_curator(project_id, current_user, user_auth)
    ref = get_reference_by_id(reference_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="Reference not found")
    snapshots = get_annotator_snapshots(project_id, reference_id)

    all_curies = {p.entity_id for s in snapshots for p in s.pointers}
    entity_list = get_entities_by_curies(list(all_curies))
    entities = {
        e.entity_id: EntityOut(
            entity_id=e.entity_id,
            preferred_name=e.preferred_name,
            kind=e.kind,
            confirmed=e.confirmed,
        )
        for e in entity_list
    }

    snapshot_responses = [
        AnnotatorSnapshotResponse(
            user_id=str(s.user.user_id),
            email=str(s.user.email),
            reference_id=s.reference_id,
            pointers=[PointerOut.model_validate(p) for p in s.pointers],
            relations=[RelationOut.model_validate(r) for r in s.relations],
            created_at=s.created_at.isoformat(),
        )
        for s in snapshots
    ]
    abstract_html = render_reference_abstract(ref)
    body_html = render_reference_body(ref)

    curated_ptr_rows, curated_rel_rows = get_curated_annotation(
        project_id, reference_id, current_user.user_id
    )
    curated_pointers = [PointerOut.model_validate(p) for p in curated_ptr_rows]
    curated_relations = [
        RelationOut.model_validate(r) for r in curated_rel_rows
    ]

    return SnapshotsResponse(
        reference=ReferenceInfo(
            reference_id=persisted_id(ref.reference_id),
            pubmed_id=ref.pubmed_id,
            doi=ref.doi,
            title=ref.title,
            authors=ref.authors,
            year=ref.year,
            abstract=abstract_html,
            body=body_html,
        ),
        entities=entities,
        snapshots=snapshot_responses,
        curated_pointers=curated_pointers,
        curated_relations=curated_relations,
    )


class SaveCuratedRequest(BaseModel):
    pointers: list[PointerIn]
    relations: list[RelationIn]


@app.post(
    "/projects/{project_id}/curation/{reference_id}",
    status_code=204,
)
def save_curated(
    project_id: int,
    reference_id: int,
    body: SaveCuratedRequest,
    current_user: Annotated[User, Depends(users.get_current_active_user)],
    user_auth: Annotated[UserAuth | None, Depends(users.get_current_user_auth)],
) -> None:
    """Persist the curator's curated annotation for a reference.

    Replaces any previous curated annotation by the same curator for this
    (project, reference) pair.
    """
    _require_curator(project_id, current_user, user_auth)
    pointers = [
        Pointer(
            reference_id=p.reference_id,
            entity_id=p.entity_id,
            offset=p.offset,
            length=p.length,
            field=p.field,
            exact_text=p.exact_text,
            prefix_text=p.prefix_text,
            suffix_text=p.suffix_text,
        )
        for p in body.pointers
    ]
    relations = [
        Relation(
            predicate=r.predicate,
            subject=r.subject,
            object=r.object,
        )
        for r in body.relations
    ]
    save_curated_annotation(
        project_id, reference_id, current_user.user_id, pointers, relations
    )
