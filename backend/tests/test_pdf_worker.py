"""The PDF ingest worker's loop, with the OCR seam faked.

No vLLM is ever contacted: every test replaces
``lightonocr_pdf_to_document`` in the worker's own namespace with a callable
that returns a parsed document or raises one of manuscribe's typed errors.
Shared ``db``/``make_project`` fixtures live in ``conftest.py``.
"""

import logging
import pathlib
import tempfile

import httpx
import pytest
from d3textdb import D3TextDB
from d3textdb.schema import BodyFormat, PdfIngestStatus, Reference
from manuscribe import (
    OcrResponseError,
    OcrUnavailableError,
    ParsedDocument,
    PdfInputError,
)
from manuscribe.pipeline import OcrModel
from manuscribe.pipeline.assemble import _abstract_section, _document_shell
from manuscribe.pipeline.model import _resolve_ocr_concurrency
from sqlalchemy import text
from sqlmodel import Session
from xmlparser import ArticleMeta

import ahbackend.db.operations as operations_module
import ahbackend.db.queries as queries_module
from ahbackend import pdf_worker
from ahbackend.db import operations, queries

_SHA = "sha-of-the-pdf"
_ABSTRACT = "<p>We show that the enzyme is present.</p>"
_METADATA = (
    "<details class='metadata'>\n<summary>Metadata</summary>\n</details>"
)
_BODY = "<h2>Methods</h2>\n<p>We looked for the enzyme.</p>"

# Somewhere for the figure crops to go; a faked parse never writes any, but
# the worker still prepares the document's directory before it runs.
_ASSETS = pathlib.Path(tempfile.mkdtemp())


def _document(
    abstract: str = _ABSTRACT, metadata: str = "", doi: str | None = "10.1/xyz"
) -> ParsedDocument:
    """A ``ParsedDocument`` assembled by manuscribe's own shell helpers.

    Deliberately manuscribe's private helpers and not
    :data:`pdf_worker._ABSTRACT_OPEN`: the split markers *are* a coupling to
    manuscribe's markup, so a fixture spelled from the worker's own constants
    agrees with the worker by construction and could never catch that markup
    drifting. Sourcing the shell here makes a version bump redden this file.
    If upstream renames either helper the import fails at collection — a loud
    failure naming the symbol, which is the point.
    """
    html = _document_shell(
        title_html="A parsed article",
        title_text="A parsed article",
        byline_html="Jane Doe1",
        abstract=_abstract_section([abstract] if abstract else []),
        metadata=metadata,
        body=_BODY,
    )
    return ParsedDocument(
        html=html, title="A parsed article", byline="Jane Doe1", doi=doi
    )


def _ocr_unavailable(cause: Exception) -> OcrUnavailableError:
    """manuscribe's one error for an outage and a timed-out page alike.

    Only the cause it preserves tells the two apart, and it is what the
    worker classifies on, so a fixture raised without one exercises neither.
    """
    exc = OcrUnavailableError("OCR request failed")
    exc.__cause__ = cause
    return exc


class _FakeOcr(OcrModel):
    """A connection bundle that contacts nothing, counting pool rebuilds.

    A real ``OcrModel`` because ``ahbackend`` is beartyped at runtime; its
    client is never used, since every parse is faked. ``failing`` makes
    :meth:`reconnect` raise as the real one does while the server is down.
    """

    def __init__(self, failing: bool = False) -> None:
        super().__init__(
            client=httpx.Client(),
            base_url="http://ocr.invalid/v1",
            model="fake",
        )
        self.reconnects = 0
        self.failing = failing

    def reconnect(self) -> OcrModel:
        self.reconnects += 1
        if self.failing:
            raise OcrUnavailableError("still unreachable")
        return self


@pytest.fixture()
def staging(tmp_path, monkeypatch):
    """The staging directory the worker derives each job's path from."""
    monkeypatch.setattr(pdf_worker, "PDF_STAGING_DIR", tmp_path)
    (tmp_path / f"{_SHA}.pdf").write_bytes(b"%PDF-1.7\n")
    return tmp_path


