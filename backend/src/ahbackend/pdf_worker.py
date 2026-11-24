"""The background process that drains the PDF ingest queue.

A process of its own rather than a task in the API's lifespan: the API runs
under gunicorn with two workers, so a lifespan task would start twice and both
copies would contend for the one GPU.
"""

import contextlib
import logging
import re
import shutil
import time
from difflib import SequenceMatcher
from pathlib import Path

import httpx
from d3textdb.schema import BodyFormat, Reference
from manuscribe import (
    ImageSink,
    ManuscribeError,
    OcrUnavailableError,
    ParsedDocument,
    PdfInputError,
    lightonocr_pdf_to_document,
    load_ocr_model,
)
from manuscribe.pipeline import OcrModel
from xmlparser import ArticleMeta

from ahbackend.config import PDF_ASSET_DIR, PDF_STAGING_DIR, VLLM_URL
from ahbackend.db.operations import (
    complete_pdf_job,
    fail_pdf_job,
    lease_next_pdf_job,
    reclaim_leases,
    requeue_pdf_job,
    store_reference,
    update_pdf_job_progress,
)
from ahbackend.fetch import fetch_metadata_from_doi
from ahbackend.utils import persisted_id

_log = logging.getLogger(__name__)

# How long to wait before looking at the queue again, whether it was empty or
# the job that was leased went back.
_IDLE_SECONDS = 5.0

# A garbled response, or a page the OCR server never finished, is usually
# transient, but may be a genuine defect; the cap turns the second kind into a
# failed job a manager can see instead of a loop that re-burns the GPU forever.
_MAX_RETRY_ATTEMPTS = 2

# An outage branch is deliberately uncapped by _MAX_RETRY_ATTEMPTS above — a
# restarted OCR host should not fail a job after a couple of blips — but a
# host that never comes back must still surface eventually. With nothing else
# in the queue, a lease is retried about every _IDLE_SECONDS, so this many
# attempts spans on the order of a few hours: long enough to outlast a
# restart or a deploy, short enough that a standing outage is a same-day
# manager-visible failure rather than a silent forever-loop.
_MAX_OUTAGE_RETRY_ATTEMPTS = 2000

# How alike the parsed title and the registered one must read before the
# difference is worth logging. Loose enough that OCR dropping a diacritic or a
# subtitle's punctuation is not reported as a disagreement.
_TITLE_AGREEMENT = 0.8

# How many leases a document may take before the start-up reclaim gives up on
# it. Nothing else can: the in-process caps below only fire when the parser
# raises inside a living process, and a document that kills the worker outright
# runs no Python at all. Three leaves room for two ordinary restarts — an
# update, an unlucky OOM — before a document is called poison.
_MAX_LEASE_ATTEMPTS = 3

# What a manager reads on the import page for a document the reclaim gave up
# on. It says what the counter knows and no more: the worker took the document
# again and again and never came back with a parse. Why it never came back —
# the document, the machine, the OCR server — is not recorded anywhere this
# can read.
_RECLAIM_ERROR = (
    "This PDF was handed to the worker repeatedly and no parse of it ever "
    "finished. Upload it again to retry it."
)

# What a manager reads for a job whose staged PDF is not on disk. Re-uploading
# the same bytes restores the file under the same name and returns the job to
# the queue, so that is the whole remedy.
_MISSING_PDF_ERROR = (
    "The uploaded PDF is no longer in the staging directory. Upload it again "
    "to retry it."
)

# What a manager reads for a document abandoned because a page outlived the
# OCR server's per-request budget. Written out rather than taken from the
# cause, which is an httpx timeout whose message is usually empty, and it says
# a re-upload is pointless: the next pass reaches the same page and waits out
# the same budget.
_OCR_TIMEOUT_ERROR = (
    "A page of this PDF was still being read when the time allowed for one "
    "page ran out, on every attempt. Uploading it again will stop on the "
    "same page."
)

