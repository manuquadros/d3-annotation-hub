"""The PDF ingest queue reached through the backend's db wrappers.

The transitions themselves are covered in ``d3textdb``; what these prove is
that the wrappers reach the patched database with their arguments in the
order the signature promises, which a type check cannot see.
"""

from d3textdb.schema import PdfIngestStatus, Reference

from ahbackend.db import operations, queries


def _reference(db) -> int:
    return db.store_reference(
        Reference(
            authors="Doe, J.",
            title="A parsed article",
            journal="J. Tests",
            volume="1",
            pages="1-2",
            year=2026,
        )
    )


def test_a_pdf_travels_from_enqueue_to_done(db, make_project):
    project_id = make_project()

    job, created = operations.enqueue_pdf_job(
        "sha-a", "/staged/a.pdf", project_id
    )
    assert created
    assert job.pdf_sha256 == "sha-a"
    assert job.source_path == "/staged/a.pdf"

    leased = operations.lease_next_pdf_job()
    assert leased is not None
    assert leased.job_id == job.job_id

    assert operations.update_pdf_job_progress(job.job_id, leased.attempts, 2, 5)
    progressing, _ = queries.list_pdf_jobs_for_project(project_id)[0]
    assert (progressing.pages_done, progressing.pages_total) == (2, 5)

    reference_id = _reference(db)
    assert operations.complete_pdf_job(
        job.job_id, reference_id, leased.attempts
    )

    listed = queries.list_pdf_jobs_for_project(project_id)
    assert [(j.job_id, j.status) for j, _ in listed] == [
        (job.job_id, PdfIngestStatus.done)
    ]
    assert listed[0][0].reference_id == reference_id


def test_a_failed_pdf_can_be_requeued_and_a_dead_lease_reclaimed(
    db, make_project
):
    project_id = make_project()
    job, _ = operations.enqueue_pdf_job("sha-a", "/staged/a.pdf", project_id)

    operations.lease_next_pdf_job()
    assert operations.fail_pdf_job(job.job_id, "not a PDF", 1)
    failed, _ = queries.list_pdf_jobs_for_project(project_id)[0]
    assert failed.error == "not a PDF"

    assert operations.requeue_pdf_job(job.job_id, 1)
    operations.lease_next_pdf_job()
    assert operations.reclaim_leases(3, "no parse ever finished") == ([], 1)

    requeued, _ = queries.list_pdf_jobs_for_project(project_id)[0]
    assert requeued.status is PdfIngestStatus.pending
    assert requeued.attempts == 2