@pytest.fixture()
def queued(db, make_project, staging):
    """A project with one pending job, and the project's id.

    The row's ``source_path`` deliberately points somewhere else: what the
    worker opens is the staged file named after the job's hash.
    """
    project_id = make_project()
    operations.enqueue_pdf_job(_SHA, "/staged/a.pdf", project_id)
    return project_id


def _run(monkeypatch, ocr, outcome) -> bool:
    """One pass of the loop, with the parse replaced by ``outcome``."""

    def _parse(pdf_path, *, ocr=None, encode_image=None, on_page_done=None):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(pdf_worker, "lightonocr_pdf_to_document", _parse)
    return pdf_worker.run_once(ocr, _ASSETS)


def _job(project_id: int):
    return queries.list_pdf_jobs_for_project(project_id)[0][0]


def _start_up() -> tuple[list[str], int]:
    """The reclaim ``main`` runs before it enters the loop."""
    return operations.reclaim_leases(
        pdf_worker._MAX_LEASE_ATTEMPTS, pdf_worker._RECLAIM_ERROR
    )


def _stored(db, project_id: int) -> Reference:
    job = _job(project_id)
    assert job.reference_id is not None
    with Session(db.engine) as session:
        ref = session.get(Reference, job.reference_id)
    assert ref is not None
    return ref


def test_normalize_byline_strips_affiliation_marks_and_reorders_names():
    """Regression for a queue key reading "Nianyang Wu1 et al.".

    manuscribe's raw byline glues affiliation-superscript digits (and a
    corresponding-author ``*``) onto "GivenName LastName" entries; the queue
    key needs "LastName, GivenName" with nothing else attached.
    """
    byline = (
        "Nianyang Wu1; \n  Dongqin Jian1; \n  Min Xiang1; \n  Min Chen2; \n  "
        "Xiaozhong Lan3; \n  Zhihua Liao  1; \n  Xiaoqiang Liu  1*"
    )
    assert pdf_worker._normalize_byline(byline) == (
        "Wu, Nianyang; Jian, Dongqin; Xiang, Min; Chen, Min; Lan, Xiaozhong; "
        "Liao, Zhihua; Liu, Xiaoqiang"
    )


def test_normalize_byline_handles_comma_and_and_separated_names():
    """Regression for a queue key reading "Jin-Young Lee1 2020".

    A byline separated by ", " rather than ";" carries multi-affiliation
    markers as a comma-joined digit list with no space ("Park1,2"), which
    must not be mistaken for the name separator, and ends with "and" before
    the last author instead of a comma.
    """
    byline = (
        "Jin-Young Lee1, Sung-Hyun Park1,2, So-Hyung Oh1,2, Kil Koang Kwon1, "
        "Soo-Jin Yeom1,3* and Seung-Goo Lee1,2*"
    )
    assert pdf_worker._normalize_byline(byline) == (
        "Lee, Jin-Young; Park, Sung-Hyun; Oh, So-Hyung; Kwon, Kil Koang; "
        "Yeom, Soo-Jin; Lee, Seung-Goo"
    )