# What a manager reads for a job abandoned after the OCR host stayed
# unreachable past _MAX_OUTAGE_RETRY_ATTEMPTS retries — a standing outage
# rather than the routine restart that branch is meant to ride out silently.
# Written out, not the bare cause, so it does not read like a page-parsing
# failure: the fix is to bring the OCR server back, not to re-upload.
_OCR_OUTAGE_ERROR = (
    "The OCR server has been unreachable for far longer than a routine "
    "restart, on every attempt. Confirm it is back up, then upload this PDF "
    "again."
)

# Root-relative on purpose: the hostname would otherwise be frozen into body
# HTML that outlives every deployment it was parsed on. The prefix is the
# SvelteKit proxy route, which is what holds the auth cookie.
_ASSET_URL_PREFIX = "/api/pdf-assets"

_HEADER_END = "</header>\n"
_BODY_END = "\n</body>"
_ABSTRACT_OPEN = "<section class='abstract'>"
_ABSTRACT_CLOSE = "</section>"


def split_document(html: str) -> tuple[str | None, str]:
    """Split manuscribe's standalone document into its abstract and its body.

    An annotation's offsets are scoped to one field or the other
    (``Pointer.field`` is ``"abstract"`` or ``"body"``), so the two halves
    cannot be stored as one string. The header is dropped — its title and
    byline are stored as columns — and everything else, the metadata panel
    included, stays with the body.

    :raises ValueError: when the HTML is not the shell manuscribe assembles,
        or carries an abstract section this cannot read. Falling back to
        storing the whole document as the body would repeat the abstract
        inside it and shift every body offset; falling back to "no abstract"
        would drop it.
    """
    start = html.find(_HEADER_END)
    end = html.rfind(_BODY_END)
    if start < 0 or end < start:
        raise ValueError(
            "parsed document is not wrapped in the expected "
            "<header>…</body> shell"
        )
    content = html[start + len(_HEADER_END) : end].strip()
    if not content.startswith(_ABSTRACT_OPEN):
        # A paper with no abstract opens with the metadata panel or the body
        # div. A <section> that is not the marker above means manuscribe
        # respelled it: it emits <section> nowhere else, and its content
        # sanitiser drops the tag, so OCR text cannot produce one. Reading
        # that as "no abstract" would empty every abstract in silence.
        if content.startswith("<section"):
            raise ValueError(
                "parsed document opens with a <section> that is not "
                f"{_ABSTRACT_OPEN!r}: manuscribe's abstract markup changed"
            )
        return None, content
    close = content.index(_ABSTRACT_CLOSE)
    abstract = content[len(_ABSTRACT_OPEN) : close].strip()
    body = content[close + len(_ABSTRACT_CLOSE) :].strip()
    return abstract or None, body


_BYLINE_ENTRY_SEP = re.compile(r"\s*;\s*|,\s+(?!\d)|\s+and\s+")
_TRAILING_AFFILIATION_MARK = re.compile(r"[\d,\s]*\*?$")


def _normalize_byline(byline: str) -> str:
    """Reshape manuscribe's raw byline into ``cse_citation``'s expected form.

    manuscribe emits "GivenName LastName" entries, each with the paper's
    affiliation-superscript digits — one or several, comma-joined with no
    space ("Park1,2") — and sometimes a corresponding-author ``*`` glued
    directly onto the name. Entries are separated by ``;``, by ``,`` followed
    by whitespace (an affiliation-list comma never has trailing whitespace,
    so it is not mistaken for one), or by ``and`` before the last name (e.g.
    ``"Nianyang Wu1; \\n  Dongqin Jian1"`` or ``"Jin-Young Lee1, Sung-Hyun
    Park1,2 ... and Seung-Goo Lee1,2*"``). ``cse_citation``
    (``ahbackend.utils``) expects "LastName, GivenName" entries with nothing
    else attached, the shape a DOI record's author list already has.
    """
    entries = []
    for raw in _BYLINE_ENTRY_SEP.split(byline):
        name = _TRAILING_AFFILIATION_MARK.sub("", raw.strip()).strip()
        if not name:
            continue
        given, _, last = name.rpartition(" ")
        entries.append(f"{last}, {given}" if given else last)
    return "; ".join(entries)


