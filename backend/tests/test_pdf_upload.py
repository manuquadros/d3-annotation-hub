"""Integration tests for the manager-gated PDF upload and progress endpoints.

``POST /projects/{id}/pdfs`` stages each upload and queues one job per distinct
PDF; ``GET /projects/{id}/pdf-jobs`` reports what the project is waiting on.
Shared ``db``/``client``/``login``/``make_user``/``make_project`` fixtures live
in ``conftest.py``.
"""

import pytest
from d3textdb.schema import PdfIngestStatus, Reference
from starlette.formparsers import MultiPartParser

import ahbackend.api.api as api_module

_MANAGER_EMAIL = "manager@pdf-test.example"
_MANAGER_PASSWORD = "manager-secret"
_OUTSIDER_EMAIL = "outsider@pdf-test.example"
_OUTSIDER_PASSWORD = "outsider-secret"


def _pdf(body: bytes = b"one page") -> bytes:
    return b"%PDF-1.7\n" + body + b"\n%%EOF\n"


@pytest.fixture()
def staging(tmp_path, monkeypatch):
    """Point the endpoint's staging directory at a throwaway path."""
    monkeypatch.setattr(api_module, "PDF_STAGING_DIR", tmp_path / "staging")
    return tmp_path / "staging"


@pytest.fixture()
def setup(db, make_user, make_project, staging):
    """A project with a manager and a logged-in non-member."""
    manager_auth = make_user(_MANAGER_EMAIL, _MANAGER_PASSWORD)
    outsider_auth = make_user(_OUTSIDER_EMAIL, _OUTSIDER_PASSWORD)

    project_id = make_project("PDF Project", required_annotators=1)
    manager = db.get_user(_MANAGER_EMAIL)
    db.add_project_member(project_id, manager.user_id, "manager")

    return {
        "project_id": project_id,
        "manager_auth": manager_auth,
        "outsider_auth": outsider_auth,
        "staging": staging,
    }


def _upload(client, setup, uploads):
    return client.post(
        f"/projects/{setup['project_id']}/pdfs",
        headers=setup["manager_auth"],
        files=[("files", upload) for upload in uploads],
    )


_BOUNDARY = "ahtest-multipart-boundary"


