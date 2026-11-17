"""The background process that drains the PDF ingest queue.

A process of its own rather than a task in the API's lifespan: the API runs
under gunicorn with two workers, so a lifespan task would start twice and both
copies would contend for the one GPU.
"""

import contextlib
import logging
import shutil
import time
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

from ahbackend.config import PDF_ASSET_DIR, PDF_STAGING_DIR, VLLM_URL
from ahbackend.db.operations import (
    complete_pdf_job,
    fail_pdf_job,
    lease_next_pdf_job,
    reclaim_leases,
    requeue_pdf_job,
    store_reference,
)
from ahbackend.utils import persisted_id

_log = logging.getLogger(__name__)

# How long to wait before looking at the queue again, whether it was empty or
# the job that was leased went back.
_IDLE_SECONDS = 5.0

# A garbled response, or a page the OCR server never finished, is usually
# transient, but may be a genuine defect; the cap turns the second kind into a
# failed job a manager can see instead of a loop that re-burns the GPU forever.
_MAX_RETRY_ATTEMPTS = 2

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


def reference_from(doc: ParsedDocument) -> Reference:
    """Map a parsed PDF onto the row the annotation queue reads.

    A PDF carries no journal, volume, pages or year and the columns are not
    nullable, so they are stored empty: an article recovered from a PDF must
    not display bibliographic data it never had. Filling them from the DOI is
    a separate piece of work.
    """
    abstract, body = split_document(doc.html)
    return Reference(
        doi=doc.doi,
        authors=doc.byline,
        title=doc.title,
        journal="",
        volume="",
        pages="",
        year=0,
        abstract=abstract,
        body=body,
        body_format=BodyFormat.html,
    )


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


def handle_parse_error(
    ocr: OcrModel, job_id: int, attempts: int, exc: ManuscribeError
) -> bool:
    """Fail or requeue a job according to what the parse raised.

    :param attempts: Tries the lease has counted, this one included, which is
        also the lease's epoch every transition below is fenced on.
    :return: Whether the job is settled; ``False`` means it went back.
    """
    error = str(exc.__cause__ or exc)
    if isinstance(exc, PdfInputError):
        # Permanent: the same bad bytes fail the same way every time, and a
        # retry only re-burns the GPU on them.
        warn_if_reclaimed(fail_pdf_job(job_id, error, attempts), job_id)
        return True
    if isinstance(exc, OcrUnavailableError):
        # manuscribe reports an outage and a page that outlived the
        # per-request budget as the same error, and only the cause tells them
        # apart. An outage ends on its own, so it is retried without a cap; a
        # page that never finishes generating does not, and the next lease
        # re-parses the document only to wait out the same budget on the same
        # page, so it belongs with the capped retries below.
        if not isinstance(exc.__cause__, httpx.TimeoutException):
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
        warn_if_reclaimed(fail_pdf_job(job_id, error, attempts), job_id)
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
            fail_pdf_job(job_id, _MISSING_PDF_ERROR, job.attempts), job_id
        )
        return True
    try:
        doc = lightonocr_pdf_to_document(
            source,
            ocr=ocr,
            encode_image=asset_sink(asset_dir, job.pdf_sha256),
        )
        reference_id = store_reference(reference_from(doc))
        if not complete_pdf_job(job_id, reference_id, job.attempts):
            _log.warning(
                "PDF job %d was reclaimed mid-parse; another worker owns it "
                "now, so the article parsed here (reference %d) was left out "
                "of every queue",
                job_id,
                reference_id,
            )
    except ManuscribeError as exc:
        _log.warning("PDF job %d could not be parsed: %s", job_id, exc)
        return handle_parse_error(ocr, job_id, job.attempts, exc)
    except Exception as exc:
        # A defect on this side is not fixed by retrying, and letting it out
        # would wedge the queue behind a worker that restarts straight back
        # into the same document.
        _log.exception("PDF job %d could not be stored", job_id)
        warn_if_reclaimed(fail_pdf_job(job_id, str(exc), job.attempts), job_id)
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
    failed, requeued = reclaim_leases(_MAX_LEASE_ATTEMPTS, _RECLAIM_ERROR)
    if requeued:
        _log.info(
            "Requeued %d PDF job(s) left leased by a dead worker", requeued
        )
    if failed:
        _log.warning(
            "Failed %d PDF job(s) that took %d leases without a parse ever "
            "finishing",
            failed,
            _MAX_LEASE_ATTEMPTS,
        )
    ocr = load_ocr_model(base_url=VLLM_URL)
    try:
        run_forever(ocr, PDF_ASSET_DIR)
    finally:
        ocr.close()


if __name__ == "__main__":
    main()