def reference_from(
    doc: ParsedDocument, meta: ArticleMeta | None = None
) -> Reference:
    """Map a parsed PDF onto the row the annotation queue reads.

    The DOI's record is the bibliographic authority wherever it has one, the
    title and byline included, and what the parse read off the page fills only
    what the record leaves empty. That way round because a registered record
    is filed by the publisher while the header is recovered from a scan: of
    four documents parsed here, two had a section heading ("RESULTS AND
    DISCUSSION") read as the title, and all four had a byline carrying
    affiliation digits and newlines that no citation key can be built from —
    the fallback byline is reshaped by ``_normalize_byline`` for that reason.

    A disagreement between the two titles is logged rather than resolved. It
    means either that the header was misread — the common case — or that the
    DOI itself belongs to something else, such as a paper in the bibliography,
    which no comparison here can tell apart. The stored DOI is what a curator
    checks it against.

    Journal, volume, pages and year are stored empty when there is no record,
    since the columns are not nullable and a PDF carries none of them.

    :param meta: The DOI's record, or ``None`` when the document carried no
        DOI, Crossref had no work under it, or the lookup failed.
    """
    abstract, body = split_document(doc.html)
    if meta is not None and _titles_differ(doc.title, meta.title):
        _log.warning(
            "DOI %s is registered as %r, while the parse read the title as "
            "%r; the registered record is the one stored",
            doc.doi,
            meta.title,
            doc.title,
        )
    meta = meta or ArticleMeta()
    return Reference(
        doi=doc.doi,
        authors=meta.authors or _normalize_byline(doc.byline),
        title=meta.title or doc.title,
        journal=meta.journal,
        volume=meta.volume,
        number=meta.number,
        pages=meta.pages,
        year=meta.year,
        abstract=abstract,
        body=body,
        body_format=BodyFormat.html,
    )


def _titles_differ(ocr_title: str, record_title: str) -> bool:
    """Whether the two titles are far enough apart to be worth logging.

    Not a decision about which to keep — only a filter, so that OCR dropping a
    diacritic or a subtitle's punctuation does not log on every import.
    """
    if not ocr_title or not record_title:
        return False
    ratio = SequenceMatcher(
        None, ocr_title.casefold(), record_title.casefold()
    ).ratio()
    return ratio < _TITLE_AGREEMENT


def doi_metadata(doi: str | None) -> ArticleMeta | None:
    """Look up the bibliographic record for ``doi``, or say there is none.

    Bibliographic data is worth a request and not worth a parse: a document
    that took minutes of the single GPU lands with the fields the PDF itself
    carried when the lookup cannot be made, and keeps its DOI for a later pass
    to fill the rest in.
    """
    if doi is None:
        return None
    try:
        meta = fetch_metadata_from_doi(doi)
    except (httpx.HTTPError, ValueError) as exc:
        # %r, not %s: a timeout stringifies to nothing at all, so the class
        # name is the whole diagnosis.
        _log.warning(
            "could not read the bibliographic record for DOI %s: %r", doi, exc
        )
        return None
    if meta is None:
        _log.info("no bibliographic record is registered for DOI %s", doi)
    return meta


def describe(exc: BaseException) -> str:
    """Render an exception and the chain of causes under it as one line.

    manuscribe's boundary errors name the stage that failed and not the
    fault: an ``OcrUnavailableError`` carries the server URL, and the httpx
    error that produced it — a timeout, a refused connection, a 500 — hangs
    off ``__cause__``. Several of those stringify to nothing at all
    (``httpx.ReadTimeout``), so the class name is the only diagnosis there
    is and has to be printed beside the message.
    """
    parts = []
    cause: BaseException | None = exc
    while cause is not None:
        text = str(cause)
        name = type(cause).__name__
        parts.append(f"{name}: {text}" if text else name)
        cause = cause.__cause__
    return " <- caused by ".join(parts)