class TestAParsedDocument:
    def test_the_abstract_is_stored_apart_from_the_body(
        self, queued, db, monkeypatch
    ):
        """Offsets are scoped per field, so the two cannot share a string."""
        _run(monkeypatch, _FakeOcr(), _document())

        ref = _stored(db, queued)
        assert ref.abstract == _ABSTRACT
        assert ref.body is not None
        assert _ABSTRACT not in ref.body
        assert _BODY in ref.body

    def test_the_metadata_panel_stays_with_the_body(
        self, queued, db, monkeypatch
    ):
        _run(monkeypatch, _FakeOcr(), _document(metadata=_METADATA))

        ref = _stored(db, queued)
        assert ref.abstract == _ABSTRACT
        assert ref.body is not None
        assert _METADATA in ref.body

    def test_a_document_with_no_abstract_stores_none(
        self, queued, db, monkeypatch
    ):
        _run(monkeypatch, _FakeOcr(), _document(abstract=""))

        ref = _stored(db, queued)
        assert ref.abstract is None
        assert ref.body is not None
        assert _BODY in ref.body

    def test_the_body_is_stored_as_html_not_jats(self, queued, db, monkeypatch):
        """A body marked JATS is fed to the XSL and renders as nothing."""
        _run(monkeypatch, _FakeOcr(), _document())

        assert _stored(db, queued).body_format is BodyFormat.html

    def test_bibliographic_fields_a_pdf_lacks_are_left_empty(
        self, queued, db, monkeypatch
    ):
        """A PDF has no journal, volume, pages or year to report."""
        _run(monkeypatch, _FakeOcr(), _document())

        ref = _stored(db, queued)
        assert (ref.journal, ref.volume, ref.pages, ref.year) == ("", "", "", 0)
        # The raw byline's affiliation digit is stripped and the name
        # reshaped into cse_citation's "LastName, GivenName" form.
        assert ref.authors == "Doe, Jane"
        assert ref.title == "A parsed article"
        assert ref.doi == "10.1/xyz"

    def test_the_doi_fills_the_fields_the_pdf_lacks(
        self, queued, db, monkeypatch
    ):
        """The lookup the loop makes reaches the stored row.

        The mapping itself, and the record that is refused because it
        describes another article, are covered in ``test_doi_metadata.py``.
        """
        monkeypatch.setattr(
            pdf_worker,
            "fetch_metadata_from_doi",
            lambda doi: ArticleMeta(
                title="A parsed article",
                authors="Roe, R.",
                journal="Journal of Parsing",
                volume="7",
                pages="1-9",
                year=2019,
            ),
        )

        _run(monkeypatch, _FakeOcr(), _document())

        ref = _stored(db, queued)
        assert (ref.journal, ref.volume, ref.pages, ref.year) == (
            "Journal of Parsing",
            "7",
            "1-9",
            2019,
        )
        # The registered byline, not the one the parse read off the page.
        assert ref.authors == "Roe, R."

    def test_the_article_joins_the_project_queue(self, queued, db, monkeypatch):
        assert _run(monkeypatch, _FakeOcr(), _document())

        job = _job(queued)
        assert job.status is PdfIngestStatus.done
        assert [r.reference_id for r in db.list_project_references(queued)] == [
            job.reference_id
        ]

    def test_page_progress_is_recorded_as_the_parse_reports_it(
        self, queued, monkeypatch
    ):
        def _parse(pdf_path, *, ocr=None, encode_image=None, on_page_done=None):
            on_page_done(1, 3)
            on_page_done(2, 3)
            on_page_done(3, 3)
            return _document()

        monkeypatch.setattr(pdf_worker, "lightonocr_pdf_to_document", _parse)
        assert pdf_worker.run_once(_FakeOcr(), _ASSETS)

        job = _job(queued)
        assert (job.pages_done, job.pages_total) == (3, 3)

    def test_a_progress_write_that_fails_does_not_abort_the_parse(
        self, queued, monkeypatch
    ):
        """The callback is best-effort telemetry, not part of the parse."""

        def _parse(pdf_path, *, ocr=None, encode_image=None, on_page_done=None):
            on_page_done(1, 1)
            return _document()

        def _broken_update(job_id, attempt, pages_done, pages_total):
            raise RuntimeError("db is unavailable")

        monkeypatch.setattr(pdf_worker, "lightonocr_pdf_to_document", _parse)
        monkeypatch.setattr(
            pdf_worker, "update_pdf_job_progress", _broken_update
        )
        assert pdf_worker.run_once(_FakeOcr(), _ASSETS)

        assert _job(queued).status is PdfIngestStatus.done


