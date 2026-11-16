"""Locking configuration of the SQLite engines."""

import multiprocessing
import threading
import time
from multiprocessing.queues import Queue
from multiprocessing.synchronize import Barrier
from pathlib import Path

from sqlalchemy import Connection, text

from d3textdb import D3TextDB
from d3textdb.d3textdb import _BUSY_TIMEOUT_MS

# How long the first writer keeps the write lock. Anything the second writer
# spends waiting proves it really met the lock; it has to stay far below
# _BUSY_TIMEOUT_MS so the wait ends in a commit rather than a timeout.
_HOLD_SECONDS = 0.25

_INSERT = text("insert into project (name, required_annotators) values (:n, 2)")


def _pragma(conn: Connection, name: str) -> object:
    return conn.execute(text(f"pragma {name}")).scalar()


def test_file_engine_connection_sets_wal_and_busy_timeout(
    tmp_path: Path,
) -> None:
    db = D3TextDB(path=tmp_path / "locking.db")
    # Drop the connections opened during setup, so what is inspected below is
    # a connection the pool has just built.
    db.engine.dispose()

    with db.engine.connect() as conn:
        assert _pragma(conn, "journal_mode") == "wal"
        assert _pragma(conn, "busy_timeout") == _BUSY_TIMEOUT_MS
        assert _pragma(conn, "foreign_keys") == 1


def test_memory_engine_keeps_its_own_journal_mode() -> None:
    db = D3TextDB()

    with db.engine.connect() as conn:
        assert _pragma(conn, "journal_mode") == "memory"
        assert _pragma(conn, "busy_timeout") == _BUSY_TIMEOUT_MS


def test_second_writer_waits_for_the_lock_instead_of_failing(
    tmp_path: Path,
) -> None:
    db = D3TextDB(path=tmp_path / "locking.db")
    error: Exception | None = None
    elapsed = 0.0
    attempting = threading.Event()

    def second_writer() -> None:
        nonlocal error, elapsed
        with db.engine.connect() as conn:
            attempting.set()
            start = time.monotonic()
            try:
                conn.execute(_INSERT, {"n": "second"})
                conn.commit()
            except Exception as exc:
                error = exc
            elapsed = time.monotonic() - start

    holder = db.engine.connect()
    holder.execute(_INSERT, {"n": "first"})  # takes the write lock, uncommitted

    thread = threading.Thread(target=second_writer)
    thread.start()
    assert attempting.wait(timeout=10)
    time.sleep(_HOLD_SECONDS)
    holder.commit()
    holder.close()

    thread.join(timeout=30)
    assert not thread.is_alive()
    assert error is None, f"second writer failed: {error!r}"
    assert elapsed >= _HOLD_SECONDS / 2, (
        "the second writer did not overlap the first, so this run proved "
        "nothing about lock contention"
    )

    with db.engine.connect() as conn:
        names = set(conn.execute(text("select name from project")).scalars())
    assert names == {"first", "second"}


# Processes opening the same new database at once. Each one runs the whole
# check-then-act schema setup, so any step that is not serialised loses.
_COLD_STARTS = 4


def _open_database(
    path: str, ready: Barrier, outcomes: Queue[str | None]
) -> None:
    """Open ``path`` in step with the other processes, reporting the outcome.

    Runs in a child interpreter, so it takes only picklable arguments and
    imports the library itself.
    """
    from d3textdb import D3TextDB

    ready.wait(timeout=60)
    try:
        D3TextDB(path=Path(path))
    except Exception as exc:
        outcomes.put(f"{type(exc).__name__}: {exc}")
    else:
        outcomes.put(None)


def test_concurrent_cold_starts_all_open_the_database(tmp_path: Path) -> None:
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Barrier(_COLD_STARTS)
    outcomes: Queue[str | None] = ctx.Queue()
    args = (str(tmp_path / "cold.db"), ready, outcomes)
    processes = [
        ctx.Process(target=_open_database, args=args)
        for _ in range(_COLD_STARTS)
    ]

    for process in processes:
        process.start()
    # Drain before joining: a full pipe would deadlock a child on exit.
    failures = [outcomes.get(timeout=120) for _ in processes]
    for process in processes:
        process.join(timeout=60)

    assert all(process.exitcode == 0 for process in processes), (
        f"exit codes: {[process.exitcode for process in processes]}"
    )
    assert failures == [None] * _COLD_STARTS