def warn_if_reclaimed(held: bool, job_id: int) -> None:
    """Report a transition the lease fence turned away.

    A job reclaimed mid-parse belongs to the worker that took it next, whose
    outcome this one must not overwrite. The write is refused rather than
    applied, so this line is the only trace of the work that was dropped.
    """
    if not held:
        _log.warning(
            "PDF job %d was reclaimed mid-parse and belongs to another "
            "worker now; this worker's outcome for it was dropped",
            job_id,
        )


def _fail_and_clear_crops(
    job_id: int, pdf_sha256: str, error: str, attempt: int, asset_dir: Path
) -> bool:
    """Fail a job for good and remove the figure crops its last attempt wrote.

    Nothing else ever clears ``asset_dir / pdf_sha256`` once a document's
    last parse attempt is also its terminal failure: only a further attempt
    at the same hash empties the directory again, via ``asset_sink``, and a
    job failed for good gets no further attempt. The crops are removed only
    when ``fail_pdf_job`` reports its write actually landed — ``False``
    means the lease was reclaimed mid-parse (see ``warn_if_reclaimed``), so
    whatever the worker that took it over writes into that directory next is
    not this call's to touch.

    :return: What ``fail_pdf_job`` returned, unchanged, so callers can still
        feed it to ``warn_if_reclaimed``.
    """
    held = fail_pdf_job(job_id, error, attempt)
    if held:
        shutil.rmtree(asset_dir / pdf_sha256, ignore_errors=True)
    return held


def handle_parse_error(
    ocr: OcrModel,
    job_id: int,
    pdf_sha256: str,
    attempts: int,
    exc: ManuscribeError,
    asset_dir: Path,
) -> bool:
    """Fail or requeue a job according to what the parse raised.

    :param attempts: Tries the lease has counted, this one included, which is
        also the lease's epoch every transition below is fenced on.
    :param asset_dir: Root the job's figure crops are written under, to clear
        them should this end in one of the terminal failures below.
    :return: Whether the job is settled; ``False`` means it went back.
    """
    error = str(exc.__cause__ or exc)
    if isinstance(exc, PdfInputError):
        # Permanent: the same bad bytes fail the same way every time, and a
        # retry only re-burns the GPU on them.
        warn_if_reclaimed(
            _fail_and_clear_crops(
                job_id, pdf_sha256, error, attempts, asset_dir
            ),
            job_id,
        )
        return True
    if isinstance(exc, OcrUnavailableError):
        # manuscribe reports an outage and a page that outlived the
        # per-request budget as the same error, and only the cause tells them
        # apart. An outage usually ends on its own, so it is retried past
        # _MAX_RETRY_ATTEMPTS, under the much larger cap below instead; a
        # page that never finishes generating does not, and the next lease
        # re-parses the document only to wait out the same budget on the same
        # page, so it belongs with the capped retries below. Only
        # ``ReadTimeout`` means that: ``ConnectTimeout``, ``WriteTimeout`` and
        # ``PoolTimeout`` are also ``TimeoutException`` subclasses but mean
        # the host was unreachable, which is an outage.
        if not isinstance(exc.__cause__, httpx.ReadTimeout):
            if attempts >= _MAX_OUTAGE_RETRY_ATTEMPTS:
                # Still unreachable after riding out far more than a routine
                # restart: a standing outage, not a blip, so it stops cycling
                # silently and becomes a failure a manager can see.
                warn_if_reclaimed(
                    _fail_and_clear_crops(
                        job_id,
                        pdf_sha256,
                        _OCR_OUTAGE_ERROR,
                        attempts,
                        asset_dir,
                    ),
                    job_id,
                )
                return True
            if attempts > 1:
                # A restarted vLLM leaves the pooled sockets dead and the
                # cached context window stale. A reconnect that fails in turn
                # leaves the bundle intact, and the server being down is what
                # is already being retried.
                with contextlib.suppress(OcrUnavailableError):
                    ocr.reconnect()
            warn_if_reclaimed(requeue_pdf_job(job_id, attempts), job_id)
            return False
        error = _OCR_TIMEOUT_ERROR
    # A timed-out page, an OcrResponseError, or anything else manuscribe
    # raises at its boundary: retried, but capped, so a real defect surfaces
    # as a failed job instead of looping.
    if attempts >= _MAX_RETRY_ATTEMPTS:
        warn_if_reclaimed(
            _fail_and_clear_crops(
                job_id, pdf_sha256, error, attempts, asset_dir
            ),
            job_id,
        )
        return True
    warn_if_reclaimed(requeue_pdf_job(job_id, attempts), job_id)
    return False


