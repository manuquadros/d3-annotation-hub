"""The PDF ingest job queue: enqueue, lease, and the terminal transitions."""

import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import event
from sqlmodel import Session, col, select, update

from d3textdb import D3TextDB
from d3textdb.schema import (
    PdfIngestJob,
    PdfIngestStatus,
    PdfJobProject,
    Project,
    ProjectReference,
    Reference,
)

# How long the rival lease is kept waiting on the write lock. It only has
# to outlast the thread reaching the call, and stay well under the
# engine's busy_timeout so the wait ends in a claim, not a timeout.
_LOCK_HOLD_SECONDS = 0.25

# Leases a job may take before a reclaim fails it. The worker owns the value
# it deploys with; these only need one small enough to reach.
_CAP = 3

_SPENT = "no parse ever finished"


def _make_db(db: D3TextDB, projects: int = 2) -> D3TextDB:
    with Session(db.engine) as session:
        for n in range(1, projects + 1):
            session.add(Project(name=f"project {n}", required_annotators=1))
        session.commit()
    return db


@pytest.fixture()
def db() -> D3TextDB:
    """An in-memory database holding two projects."""
    return _make_db(D3TextDB())


@pytest.fixture()
def file_db(tmp_path: Path) -> D3TextDB:
    """A file-backed database, so threads get connections of their own."""
    return _make_db(D3TextDB(path=tmp_path / "queue.db"))


def _store_reference(db: D3TextDB, title: str = "A parsed article") -> int:
    return db.store_reference(
        Reference(
            authors="Doe, J.",
            title=title,
            journal="J. Tests",
            volume="1",
            pages="1-2",
            year=2026,
        )
    )


def _subscribers(db: D3TextDB, job_id: int) -> set[int]:
    with Session(db.engine) as session:
        return set(
            session.scalars(
                select(col(PdfJobProject.project_id)).where(
                    col(PdfJobProject.job_id) == job_id
                )
            ).all()
        )


def _linked_projects(db: D3TextDB, reference_id: int) -> set[int]:
    with Session(db.engine) as session:
        return set(
            session.scalars(
                select(col(ProjectReference.project_id)).where(
                    col(ProjectReference.reference_id) == reference_id
                )
            ).all()
        )


def _queued_references(db: D3TextDB, project_id: int) -> list[int]:
    with Session(db.engine) as session:
        return list(
            session.scalars(
                select(col(ProjectReference.reference_id)).where(
                    col(ProjectReference.project_id) == project_id
                )
            ).all()
        )


def _reload(db: D3TextDB, job_id: int) -> PdfIngestJob:
    with Session(db.engine) as session:
        job = session.get(PdfIngestJob, job_id)
        assert job is not None
        return job


def _lease_to_the_cap(db: D3TextDB, job_id: int) -> None:
    """Leave ``job_id`` leased with ``_CAP`` attempts against it.

    The counter is only ever moved by a lease, so the only way to a job out
    of attempts is to take it that many times.
    """
    for _ in range(_CAP - 1):
        leased = db.lease_next_pdf_job()
        assert leased is not None and leased.job_id == job_id
        db.requeue_pdf_job(job_id, leased.attempts)
    leased = db.lease_next_pdf_job()
    assert leased is not None and leased.attempts == _CAP


def _concurrently[T](call: Callable[[], T], threads: int) -> list[T]:
    """Run ``call`` in ``threads`` threads released from a common barrier.

    :raises BaseException: re-raised here if a worker thread raised, so a
        crashed worker fails its test instead of leaving an empty slot the
        caller would read as a result.
    """
    barrier = threading.Barrier(threads, timeout=30)

    def run() -> T:
        barrier.wait()
        return call()

    with ThreadPoolExecutor(max_workers=threads) as pool:
        futures = [pool.submit(run) for _ in range(threads)]
        return [future.result() for future in futures]