class TestRetryClassification:
    def test_a_corrupt_pdf_fails_without_a_retry(self, queued, monkeypatch):
        """Retrying bad bytes just re-burns the GPU on the same failure."""
        assert _run(monkeypatch, _FakeOcr(), PdfInputError("not a PDF"))

        job = _job(queued)
        assert job.status is PdfIngestStatus.failed
        assert job.attempts == 1

    def test_a_garbled_response_is_retried_then_failed(
        self, queued, monkeypatch
    ):
        ocr = _FakeOcr()
        assert not _run(monkeypatch, ocr, OcrResponseError("garbled"))
        assert _job(queued).status is PdfIngestStatus.pending

        assert _run(monkeypatch, ocr, OcrResponseError("garbled"))
        job = _job(queued)
        assert job.status is PdfIngestStatus.failed
        assert job.attempts == 2

    def test_an_unreachable_server_is_retried_without_a_cap(
        self, queued, monkeypatch
    ):
        """The document is fine; only the server is not."""
        ocr = _FakeOcr()
        down = _ocr_unavailable(httpx.ConnectError("refused"))
        for _ in range(4):
            assert not _run(monkeypatch, ocr, down)

        job = _job(queued)
        assert job.status is PdfIngestStatus.pending
        assert job.attempts == 4

    def test_a_standing_outage_eventually_fails_the_job(
        self, queued, monkeypatch
    ):
        """A blip retries silently; an outage that outlasts the cap does not.

        The real cap is large by design (an outage should ride out an
        ordinary restart), so it is lowered here to keep the test fast.
        """
        monkeypatch.setattr(pdf_worker, "_MAX_OUTAGE_RETRY_ATTEMPTS", 3)
        ocr = _FakeOcr()
        down = _ocr_unavailable(httpx.ConnectError("refused"))
        for _ in range(2):
            assert not _run(monkeypatch, ocr, down)
        assert _job(queued).status is PdfIngestStatus.pending

        assert _run(monkeypatch, ocr, down)
        job = _job(queued)
        assert job.status is PdfIngestStatus.failed
        assert job.attempts == 3
        assert job.error == pdf_worker._OCR_OUTAGE_ERROR

    def test_a_page_that_times_out_is_retried_then_failed(
        self, queued, monkeypatch
    ):
        """An outage ends; a page that never finishes generating does not.

        Every lease re-parses the document, reaches the same page and spends
        the same budget waiting on it, so retrying it without a cap burns the
        GPU forever.
        """
        ocr = _FakeOcr()
        timed_out = _ocr_unavailable(httpx.ReadTimeout("read timed out"))
        assert not _run(monkeypatch, ocr, timed_out)
        assert _job(queued).status is PdfIngestStatus.pending

        assert _run(monkeypatch, ocr, timed_out)
        job = _job(queued)
        assert job.status is PdfIngestStatus.failed
        assert job.attempts == 2
        # The timeout's own message is empty, so the job would otherwise
        # reach the import page with no reason on it at all.
        assert job.error == pdf_worker._OCR_TIMEOUT_ERROR

    def test_only_a_read_timeout_is_capped_not_a_connect_timeout(
        self, db, make_project, staging, monkeypatch
    ):
        """``ConnectTimeout`` means the host is unreachable, not a page stuck
        mid-read: it is a ``TimeoutException`` subclass like ``ReadTimeout``,
        but only ``ReadTimeout`` means a page outlived its budget.

        The read timeout's job is run to its terminal ``failed`` state first
        so it leaves the pending pool, then the connect timeout's job is the
        only one ``lease_next_pdf_job`` can pick (it claims the oldest
        pending job, and a job this loop keeps requeuing without a cap would
        otherwise starve any job enqueued after it). A fix that only touched
        one side of the classification — capping neither, or capping both —
        fails one of the two blocks below.
        """
        read_project = make_project()
        operations.enqueue_pdf_job(_SHA, "/staged/a.pdf", read_project)
        ocr = _FakeOcr()
        read_timeout = _ocr_unavailable(httpx.ReadTimeout("read timed out"))
        assert not _run(monkeypatch, ocr, read_timeout)
        assert _run(monkeypatch, ocr, read_timeout)
        read_job = _job(read_project)
        assert read_job.status is PdfIngestStatus.failed
        assert read_job.attempts == 2
        assert read_job.error == pdf_worker._OCR_TIMEOUT_ERROR

        connect_sha = "sha-of-a-second-pdf"
        (staging / f"{connect_sha}.pdf").write_bytes(b"%PDF-1.7\n")
        connect_project = make_project()
        operations.enqueue_pdf_job(
            connect_sha, "/staged/b.pdf", connect_project
        )
        connect_timeout = _ocr_unavailable(httpx.ConnectTimeout("timed out"))
        for _ in range(4):
            assert not _run(monkeypatch, ocr, connect_timeout)
        connect_job = _job(connect_project)
        assert connect_job.status is PdfIngestStatus.pending
        assert connect_job.attempts == 4
        assert connect_job.error != pdf_worker._OCR_TIMEOUT_ERROR

    def test_a_persistent_outage_rebuilds_the_connection_pool(
        self, queued, monkeypatch
    ):
        """A restarted vLLM leaves the pooled sockets dead."""
        ocr = _FakeOcr()
        _run(monkeypatch, ocr, OcrUnavailableError("down"))
        assert ocr.reconnects == 0

        _run(monkeypatch, ocr, OcrUnavailableError("down"))
        assert ocr.reconnects == 1

    def test_a_reconnect_that_fails_leaves_the_job_queued(
        self, queued, monkeypatch
    ):
        """The server being down is already what is being retried."""
        ocr = _FakeOcr(failing=True)
        _run(monkeypatch, ocr, OcrUnavailableError("down"))
        assert not _run(monkeypatch, ocr, OcrUnavailableError("down"))

        assert ocr.reconnects == 1
        assert _job(queued).status is PdfIngestStatus.pending

    def test_the_log_names_the_fault_and_the_disposition(
        self, queued, monkeypatch, caplog
    ):
        """A blank-stringing cause is the whole reason the class is logged."""
        exc = OcrUnavailableError("OCR request to http://ocr:8000/v1 failed")
        exc.__cause__ = httpx.ReadTimeout("")

        with caplog.at_level(logging.WARNING):
            assert not _run(monkeypatch, _FakeOcr(), exc)

        assert "back in the queue" in caplog.text
        assert "ReadTimeout" in caplog.text

    def test_the_job_records_the_original_cause(self, queued, monkeypatch):
        """The typed error names the stage; its cause names the fault."""
        exc = PdfInputError("could not render the PDF")
        exc.__cause__ = ValueError("page 3 has no content stream")

        _run(monkeypatch, _FakeOcr(), exc)

        assert _job(queued).error == "page 3 has no content stream"

    def test_a_document_that_will_not_map_fails_the_job(
        self, queued, monkeypatch
    ):
        """A defect here must not wedge the queue behind a restart loop."""
        broken = ParsedDocument(
            html="<p>no shell at all</p>", title="t", byline="b", doi=None
        )

        assert _run(monkeypatch, _FakeOcr(), broken)
        assert _job(queued).status is PdfIngestStatus.failed

    def test_an_empty_queue_asks_the_caller_to_wait(self, db, monkeypatch):
        assert not _run(monkeypatch, _FakeOcr(), _document())


