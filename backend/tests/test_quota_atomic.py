"""Atomic quota deduction (WP-9): the rowcount contract and the daily reset.

The race fixed here (flagged in commit e6865de): check_quota READ
quota_used and the caller incremented it in Python — two concurrent
creations could both read below the cap and both win. consume_quota
replaces that with ONE conditional UPDATE whose WHERE clause is evaluated
against the row under its write lock, so the loser gets rowcount 0 ->
403 quota_exceeded.

Testing approach: SQLite serializes writers, so thread-timing games are
flaky by design. These tests therefore target the UPDATE's rowcount
CONTRACT directly (fresh period / below cap -> rowcount 1; at cap in the
current period -> rowcount 0), plus one genuinely interleaved case:
session A holds the write lock with an uncommitted deduction while
session B attempts the same UPDATE. B blocks on the lock; when A commits,
B's predicate is re-evaluated against committed state and B loses.
Whichever way the interleaving lands (B blocks, or B starts after A's
commit), the outcome is identical: exactly one wins.

PostgreSQL behaves identically under READ COMMITTED: the blocked
transaction re-reads the row once the lock releases, sees quota_used at
the cap, and its WHERE clause matches no row -> rowcount 0.
"""
from __future__ import annotations

import threading
from datetime import date, timedelta

import pytest
from fastapi import HTTPException

from backend.app.jobs import consume_quota
from backend.app.models import User

_YESTERDAY = date.today() - timedelta(days=1)


def _seed_user(session, *, quota_jobs: int, quota_used: int, quota_date) -> str:
    user = User(
        email=f"quota-{quota_jobs}-{quota_used}-{quota_date}@example.com",
        password_hash="x",
        quota_jobs=quota_jobs,
        quota_used=quota_used,
        quota_date=quota_date,
    )
    session.add(user)
    session.commit()
    return user.id


def _load(factory, user_id: str) -> User:
    with factory() as s:
        return s.get(User, user_id)


def test_fresh_period_increments_from_zero(worker_db):
    """NULL quota_date (legacy row) or a stale period resets to 1, not used+1."""
    factory = worker_db
    for seed_date in (None, _YESTERDAY):
        user_id = _seed_user(
            factory(), quota_jobs=5, quota_used=5, quota_date=seed_date
        )
        with factory() as s:
            user = s.get(User, user_id)
            consume_quota(s, user)
            s.commit()
        user = _load(factory, user_id)
        assert user.quota_used == 1, f"seed_date={seed_date}"
        assert user.quota_date == date.today()


def test_below_cap_in_current_period_increments(worker_db):
    user_id = _seed_user(worker_db(), quota_jobs=3, quota_used=1, quota_date=date.today())
    with worker_db() as s:
        consume_quota(s, s.get(User, user_id))
        s.commit()
    assert _load(worker_db, user_id).quota_used == 2


def test_zero_quota_raises_403_even_in_fresh_period(worker_db):
    """A reset restores the allowance; it never creates one from nothing."""
    user_id = _seed_user(worker_db(), quota_jobs=0, quota_used=0, quota_date=None)
    with worker_db() as s:
        with pytest.raises(HTTPException) as exc_info:
            consume_quota(s, s.get(User, user_id))
    assert exc_info.value.status_code == 403
    assert _load(worker_db, user_id).quota_used == 0


def test_at_cap_in_current_period_raises_403(worker_db):
    user_id = _seed_user(worker_db(), quota_jobs=2, quota_used=2, quota_date=date.today())
    with worker_db() as s:
        with pytest.raises(HTTPException) as exc_info:
            consume_quota(s, s.get(User, user_id))
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail["code"] == "quota_exceeded"
    # The failed deduction changed nothing.
    assert _load(worker_db, user_id).quota_used == 2