def test_the_helper_re_raises_a_worker_that_crashed() -> None:
    """Otherwise a dead thread is indistinguishable from an empty result."""

    def explode() -> int:
        raise RuntimeError("the worker died")

    with pytest.raises(RuntimeError, match="the worker died"):
        _concurrently(explode, threads=2)


def test_enqueue_queues_the_pdf_and_subscribes_the_project(db: D3TextDB):
    job, created = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)

    assert created
    assert job.status is PdfIngestStatus.pending
    assert job.pdf_sha256 == "sha-a"
    assert job.source_path == "/staged/a.pdf"
    assert job.attempts == 0
    assert _subscribers(db, job.job_id) == {1}


def test_enqueueing_the_same_pdf_again_only_subscribes(db: D3TextDB):
    first, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    second, created = db.enqueue_pdf_job("sha-a", "/staged/again.pdf", 2)

    assert not created
    assert second.job_id == first.job_id
    assert _subscribers(db, first.job_id) == {1, 2}
    with Session(db.engine) as session:
        assert len(session.scalars(select(PdfIngestJob)).all()) == 1


def test_enqueueing_a_finished_pdf_links_the_article_at_once(db: D3TextDB):
    job, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    reference_id = _store_reference(db)
    db.lease_next_pdf_job()
    db.complete_pdf_job(job.job_id, reference_id, 1)

    latecomer, created = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 2)

    assert not created
    assert latecomer.status is PdfIngestStatus.done
    assert latecomer.reference_id == reference_id
    assert _linked_projects(db, reference_id) == {1, 2}


def test_lease_claims_the_oldest_pending_job(db: D3TextDB):
    first, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    second, _ = db.enqueue_pdf_job("sha-b", "/staged/b.pdf", 1)

    leased = db.lease_next_pdf_job()

    assert leased is not None
    assert leased.job_id == first.job_id
    assert leased.status is PdfIngestStatus.leased
    assert leased.attempts == 1
    assert leased.leased_at is not None
    assert _reload(db, second.job_id).status is PdfIngestStatus.pending


def test_lease_returns_none_when_nothing_is_pending(db: D3TextDB):
    job, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    db.lease_next_pdf_job()

    assert db.lease_next_pdf_job() is None
    assert _reload(db, job.job_id).attempts == 1


def test_two_workers_racing_never_take_the_same_job(file_db: D3TextDB):
    file_db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    file_db.enqueue_pdf_job("sha-b", "/staged/b.pdf", 1)

    leased = _concurrently(file_db.lease_next_pdf_job, threads=2)

    claimed = [job.job_id for job in leased if job is not None]
    assert sorted(claimed) == [1, 2]


def test_a_single_job_is_claimed_by_only_one_of_two_workers(
    file_db: D3TextDB,
):
    job, _ = file_db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)

    leased = _concurrently(file_db.lease_next_pdf_job, threads=2)

    claimed = [claim for claim in leased if claim is not None]
    assert len(claimed) == 1
    assert claimed[0].job_id == job.job_id
    assert _reload(file_db, job.job_id).attempts == 1


def test_a_worker_that_waits_out_a_rival_claims_a_different_job(
    file_db: D3TextDB,
):
    """A lease blocked on the write lock re-reads the queue when it wakes.

    This is what makes the claim safe, and only a single conditional UPDATE
    has it: a lease that SELECTs its candidate first picks from the snapshot
    it took before the wait, and in WAL mode that snapshot still shows the row
    the other worker has meanwhile taken.
    """
    file_db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    file_db.enqueue_pdf_job("sha-b", "/staged/b.pdf", 1)
    claimed: list[PdfIngestJob | None] = []
    attempting = threading.Event()

    def rival_worker() -> None:
        attempting.set()
        claimed.append(file_db.lease_next_pdf_job())

    holder = file_db.engine.connect()
    holder.execute(  # takes the write lock, uncommitted
        update(PdfIngestJob)
        .where(col(PdfIngestJob.job_id) == 1)
        .values(status=PdfIngestStatus.leased, leased_at=datetime.now(UTC))
    )

    thread = threading.Thread(target=rival_worker)
    thread.start()
    assert attempting.wait(timeout=10)
    time.sleep(_LOCK_HOLD_SECONDS)
    holder.commit()
    holder.close()
    thread.join(timeout=30)
    assert not thread.is_alive()

    assert len(claimed) == 1
    assert claimed[0] is not None
    assert claimed[0].job_id == 2