class TestCropCleanupOnTerminalFailure:
    """Nothing else ever clears a document's figure-crop directory once its
    last parse attempt is also the one that fails it for good."""

    def test_reaching_the_retry_cap_removes_the_crop_directory(
        self, queued, monkeypatch, tmp_path
    ):
        asset_dir = tmp_path / "assets"
        crop_dir = asset_dir / _SHA
        crop_dir.mkdir(parents=True)
        (crop_dir / "001.png").write_bytes(b"a crop from a failed attempt")

        def _parse(pdf_path, *, ocr=None, encode_image=None, on_page_done=None):
            raise OcrResponseError("garbled")

        monkeypatch.setattr(pdf_worker, "lightonocr_pdf_to_document", _parse)
        ocr = _FakeOcr()
        pdf_worker.run_once(ocr, asset_dir)
        assert pdf_worker.run_once(ocr, asset_dir)

        assert _job(queued).status is PdfIngestStatus.failed
        assert not crop_dir.exists()

    def test_a_job_still_under_the_cap_keeps_its_crop_directory(
        self, queued, monkeypatch, tmp_path
    ):
        """Pinned against over-deleting: a requeued job is retried, not done,
        and its crops are cleared by the next attempt's own asset_sink call,
        not by this fix."""
        asset_dir = tmp_path / "assets"
        crop_dir = asset_dir / _SHA
        crop_dir.mkdir(parents=True)
        (crop_dir / "001.png").write_bytes(b"a crop from a failed attempt")

        def _parse(pdf_path, *, ocr=None, encode_image=None, on_page_done=None):
            raise OcrResponseError("garbled")

        monkeypatch.setattr(pdf_worker, "lightonocr_pdf_to_document", _parse)
        assert not pdf_worker.run_once(_FakeOcr(), asset_dir)

        assert _job(queued).status is PdfIngestStatus.pending
        assert crop_dir.exists()