def _upload_without_length(client, setup, uploads):
    """POST a batch as a chunked request, declaring no ``Content-Length``.

    The check in front of routing can only act on a length the client
    declares, so this is how a test reaches the handler's own per-file and
    per-batch accounting — the layer that measures what is actually written.
    Handing httpx an iterator instead of bytes is what makes it chunk.
    """
    body = (
        b"".join(
            (
                f"--{_BOUNDARY}\r\n"
                f'Content-Disposition: form-data; name="files"; '
                f'filename="{filename}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode()
            + content
            + b"\r\n"
            for filename, content, content_type in uploads
        )
        + f"--{_BOUNDARY}--\r\n".encode()
    )

    return client.post(
        f"/projects/{setup['project_id']}/pdfs",
        headers={
            **setup["manager_auth"],
            "content-type": f"multipart/form-data; boundary={_BOUNDARY}",
        },
        content=iter([body]),
    )


class TestUpload:
    def test_batch_queues_one_job_per_distinct_pdf(self, setup, client, db):
        r = _upload(
            client,
            setup,
            [
                ("a.pdf", _pdf(b"alpha"), "application/pdf"),
                ("b.pdf", _pdf(b"beta"), "application/pdf"),
            ],
        )

        assert r.status_code == 200, r.text
        assert r.json() == {
            "queued": 2,
            "already_queued": 0,
            "already_parsed": 0,
            "rejected": [],
        }
        jobs = [
            job for job, _ in db.list_pdf_jobs_for_project(setup["project_id"])
        ]
        assert [job.status for job in jobs] == [PdfIngestStatus.pending] * 2
        for job in jobs:
            assert setup["staging"].joinpath(f"{job.pdf_sha256}.pdf").exists()

    def test_same_pdf_twice_queues_one_job(self, setup, client, db):
        same = ("a.pdf", _pdf(b"alpha"), "application/pdf")

        first = _upload(client, setup, [same])
        second = _upload(client, setup, [same])

        assert first.json()["queued"] == 1
        assert second.json() == {
            "queued": 0,
            "already_queued": 1,
            "already_parsed": 0,
            "rejected": [],
        }
        assert len(db.list_pdf_jobs_for_project(setup["project_id"])) == 1

    def test_already_parsed_pdf_lands_in_the_queue_without_reparsing(
        self, setup, client, db, make_project
    ):
        other_project = make_project("Other Project", required_annotators=1)
        manager = db.get_user(_MANAGER_EMAIL)
        db.add_project_member(other_project, manager.user_id, "manager")
        content = _pdf(b"shared")
        r = client.post(
            f"/projects/{other_project}/pdfs",
            headers=setup["manager_auth"],
            files=[("files", ("a.pdf", content, "application/pdf"))],
        )
        assert r.status_code == 200, r.text
        job, _ = db.list_pdf_jobs_for_project(other_project)[0]
        reference_id = db.store_reference(
            Reference(
                doi="10.1234/parsed",
                authors="Doe J",
                title="Parsed article",
                journal="Test Journal",
                volume="1",
                pages="1-10",
                year=2024,
            )
        )
        db.complete_pdf_job(job.job_id, reference_id, job.attempts)

        r = _upload(client, setup, [("a.pdf", content, "application/pdf")])

        assert r.json() == {
            "queued": 0,
            "already_queued": 0,
            "already_parsed": 1,
            "rejected": [],
        }
        assert reference_id in db.get_project_reference_ids(setup["project_id"])

    def test_failed_pdf_is_requeued_on_re_upload(self, setup, client, db):
        content = _pdf(b"corrupt")
        _upload(client, setup, [("a.pdf", content, "application/pdf")])
        job, _ = db.list_pdf_jobs_for_project(setup["project_id"])[0]
        db.fail_pdf_job(job.job_id, "OCR blew up", job.attempts)
        setup["staging"].joinpath(f"{job.pdf_sha256}.pdf").unlink()

        r = _upload(client, setup, [("a.pdf", content, "application/pdf")])

        assert r.json()["queued"] == 1
        requeued, _ = db.list_pdf_jobs_for_project(setup["project_id"])[0]
        assert requeued.job_id == job.job_id
        assert requeued.status is PdfIngestStatus.pending
        assert requeued.error is None
        # The worker opens the staged file named after the job's hash, so the
        # re-staged bytes must be back under that name.
        assert setup["staging"].joinpath(f"{job.pdf_sha256}.pdf").exists()

    def test_non_pdf_is_rejected_by_magic_bytes_not_by_name(
        self, setup, client, db
    ):
        r = _upload(
            client,
            setup,
            [
                ("evil.pdf", b"MZ\x90\x00not a pdf", "application/pdf"),
                ("good.pdf", _pdf(b"alpha"), "application/pdf"),
            ],
        )

        assert r.json() == {
            "queued": 1,
            "already_queued": 0,
            "already_parsed": 0,
            "rejected": [
                {
                    "filename": "evil.pdf",
                    "reason": (
                        "Not a PDF — save the document as a PDF and upload "
                        "it again."
                    ),
                }
            ],
        }
        assert len(db.list_pdf_jobs_for_project(setup["project_id"])) == 1

    def test_oversized_file_is_rejected_and_leaves_nothing_staged(
        self, setup, client, db, monkeypatch
    ):
        monkeypatch.setattr(api_module, "MAX_PDF_BYTES", 32)

        r = _upload(
            client,
            setup,
            [("big.pdf", _pdf(b"x" * 1024), "application/pdf")],
        )

        [refused] = r.json()["rejected"]
        assert refused["filename"] == "big.pdf"
        # The per-file cap, not the batch budget, is what this file hit.
        assert "for one file" in refused["reason"]
        assert db.list_pdf_jobs_for_project(setup["project_id"]) == []
        assert list(setup["staging"].iterdir()) == []

    def test_batch_cap_rejects_the_overflow(
        self, setup, client, db, monkeypatch
    ):
        first = _pdf(b"a")
        monkeypatch.setattr(api_module, "MAX_PDF_BATCH_BYTES", len(first))

        # Declaring no length is what gets this batch past the check in front
        # of routing and into the mid-batch budget path under test.
        r = _upload_without_length(
            client,
            setup,
            [
                ("a.pdf", first, "application/pdf"),
                ("b.pdf", _pdf(b"b"), "application/pdf"),
            ],
        )

        assert r.json()["queued"] == 1
        [refused] = r.json()["rejected"]
        assert refused["filename"] == "b.pdf"
        # The batch ran out of budget; the file itself is well under the cap.
        assert "separate batch" in refused["reason"]
        assert len(db.list_pdf_jobs_for_project(setup["project_id"])) == 1

    def test_over_cap_batch_is_refused_before_the_body_is_parsed(
        self, setup, client, db, monkeypatch
    ):
        # The point of the cap is that nothing is written, so the invariant is
        # that the multipart parser was never entered — not merely that the
        # answer was a 413, which a check inside the handler would also give
        # after the whole batch had been spooled to the temp filesystem.
        parsed = False
        parse = MultiPartParser.parse

        async def spy(self):
            nonlocal parsed
            parsed = True
            return await parse(self)

        monkeypatch.setattr(MultiPartParser, "parse", spy)
        monkeypatch.setattr(api_module, "MAX_PDF_BATCH_BYTES", 64)

        r = _upload(
            client,
            setup,
            [("big.pdf", _pdf(b"x" * 4096), "application/pdf")],
        )

        assert r.status_code == 413
        assert "smaller batches" in r.json()["detail"]
        assert not parsed
        assert not setup["staging"].exists()
        assert db.list_pdf_jobs_for_project(setup["project_id"]) == []

    def test_unknown_project_is_404(self, db, client, make_user, staging):
        admin_auth = make_user(
            "admin@pdf-test.example", "admin-secret", can_manage=True
        )
        r = client.post(
            "/projects/9999/pdfs",
            headers=admin_auth,
            files=[("files", ("a.pdf", _pdf(), "application/pdf"))],
        )
        assert r.status_code == 404


class TestUploadAccess:
    def test_non_manager_is_forbidden(self, setup, client):
        r = client.post(
            f"/projects/{setup['project_id']}/pdfs",
            headers=setup["outsider_auth"],
            files=[("files", ("a.pdf", _pdf(), "application/pdf"))],
        )
        assert r.status_code == 403

    def test_unauthenticated_is_rejected(self, setup, anon_client):
        r = anon_client.post(
            f"/projects/{setup['project_id']}/pdfs",
            files=[("files", ("a.pdf", _pdf(), "application/pdf"))],
        )
        assert r.status_code == 401


class TestPdfJobs:
    def test_manager_reads_this_projects_jobs(self, setup, client, db):
        _upload(client, setup, [("a.pdf", _pdf(b"alpha"), "application/pdf")])
        job, _ = db.list_pdf_jobs_for_project(setup["project_id"])[0]
        db.fail_pdf_job(job.job_id, "OCR blew up", job.attempts)

        r = client.get(
            f"/projects/{setup['project_id']}/pdf-jobs",
            headers=setup["manager_auth"],
        )

        assert r.status_code == 200, r.text
        assert r.json() == [
            {
                "job_id": job.job_id,
                "status": "failed",
                "error": "OCR blew up",
                "reference_id": None,
                "filename": "a.pdf",
                "pages_done": 0,
                "pages_total": None,
            }
        ]

    def test_each_project_sees_its_own_name_for_a_shared_pdf(
        self, setup, client, db, make_project
    ):
        """One PDF, two projects, two names.

        The job is keyed on the bytes and shared, so the name a manager can
        trace a failed row back to has to come from their own upload.
        """
        other_project = make_project("Other Project", required_annotators=1)
        manager = db.get_user(_MANAGER_EMAIL)
        db.add_project_member(other_project, manager.user_id, "manager")
        content = _pdf(b"shared")

        _upload(client, setup, [("smith-2019.pdf", content, "application/pdf")])
        client.post(
            f"/projects/{other_project}/pdfs",
            headers=setup["manager_auth"],
            files=[("files", ("scan 7.pdf", content, "application/pdf"))],
        )

        def names(project_id: int) -> list[str | None]:
            r = client.get(
                f"/projects/{project_id}/pdf-jobs",
                headers=setup["manager_auth"],
            )
            assert r.status_code == 200, r.text
            return [job["filename"] for job in r.json()]

        assert names(setup["project_id"]) == ["smith-2019.pdf"]
        assert names(other_project) == ["scan 7.pdf"]

    def test_an_absurd_filename_is_truncated_and_an_empty_one_dropped(
        self, setup, client, db
    ):
        """A multipart filename is client text, so it is bounded on the way in.

        Truncated rather than refused: the name only decorates a progress
        row, and a valid PDF should not be turned away over its label. Posted
        raw because httpx drops a ``filename=""`` part rather than send it.
        """
        r = _upload_without_length(
            client,
            setup,
            [
                ("x" * 300 + ".pdf", _pdf(b"long"), "application/pdf"),
                ("", _pdf(b"anonymous"), "application/pdf"),
            ],
        )
        assert r.status_code == 200, r.text

        jobs = client.get(
            f"/projects/{setup['project_id']}/pdf-jobs",
            headers=setup["manager_auth"],
        )

        assert [job["filename"] for job in jobs.json()] == ["x" * 255, None]

    def test_unknown_project_is_404(self, db, client, make_user, staging):
        admin_auth = make_user(
            "jobs-admin@pdf-test.example", "admin-secret", can_manage=True
        )
        r = client.get("/projects/9999/pdf-jobs", headers=admin_auth)
        assert r.status_code == 404

    def test_non_manager_is_forbidden(self, setup, client):
        r = client.get(
            f"/projects/{setup['project_id']}/pdf-jobs",
            headers=setup["outsider_auth"],
        )
        assert r.status_code == 403