def test_complete_marks_done_and_queues_the_article_for_subscribers(
    db: D3TextDB,
):
    job, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 2)
    db.lease_next_pdf_job()
    reference_id = _store_reference(db)

    assert db.complete_pdf_job(job.job_id, reference_id, 1)

    done = _reload(db, job.job_id)
    assert done.status is PdfIngestStatus.done
    assert done.reference_id == reference_id
    assert done.leased_at is None
    assert _linked_projects(db, reference_id) == {1, 2}


def test_a_reclaimed_worker_cannot_queue_a_second_article(db: D3TextDB):
    """Both parses linked would put the same article in the queue twice.

    A reclaim only means the lease looked stale, not that the worker holding
    it died: a slow one finishes too, with a Reference of its own.
    """
    job, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 2)
    slow = db.lease_next_pdf_job()
    db.reclaim_leases(_CAP, _SPENT)
    reclaiming = db.lease_next_pdf_job()
    assert slow is not None and reclaiming is not None
    first = _store_reference(db, "the slow worker's parse")
    second = _store_reference(db, "the reclaiming worker's parse")

    assert not db.complete_pdf_job(job.job_id, first, slow.attempts)
    assert db.complete_pdf_job(job.job_id, second, reclaiming.attempts)

    assert _reload(db, job.job_id).reference_id == second
    assert _linked_projects(db, first) == set()
    assert _queued_references(db, 1) == [second]
    assert _queued_references(db, 2) == [second]


def test_completing_a_job_this_worker_no_longer_holds_says_so(db: D3TextDB):
    """An UPDATE that matches nothing is otherwise read as success."""
    job, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    reference_id = _store_reference(db)

    assert not db.complete_pdf_job(999, reference_id, 1)
    assert not db.complete_pdf_job(job.job_id, reference_id, 7)

    assert _reload(db, job.job_id).status is PdfIngestStatus.pending
    assert _linked_projects(db, reference_id) == set()


def test_a_reclaimed_worker_cannot_settle_the_job_it_lost(db: D3TextDB):
    """Its failure is not the running worker's, nor is its retry."""
    job, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    slow = db.lease_next_pdf_job()
    db.reclaim_leases(_CAP, _SPENT)
    db.lease_next_pdf_job()
    assert slow is not None

    assert not db.fail_pdf_job(job.job_id, "gave up", slow.attempts)
    assert not db.requeue_pdf_job(job.job_id, slow.attempts)

    running = _reload(db, job.job_id)
    assert running.status is PdfIngestStatus.leased
    assert running.error is None


def test_fail_records_the_error_and_releases_the_lease(db: D3TextDB):
    job, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    db.lease_next_pdf_job()

    assert db.fail_pdf_job(job.job_id, "not a PDF", 1)

    failed = _reload(db, job.job_id)
    assert failed.status is PdfIngestStatus.failed
    assert failed.error == "not a PDF"
    assert failed.leased_at is None
    assert db.lease_next_pdf_job() is None


def test_requeue_returns_the_job_to_the_queue_keeping_its_attempts(
    db: D3TextDB,
):
    job, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    db.lease_next_pdf_job()
    db.fail_pdf_job(job.job_id, "the server blipped", 1)

    assert db.requeue_pdf_job(job.job_id, 1)

    requeued = _reload(db, job.job_id)
    assert requeued.status is PdfIngestStatus.pending
    assert requeued.error is None
    assert requeued.leased_at is None
    assert requeued.attempts == 1

    released = db.lease_next_pdf_job()
    assert released is not None
    assert released.attempts == 2