def test_a_lease_lost_mid_parse_keeps_the_article_out_of_the_queue(
    queued, db, monkeypatch, caplog
):
    """A reclaim mid-parse hands the job on; this parse must not also land.

    Linking it too would leave the project queue holding the same article
    twice, once per worker that parsed the PDF.
    """

    def _parse(pdf_path, *, ocr=None, encode_image=None, on_page_done=None):
        stale = _job(queued)
        operations.requeue_pdf_job(stale.job_id, stale.attempts)
        operations.lease_next_pdf_job()
        return _document()

    monkeypatch.setattr(pdf_worker, "lightonocr_pdf_to_document", _parse)
    with caplog.at_level(logging.WARNING):
        assert pdf_worker.run_once(_FakeOcr(), _ASSETS)

    job = _job(queued)
    assert job.status is PdfIngestStatus.leased
    assert job.reference_id is None
    assert db.list_project_references(queued) == []
    assert "reclaimed mid-parse" in caplog.text


class TestAMovedStagingDirectory:
    """The worker reads the configuration, not the path the row remembers.

    ``enqueue_pdf_job`` writes ``source_path`` once and never rewrites it, so
    every job enqueued before the directory moved would otherwise send the
    worker to a file that is not there.
    """

    def test_a_job_enqueued_before_the_move_is_still_parsed(
        self, db, make_project, tmp_path, monkeypatch
    ):
        project_id = make_project()
        operations.enqueue_pdf_job(
            _SHA, str(tmp_path / "old" / f"{_SHA}.pdf"), project_id
        )
        moved = tmp_path / "new"
        moved.mkdir()
        (moved / f"{_SHA}.pdf").write_bytes(b"%PDF-1.7\n")
        monkeypatch.setattr(pdf_worker, "PDF_STAGING_DIR", moved)

        def _parse(pdf_path, *, ocr=None, encode_image=None, on_page_done=None):
            # Reading it is the point: a path that merely looks right but
            # names no file would pass an equality check.
            assert pathlib.Path(pdf_path).read_bytes()
            return _document()

        monkeypatch.setattr(pdf_worker, "lightonocr_pdf_to_document", _parse)
        assert pdf_worker.run_once(_FakeOcr(), _ASSETS)
        assert _job(project_id).status is PdfIngestStatus.done

    def test_a_job_whose_file_is_gone_fails_with_an_instruction(
        self, queued, staging, monkeypatch, caplog
    ):
        """Moving the directory without its files strands the job.

        It must say so in the one place a manager looks, rather than surface
        as whatever the parser makes of a path naming nothing.
        """
        (staging / f"{_SHA}.pdf").unlink()
        with caplog.at_level(logging.WARNING):
            assert _run(monkeypatch, _FakeOcr(), _document())
        job = _job(queued)
        assert job.status is PdfIngestStatus.failed
        assert job.error == pdf_worker._MISSING_PDF_ERROR
        assert "no staged file" in caplog.text