def test_interleaved_deductions_exactly_one_wins(worker_db):
    """Two sessions race for the last slot; the rowcount contract decides.

    Session A deducts WITHOUT committing (holding SQLite's write lock).
    Session B attempts the same deduction from another connection. B
    either blocks on the lock and re-evaluates after A's commit, or runs
    after the commit — both paths must end with B rejected (rowcount 0 ->
    403) and A's deduction the only survivor.
    """
    user_id = _seed_user(worker_db(), quota_jobs=1, quota_used=0, quota_date=None)
    outcomes: dict[str, object] = {}

    session_a = worker_db()
    consume_quota(session_a, session_a.get(User, user_id))  # rowcount 1, uncommitted

    def attempt_b() -> None:
        session_b = worker_db()
        try:
            consume_quota(session_b, session_b.get(User, user_id))
            outcomes["b"] = "ok"
        except HTTPException as exc:
            outcomes["b"] = exc.status_code
        finally:
            session_b.close()

    thread_b = threading.Thread(target=attempt_b)
    thread_b.start()
    session_a.commit()  # A wins the lock race; B re-evaluates at the cap
    session_a.close()
    thread_b.join(timeout=30)
    assert not thread_b.is_alive(), "session B blocked past the busy timeout"

    assert outcomes["b"] == 403
    assert _load(worker_db, user_id).quota_used == 1


def test_interleaved_from_cap_minus_one_exactly_one_wins(worker_db):
    """Same contract with the cap pre-incremented to cap-1 (two slots, one left)."""
    user_id = _seed_user(worker_db(), quota_jobs=2, quota_used=1, quota_date=date.today())
    outcomes: dict[str, object] = {}

    session_a = worker_db()
    consume_quota(session_a, session_a.get(User, user_id))  # fills the last slot

    def attempt_b() -> None:
        session_b = worker_db()
        try:
            consume_quota(session_b, session_b.get(User, user_id))
            outcomes["b"] = "ok"
        except HTTPException as exc:
            outcomes["b"] = exc.status_code
        finally:
            session_b.close()

    thread_b = threading.Thread(target=attempt_b)
    thread_b.start()
    session_a.commit()
    session_a.close()
    thread_b.join(timeout=30)

    assert outcomes["b"] == 403
    assert _load(worker_db, user_id).quota_used == 2


# --- API-level behavior -----------------------------------------------------


def test_url_creation_at_quota_403(client, auth_headers, enqueue_mock, data_dir, session):
    from sqlalchemy import select

    headers_a, _ = auth_headers
    user = session.scalars(select(User).where(User.email == "alice@example.com")).one()
    user.quota_jobs = 1
    user.quota_used = 1
    user.quota_date = date.today()
    session.commit()

    resp = client.post(
        "/api/jobs/url",
        json={"url": "https://www.youtube.com/watch?v=quota-full"},
        headers=headers_a,
    )
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "quota_exceeded"


def test_url_creation_daily_reset_succeeds(client, auth_headers, enqueue_mock, data_dir, session):
    """Stale period + used==cap: creation succeeds and the period resets to 1."""
    from sqlalchemy import select

    headers_a, _ = auth_headers
    user = session.scalars(select(User).where(User.email == "alice@example.com")).one()
    user.quota_jobs = 2
    user.quota_used = 2
    user.quota_date = _YESTERDAY
    session.commit()

    resp = client.post(
        "/api/jobs/url",
        json={"url": "https://www.youtube.com/watch?v=quota-reset"},
        headers=headers_a,
    )
    assert resp.status_code == 201, resp.text
    session.expire_all()
    user = session.scalars(select(User).where(User.email == "alice@example.com")).one()
    assert user.quota_used == 1
    assert user.quota_date == date.today()


def test_upload_creation_at_quota_403(client, auth_headers, enqueue_mock, data_dir, session):
    from sqlalchemy import select

    headers_a, _ = auth_headers
    user = session.scalars(select(User).where(User.email == "alice@example.com")).one()
    user.quota_jobs = 0
    user.quota_used = 0
    user.quota_date = date.today()
    session.commit()

    resp = client.post(
        "/api/jobs/upload",
        files={"file": ("clip.mp4", b"fake-video-bytes", "video/mp4")},
        headers=headers_a,
    )
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "quota_exceeded"


def test_enqueue_failure_refunds_quota_within_period(
    client, auth_headers, enqueue_mock, data_dir, session, monkeypatch
):
    """discard_job's refund: quota goes back when dispatch fails (same period)."""
    from sqlalchemy import select

    from backend.app import queue as queue_mod

    headers_a, _ = auth_headers

    def boom(task, *args, **kwargs):
        raise ConnectionError("redis down")

    monkeypatch.setattr(queue_mod, "enqueue", boom)
    resp = client.post(
        "/api/jobs/url",
        json={"url": "https://www.youtube.com/watch?v=refund"},
        headers=headers_a,
    )
    assert resp.status_code == 502
    session.expire_all()
    user = session.scalars(select(User).where(User.email == "alice@example.com")).one()
    assert user.quota_used == 0