def test_set_pdf_job_progress_records_pages_done_and_total(db: D3TextDB):
    job, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    leased = db.lease_next_pdf_job()
    assert leased is not None

    assert db.set_pdf_job_progress(job.job_id, leased.attempts, 3, 12)

    progressing = _reload(db, job.job_id)
    assert progressing.pages_done == 3
    assert progressing.pages_total == 12


def test_a_reclaimed_worker_cannot_report_progress_for_the_job_it_lost(
    db: D3TextDB,
):
    """Its stray write must not clobber the replacement worker's progress."""
    job, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    slow = db.lease_next_pdf_job()
    db.reclaim_leases(_CAP, _SPENT)
    reclaiming = db.lease_next_pdf_job()
    assert slow is not None and reclaiming is not None

    assert db.set_pdf_job_progress(job.job_id, reclaiming.attempts, 5, 10)
    assert not db.set_pdf_job_progress(job.job_id, slow.attempts, 1, 10)

    running = _reload(db, job.job_id)
    assert running.pages_done == 5
    assert running.pages_total == 10


def test_an_outstanding_lease_is_reclaimed_exactly_once(db: D3TextDB):
    job, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    db.lease_next_pdf_job()

    assert db.reclaim_leases(_CAP, _SPENT) == ([], 1)
    assert _reload(db, job.job_id).status is PdfIngestStatus.pending
    assert db.reclaim_leases(_CAP, _SPENT) == ([], 0)


def test_a_lease_out_of_attempts_is_failed_rather_than_requeued(
    db: D3TextDB,
):
    """Otherwise nothing ever stops it: the lease does not read the counter.

    A document that kills the worker runs no Python, so neither the parse
    error handler nor anything else in the process can cap it.
    """
    job, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    _lease_to_the_cap(db, job.job_id)

    assert db.reclaim_leases(_CAP, _SPENT) == (["sha-a"], 0)

    spent = _reload(db, job.job_id)
    assert spent.status is PdfIngestStatus.failed
    assert spent.error == _SPENT
    assert spent.leased_at is None
    assert db.lease_next_pdf_job() is None


def test_a_spent_lease_does_not_hold_up_the_rest_of_the_queue(db: D3TextDB):
    """The point of the cap: the poison document stops, the queue drains."""
    poison, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    healthy, _ = db.enqueue_pdf_job("sha-b", "/staged/b.pdf", 1)
    _lease_to_the_cap(db, poison.job_id)
    db.lease_next_pdf_job()

    assert db.reclaim_leases(_CAP, _SPENT) == (["sha-a"], 1)

    assert _reload(db, poison.job_id).status is PdfIngestStatus.failed
    leased = db.lease_next_pdf_job()
    assert leased is not None
    assert leased.job_id == healthy.job_id


def test_reclaim_leaves_finished_and_pending_jobs_alone(db: D3TextDB):
    done, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    pending, _ = db.enqueue_pdf_job("sha-b", "/staged/b.pdf", 1)
    db.lease_next_pdf_job()
    db.complete_pdf_job(done.job_id, _store_reference(db), 1)

    assert db.reclaim_leases(_CAP, _SPENT) == ([], 0)
    assert _reload(db, done.job_id).status is PdfIngestStatus.done
    assert _reload(db, pending.job_id).status is PdfIngestStatus.pending


def test_two_reclaims_racing_requeue_an_outstanding_lease_once(
    file_db: D3TextDB,
):
    file_db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    file_db.lease_next_pdf_job()

    counts = _concurrently(
        lambda: file_db.reclaim_leases(_CAP, _SPENT), threads=2
    )

    assert sorted(counts) == [([], 0), ([], 1)]