class TestARestartMidParse:
    """A worker killed mid-parse runs no Python: the lease outlives it.

    Nothing in the process can settle the job, so what the next start-up
    finds is the whole of the recovery. ``_start_up`` is that start-up's
    reclaim, which is all of ``main`` that runs before the loop.
    """

    def test_the_document_goes_straight_back_in_the_queue(self, queued):
        """Not one poll interval later, and not two hours later."""
        assert operations.lease_next_pdf_job() is not None

        assert _start_up() == ([], 1)

        assert _job(queued).status is PdfIngestStatus.pending

    def test_a_document_that_keeps_killing_the_worker_stops_at_the_cap(
        self, db, make_project
    ):
        """The invariant no other test can see, because none models a kill.

        Without the cap the poison document is re-leased on every start-up
        with its count climbing, and the document behind it is never reached
        — a crash loop re-burning the card with the queue frozen behind it.
        """
        project_id = make_project()
        operations.enqueue_pdf_job(_SHA, "/staged/poison.pdf", project_id)
        operations.enqueue_pdf_job("sha-next", "/staged/next.pdf", project_id)

        leased = []
        for _ in range(5):
            _start_up()
            job = operations.lease_next_pdf_job()
            assert job is not None
            leased.append((job.job_id, job.attempts))
            # and here the document kills the worker again

        (poison, _), (following, _) = queries.list_pdf_jobs_for_project(
            project_id
        )
        assert leased == [
            (poison.job_id, 1),
            (poison.job_id, 2),
            (poison.job_id, 3),
            (following.job_id, 1),
            (following.job_id, 2),
        ]
        assert poison.status is PdfIngestStatus.failed
        assert poison.error == pdf_worker._RECLAIM_ERROR
        assert following.status is PdfIngestStatus.leased

    def test_a_document_spent_out_by_the_reclaim_has_its_crops_removed(
        self, db, make_project, tmp_path
    ):
        """The path called out as most likely to have left crops behind: a
        document that took a lease repeatedly and never finished a parse."""
        asset_dir = tmp_path / "assets"
        poison_crops = asset_dir / _SHA
        healthy_crops = asset_dir / "sha-next"
        poison_crops.mkdir(parents=True)
        healthy_crops.mkdir(parents=True)
        (poison_crops / "001.png").write_bytes(b"stale crop")
        (healthy_crops / "001.png").write_bytes(b"a crop still in use")

        project_id = make_project()
        operations.enqueue_pdf_job(_SHA, "/staged/poison.pdf", project_id)
        operations.enqueue_pdf_job("sha-next", "/staged/next.pdf", project_id)
        for _ in range(pdf_worker._MAX_LEASE_ATTEMPTS - 1):
            leased = operations.lease_next_pdf_job()
            assert leased is not None
            operations.requeue_pdf_job(leased.job_id, leased.attempts)
        operations.lease_next_pdf_job()  # poison, now leased at the cap
        operations.lease_next_pdf_job()  # the healthy document, one attempt

        failed_shas, requeued = _start_up()
        pdf_worker._clear_reclaimed_crops(failed_shas, asset_dir)

        assert failed_shas == [_SHA]
        assert requeued == 1
        assert not poison_crops.exists()
        assert healthy_crops.exists()