def asset_sink(asset_dir: Path, pdf_sha256: str) -> ImageSink:
    """Return the sink manuscribe writes each figure crop through.

    Crops go to a directory of their own named after the hash the job is
    keyed on, and the ``<img src>`` manuscribe substitutes is the path that
    serves them back. Writing the bytes out instead of accepting manuscribe's
    inline base64 keeps ``Reference.body`` — stored once, shipped on every
    annotation fetch — free of megabytes of uncacheable payload.

    The directory is emptied first: the counter restarts at one per document,
    so a re-parse that yields fewer figures than the attempt before it would
    otherwise leave that attempt's surplus crops behind, unreferenced and
    unreachable.
    """
    document_dir = asset_dir / pdf_sha256
    shutil.rmtree(document_dir, ignore_errors=True)
    document_dir.mkdir(parents=True)
    count = 0

    def encode(image_bytes: bytes, mime: str) -> str:
        nonlocal count
        count += 1
        name = f"{count:03d}.png"
        (document_dir / name).write_bytes(image_bytes)
        return f"{_ASSET_URL_PREFIX}/{pdf_sha256}/{name}"

    return encode


def run_once(ocr: OcrModel, asset_dir: Path) -> bool:
    """Lease one job, parse it, and record the outcome.

    The lease, the reference and the completion each commit on their own so
    that nothing holds SQLite's single write lock across the parse: a
    transaction open for the minutes a document takes would make every
    annotation save the API is serving burn its busy timeout and fail.

    :param asset_dir: Root the job's figure crops are written under.
    :return: Whether to look for the next job at once. ``False`` means the
        queue was empty or the job went back, and the caller should wait.
    """
    job = lease_next_pdf_job()
    if job is None:
        return False
    job_id = persisted_id(job.job_id)
    # Derived here rather than read off the job: the row's ``source_path``
    # records where the upload was staged and is never rewritten, so a job
    # enqueued before the staging directory moved still points into the old
    # one. The name is the hash the job is keyed on, so the current directory
    # is all that is needed to find the file.
    source = PDF_STAGING_DIR / f"{job.pdf_sha256}.pdf"
    if not source.is_file():
        _log.warning("PDF job %d has no staged file at %s", job_id, source)
        warn_if_reclaimed(
            _fail_and_clear_crops(
                job_id,
                job.pdf_sha256,
                _MISSING_PDF_ERROR,
                job.attempts,
                asset_dir,
            ),
            job_id,
        )
        return True
    started = time.monotonic()
    try:

        def on_page_done(pages_done: int, pages_total: int) -> None:
            # Best-effort telemetry, called from manuscribe's OCR worker
            # threads: a write that fails or races must not propagate into
            # the pool and abort an otherwise-healthy parse.
            try:
                update_pdf_job_progress(
                    job_id, job.attempts, pages_done, pages_total
                )
            except Exception:
                _log.exception(
                    "PDF job %d: could not record progress (%d/%d)",
                    job_id,
                    pages_done,
                    pages_total,
                )

        doc = lightonocr_pdf_to_document(
            source,
            ocr=ocr,
            encode_image=asset_sink(asset_dir, job.pdf_sha256),
            on_page_done=on_page_done,
        )
        reference_id = store_reference(
            reference_from(doc, doi_metadata(doc.doi))
        )
        if not complete_pdf_job(job_id, reference_id, job.attempts):
            _log.warning(
                "PDF job %d was reclaimed mid-parse; another worker owns it "
                "now, so the article parsed here (reference %d) was left out "
                "of every queue",
                job_id,
                reference_id,
            )
    except ManuscribeError as exc:
        settled = handle_parse_error(
            ocr, job_id, job.pdf_sha256, job.attempts, exc, asset_dir
        )
        # Logged after the disposition, not before it: a job the OCR server
        # was merely unreachable for goes back to the queue and is tried
        # again in seconds, which reads nothing like the same line on a job
        # nothing will retry.
        _log.warning(
            "PDF job %d could not be parsed after %.0fs (%s): %s",
            job_id,
            time.monotonic() - started,
            "not retried" if settled else "back in the queue",
            describe(exc),
        )
        return settled
    except Exception as exc:
        # A defect on this side is not fixed by retrying, and letting it out
        # would wedge the queue behind a worker that restarts straight back
        # into the same document.
        _log.exception("PDF job %d could not be stored", job_id)
        warn_if_reclaimed(
            _fail_and_clear_crops(
                job_id, job.pdf_sha256, str(exc), job.attempts, asset_dir
            ),
            job_id,
        )
    return True