def test_listing_a_project_returns_its_jobs_oldest_first(db: D3TextDB):
    first, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    second, _ = db.enqueue_pdf_job("sha-b", "/staged/b.pdf", 1)
    other, _ = db.enqueue_pdf_job("sha-c", "/staged/c.pdf", 2)

    assert [job.job_id for job, _ in db.list_pdf_jobs_for_project(1)] == [
        first.job_id,
        second.job_id,
    ]
    assert [job.job_id for job, _ in db.list_pdf_jobs_for_project(2)] == [
        other.job_id
    ]


def test_each_project_sees_the_filename_it_uploaded_the_pdf_under(
    db: D3TextDB,
):
    """One shared job, two subscriptions, two names.

    The job is keyed on the bytes, so a filename recorded there would be
    whichever project uploaded first; it belongs on the subscription.
    """
    db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1, "smith-2019.pdf")
    db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 2, "scan 7.pdf")

    assert [name for _, name in db.list_pdf_jobs_for_project(1)] == [
        "smith-2019.pdf"
    ]
    assert [name for _, name in db.list_pdf_jobs_for_project(2)] == [
        "scan 7.pdf"
    ]


def test_re_uploading_to_one_project_shows_the_newer_filename(db: D3TextDB):
    db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1, "draft.pdf")
    db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1, "final.pdf")

    assert [name for _, name in db.list_pdf_jobs_for_project(1)] == [
        "final.pdf"
    ]


def test_the_job_filename_is_added_to_a_database_that_predates_it(
    tmp_path: Path,
):
    """Opening an older database adds the subscription's filename column.

    ``create_all`` creates missing tables, never missing columns, so without
    the migration an upload would fail on a database carrying data. Dropping
    the column reproduces that database.
    """
    path = tmp_path / "legacy.db"
    db = _make_db(D3TextDB(path=path))
    db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    with db.engine.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE pdf_job_project DROP COLUMN filename")
    db.engine.dispose()

    reopened = D3TextDB(path=path)
    reopened.enqueue_pdf_job("sha-b", "/staged/b.pdf", 1, "named.pdf")

    assert [name for _, name in reopened.list_pdf_jobs_for_project(1)] == [
        None,
        "named.pdf",
    ]


def test_the_job_progress_columns_are_added_to_a_database_that_predates_them(
    tmp_path: Path,
):
    """Opening an older database adds ``pages_total``/``pages_done``.

    ``create_all`` creates missing tables, never missing columns, so without
    the migration a progress write would fail on a database carrying data.
    Dropping both columns reproduces that database.
    """
    path = tmp_path / "legacy.db"
    db = _make_db(D3TextDB(path=path))
    job, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    with db.engine.begin() as conn:
        conn.exec_driver_sql(
            "ALTER TABLE pdf_ingest_job DROP COLUMN pages_total"
        )
        conn.exec_driver_sql(
            "ALTER TABLE pdf_ingest_job DROP COLUMN pages_done"
        )
    db.engine.dispose()

    reopened = D3TextDB(path=path)
    leased = reopened.lease_next_pdf_job()
    assert leased is not None
    assert reopened.set_pdf_job_progress(job.job_id, leased.attempts, 2, 5)

    progressing = _reload(reopened, job.job_id)
    assert progressing.pages_done == 2
    assert progressing.pages_total == 5


def test_archiving_a_project_drops_its_subscription_only(db: D3TextDB):
    job, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 2)

    db.archive_project(1)

    assert db.list_pdf_jobs_for_project(1) == []
    assert [j.job_id for j, _ in db.list_pdf_jobs_for_project(2)] == [
        job.job_id
    ]


def _complete(db: D3TextDB, job: PdfIngestJob) -> int:
    """Lease and finish ``job``, returning the article's reference id."""
    reference_id = _store_reference(db)
    leased = db.lease_next_pdf_job()
    assert db.complete_pdf_job(leased.job_id, reference_id, leased.attempts)
    return reference_id