class TestSplitDocument:
    def test_html_that_is_not_the_document_shell_is_rejected(self) -> None:
        """Storing it whole would repeat the abstract inside the body."""
        with pytest.raises(ValueError, match="shell"):
            pdf_worker.split_document("<p>just a paragraph</p>")

    def test_the_marker_matches_the_section_manuscribe_emits(self) -> None:
        """The coupling itself: manuscribe's tag against the worker's literal.

        Manuscribe writes the abstract's opening tag, the worker matches it as
        a string, and nothing but this test reads both.
        """
        abstract, body = pdf_worker.split_document(_document().html)

        assert abstract == _ABSTRACT, (
            "manuscribe's abstract section no longer opens with "
            f"{pdf_worker._ABSTRACT_OPEN!r}; the abstract was folded into "
            "the body instead of being stored in its own field"
        )
        assert _ABSTRACT not in body

    def test_an_abstract_section_the_worker_cannot_read_is_rejected(
        self,
    ) -> None:
        """Manuscribe switching to double-quoted attributes, simulated.

        Reading that as "this paper has no abstract" would empty every
        abstract silently, so it has to be an error instead.
        """
        html = _document_shell(
            title_html="A parsed article",
            title_text="A parsed article",
            byline_html="Doe, J.",
            abstract=f'<section class="abstract">\n{_ABSTRACT}\n</section>',
            metadata="",
            body=_BODY,
        )

        with pytest.raises(ValueError, match="abstract"):
            pdf_worker.split_document(html)


def test_the_ocr_concurrency_variable_the_worker_cites_is_still_read(
    monkeypatch,
) -> None:
    """The other coupling: a name manuscribe owns, spelled outside manuscribe.

    ``run_forever``'s docstring cites this variable instead of the parser's
    default, and the deployment's systemd unit pins the fan-out with it. A
    rename upstream would leave both saying nothing, and the unit would stop
    capping how many page images the worker holds at once.
    """
    monkeypatch.setenv("MANUSCRIBE_OCR_CONCURRENCY", "3")

    assert _resolve_ocr_concurrency() == 3, (
        "manuscribe no longer reads MANUSCRIBE_OCR_CONCURRENCY; the name is "
        "cited in run_forever's docstring and set in docs/deploy.md"
    )


def test_another_writer_commits_while_a_parse_is_in_flight(
    tmp_path, monkeypatch, staging
):
    """The parse has to run with no transaction open.

    SQLite takes one writer at a time even under WAL, so a transaction held
    across the minutes a document costs would make every other writer — both
    gunicorn workers serving annotation saves — burn its busy timeout and
    fail with "database is locked".
    """
    file_db = D3TextDB(path=tmp_path / "queue.db")
    monkeypatch.setattr(operations_module, "annodb", file_db)
    monkeypatch.setattr(queries_module, "annodb", file_db)
    project_id = file_db.create_project("Locking", required_annotators=1)
    file_db.enqueue_pdf_job(_SHA, str(tmp_path / "a.pdf"), project_id)

    def _parse(pdf_path, *, ocr=None, encode_image=None, on_page_done=None):
        with file_db.engine.connect() as conn:
            # Far below the engine's own busy timeout, so a lock still held
            # here fails this insert in a moment rather than stalling the
            # suite for the full wait.
            conn.execute(text("pragma busy_timeout = 500"))
            conn.execute(
                text(
                    "insert into project (name, required_annotators) "
                    "values ('a concurrent save', 2)"
                )
            )
            conn.commit()
        return _document()

    monkeypatch.setattr(pdf_worker, "lightonocr_pdf_to_document", _parse)
    assert pdf_worker.run_once(_FakeOcr(), tmp_path / "assets")

    with file_db.engine.connect() as conn:
        names = set(conn.execute(text("select name from project")).scalars())
    assert names == {"Locking", "a concurrent save"}
    assert (
        file_db.list_pdf_jobs_for_project(project_id)[0][0].status
        is PdfIngestStatus.done
    )