def run_forever(ocr: OcrModel, asset_dir: Path) -> None:
    """Drain the queue, one document at a time.

    One at a time deliberately: manuscribe already fans a document's pages
    across concurrent requests to the single card, as many at once as
    ``MANUSCRIBE_OCR_CONCURRENCY`` allows, so a second document in flight
    would only multiply the load on it.
    """
    while True:
        if not run_once(ocr, asset_dir):
            time.sleep(_IDLE_SECONDS)


def _clear_reclaimed_crops(pdf_sha256s: list[str], asset_dir: Path) -> None:
    """Remove the figure crops of every document the start-up reclaim failed.

    An outstanding lease at start-up is by construction held by nobody (see
    ``D3TextDB.reclaim_leases``), so unlike the per-job terminal-failure
    path, there is no other worker's in-progress write here to race against.
    """
    for pdf_sha256 in pdf_sha256s:
        shutil.rmtree(asset_dir / pdf_sha256, ignore_errors=True)


def main() -> None:
    """Start the worker, or say why it cannot start."""
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    if VLLM_URL is None:
        raise SystemExit(
            "The PDF ingest worker has no OCR server: set vllm_url in the "
            "[pdf_import] table of config.toml."
        )
    # One GPU means one worker, so a lease outstanding while this one is
    # starting is held by nobody: the process that took it is gone and
    # nothing else will ever release it. Reclaiming before the loop starts
    # returns a document a restart interrupted without waiting a poll.
    failed_shas, requeued = reclaim_leases(_MAX_LEASE_ATTEMPTS, _RECLAIM_ERROR)
    if requeued:
        _log.info(
            "Requeued %d PDF job(s) left leased by a dead worker", requeued
        )
    if failed_shas:
        _clear_reclaimed_crops(failed_shas, PDF_ASSET_DIR)
        _log.warning(
            "Failed %d PDF job(s) that took %d leases without a parse ever "
            "finishing",
            len(failed_shas),
            _MAX_LEASE_ATTEMPTS,
        )
    ocr = load_ocr_model(base_url=VLLM_URL)
    try:
        run_forever(ocr, PDF_ASSET_DIR)
    finally:
        ocr.close()


if __name__ == "__main__":
    main()