def test_archiving_the_last_project_holding_a_parsed_article_drops_its_job(
    db: D3TextDB,
):
    job, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    _complete(db, job)

    orphaned = db.archive_project(1)

    assert orphaned == [job.pdf_sha256]
    with Session(db.engine) as session:
        assert session.get(PdfIngestJob, job.job_id) is None


def test_archiving_a_project_that_is_not_the_last_holder_keeps_the_job(
    db: D3TextDB,
):
    job, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 2)
    _complete(db, job)

    orphaned = db.archive_project(1)

    assert orphaned == []
    with Session(db.engine) as session:
        assert session.get(PdfIngestJob, job.job_id) is not None


def test_archiving_the_last_project_reading_a_doi_added_article_drops_its_job(
    db: D3TextDB,
):
    """A project can hold a PDF-derived article with no subscription at all,
    by adding it via DOI after another project's upload parsed it. Archiving
    that reader must still find the job through its ``ProjectReference``,
    with no ``PdfJobProject`` row to lead there."""
    job, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    reference_id = _complete(db, job)
    db.add_reference_to_project(2, reference_id)
    db.remove_reference_from_project(1, reference_id)

    orphaned = db.archive_project(2)

    assert orphaned == [job.pdf_sha256]
    with Session(db.engine) as session:
        assert session.get(PdfIngestJob, job.job_id) is None


_QUEUE_INDEX = "ix_pdf_ingest_job_status_created_at"


def _plans_of(db: D3TextDB, run: Callable[[], object]) -> list[str]:
    """Return a query plan per UPDATE ``run`` executes on the queue.

    One per statement, in the order they ran: a method issuing two would
    otherwise have only its last one asserted. The statements are captured
    off the engine rather than re-typed, so an assertion cannot drift from
    the query the method actually runs.
    """
    captured: list[tuple[str, object]] = []

    @event.listens_for(db.engine, "before_cursor_execute")
    def _cap(conn, cursor, statement, params, context, executemany):  # noqa: ANN001
        upper = statement.lstrip().upper()
        if "PDF_INGEST_JOB" in upper and upper.startswith("UPDATE"):
            captured.append((statement, params))

    try:
        run()
    finally:
        event.remove(db.engine, "before_cursor_execute", _cap)

    assert captured, "no UPDATE on pdf_ingest_job was executed"
    with db.engine.connect() as conn:
        return [
            " | ".join(
                str(row[-1])
                for row in conn.exec_driver_sql(
                    "EXPLAIN QUERY PLAN " + statement, params
                ).fetchall()
            )
            for statement, params in captured
        ]


def test_leasing_seeks_the_queue_index(db: D3TextDB):
    """The lease seeks the pending partition through the composite index and
    needs no sort, instead of scanning every job ever ingested."""
    db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)

    [plan] = _plans_of(db, db.lease_next_pdf_job)

    assert f"SEARCH pdf_ingest_job USING COVERING INDEX {_QUEUE_INDEX}" in plan
    assert "TEMP B-TREE FOR ORDER BY" not in plan, plan


def test_both_halves_of_the_reclaim_sweep_seek_the_queue_index(db: D3TextDB):
    """Each statement seeks the leased partition through the index's status
    prefix rather than scanning the archive.

    Both are asserted because they are not the same query: the failing half
    also filters on ``attempts``, which the index does not cover, so only it
    could fall back to a scan. The queue is seeded over the cap so that half
    matches a row and runs at all.
    """
    poison, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    db.enqueue_pdf_job("sha-b", "/staged/b.pdf", 1)
    _lease_to_the_cap(db, poison.job_id)
    db.lease_next_pdf_job()

    plans = _plans_of(db, lambda: db.reclaim_leases(_CAP, _SPENT))

    assert len(plans) == 2, plans
    for plan in plans:
        assert "SEARCH pdf_ingest_job USING" in plan, plan
        assert _QUEUE_INDEX in plan, plan
        assert "SCAN pdf_ingest_job" not in plan, plan


def test_the_queue_index_is_added_to_a_database_that_predates_it(
    tmp_path: Path,
):
    """Opening an older database creates the queue index.

    ``create_all`` skips a table it already finds, indexes included, so without
    the migration the index would never reach a database carrying data.
    Dropping it reproduces that database.
    """
    path = tmp_path / "legacy.db"
    db = _make_db(D3TextDB(path=path))
    db.enqueue_pdf_job("sha-a", "/staged/a.pdf", 1)
    with db.engine.begin() as conn:
        conn.exec_driver_sql(f"DROP INDEX {_QUEUE_INDEX}")
    db.engine.dispose()

    reopened = D3TextDB(path=path)

    [plan] = _plans_of(reopened, reopened.lease_next_pdf_job)
    assert f"SEARCH pdf_ingest_job USING COVERING INDEX {_QUEUE_INDEX}" in plan


def _parsed(db: D3TextDB, *projects: int) -> tuple[int, int]:
    """Queue one PDF for ``projects``, parse it, and return job and article."""
    job, _ = db.enqueue_pdf_job("sha-a", "/staged/a.pdf", projects[0])
    job_id = job.job_id
    assert job_id is not None
    for project_id in projects[1:]:
        db.enqueue_pdf_job("sha-a", "/staged/a.pdf", project_id)
    leased = db.lease_next_pdf_job()
    assert leased is not None
    reference_id = _store_reference(db)
    assert db.complete_pdf_job(job_id, reference_id, leased.attempts)
    return job_id, reference_id


class TestGivingUpADocument:
    """Which unlink leaves a PDF's files with nobody to read them."""

    def test_the_last_project_to_hold_the_article_gives_up_the_pdf(
        self, db: D3TextDB
    ):
        job_id, reference_id = _parsed(db, 1)

        assert db.remove_reference_from_project(1, reference_id) == "sha-a"

        with Session(db.engine) as session:
            assert session.get(PdfIngestJob, job_id) is None

    def test_a_project_that_is_not_the_last_keeps_the_pdf(self, db: D3TextDB):
        """The other project still reads the article and its figures."""
        job_id, reference_id = _parsed(db, 1, 2)

        assert db.remove_reference_from_project(1, reference_id) is None

        assert _subscribers(db, job_id) == {2}
        assert _linked_projects(db, reference_id) == {2}
        with Session(db.engine) as session:
            assert session.get(PdfIngestJob, job_id) is not None

    def test_the_subscription_goes_with_the_article(self, db: D3TextDB):
        """Left behind it would keep serving figures to a project that no
        longer has the article they belong to."""
        job_id, reference_id = _parsed(db, 1, 2)

        db.remove_reference_from_project(1, reference_id)

        assert 1 not in _subscribers(db, job_id)

    def test_a_project_that_added_the_article_by_doi_keeps_the_pdf(
        self, db: D3TextDB
    ):
        """Such a project never subscribed to the job, but reads a body that
        cites the crops, so the last subscriber leaving is not enough."""
        job_id, reference_id = _parsed(db, 1)
        db.add_reference_to_project(2, reference_id)

        assert db.remove_reference_from_project(1, reference_id) is None

        assert _queued_references(db, 2) == [reference_id]
        with Session(db.engine) as session:
            assert session.get(PdfIngestJob, job_id) is not None

    def test_a_reference_no_pdf_produced_is_only_unlinked(self, db: D3TextDB):
        """Every article fetched from PubMed: no job, no files, no change."""
        reference_id = _store_reference(db)
        db.add_reference_to_project(1, reference_id)

        assert db.remove_reference_from_project(1, reference_id) is None

        assert _queued_references(db, 1) == []
