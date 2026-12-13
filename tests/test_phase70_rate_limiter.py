"""Tests for rate limiter."""

import pytest
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from rflow.rate_limiter import RateLimiter


@pytest.fixture
def limiter(tmp_path):
    db_path = str(tmp_path / "rate_limit_test.db")
    return RateLimiter(db_path=db_path, global_daily_limit=5, per_sender_daily_limit=3,
                       per_domain_daily_limit=2, min_delay_seconds=0)


def test_postgres_limiter_startup_does_not_open_sqlite(monkeypatch):
    def unexpected_sqlite(*args, **kwargs):
        pytest.fail("PostgreSQL locators must never open SQLite")

    monkeypatch.setattr("rflow.rate_limiter.sqlite3.connect", unexpected_sqlite)
    RateLimiter("pg:postgresql://localhost/example")


def test_can_send_initially(limiter):
    ok, reason = limiter.check_can_send("sender@example.com", "example.com")
    assert ok
    assert reason == "ok"


def test_record_send_increments(limiter):
    limiter.record_send("sender@example.com", "example.com")
    status = limiter.get_status()
    assert status["global_count"] == 1
    assert limiter.check_can_send("other", "other")[0]


def test_global_limit_enforced(limiter):
    for i in range(5):
        limiter.record_send(f"sender{i}@example.com", f"domain{i}.com")
    ok, reason = limiter.check_can_send("new@example.com", "new.com")
    assert not ok
    assert "Global daily limit" in reason


def test_sender_limit_enforced(limiter):
    for i in range(3):
        limiter.record_send("sender@example.com", f"domain{i}.com")
    ok, reason = limiter.check_can_send("sender@example.com", "newdomain.com")
    assert not ok
    assert "Sender daily limit" in reason


def test_domain_limit_enforced(limiter):
    limiter.record_send("sender1@example.com", "example.com")
    limiter.record_send("sender2@example.com", "example.com")
    ok, reason = limiter.check_can_send("sender3@example.com", "example.com")
    assert not ok
    assert "Domain daily limit" in reason


def test_pause_after_failures(limiter):
    for i in range(3):
        limiter.record_failure()
    assert limiter.is_paused()
    ok, reason = limiter.check_can_send("sender@example.com", "example.com")
    assert not ok
    assert "paused" in reason.lower()


def test_resume(limiter):
    for i in range(3):
        limiter.record_failure()
    limiter.resume()
    assert not limiter.is_paused()
    ok, _ = limiter.check_can_send("sender@example.com", "example.com")
    assert ok


def test_success_resets_failures(limiter):
    limiter.record_failure()
    limiter.record_failure()
    limiter.record_success()
    assert not limiter.is_paused()


def test_persistence(tmp_path):
    db_path = str(tmp_path / "persist_test.db")
    limiter1 = RateLimiter(db_path=db_path, global_daily_limit=5, min_delay_seconds=0)
    limiter1.record_send("sender@example.com", "example.com")
    # New instance should see the recorded send
    limiter2 = RateLimiter(db_path=db_path, global_daily_limit=5, min_delay_seconds=0)
    status = limiter2.get_status()
    assert status["global_count"] == 1


def test_concurrent_reservations_cannot_exceed_global_limit(limiter):
    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(
            lambda number: limiter.try_reserve(f"sender{number}", f"domain{number}"),
            range(20),
        ))
    assert sum(allowed for allowed, _ in results) == 5
    assert limiter.get_status()["global_count"] == 5
    assert not RateLimiter(limiter.db_path, global_daily_limit=5, min_delay_seconds=0).try_reserve(
        "another", "another",
    )[0]


def test_reservations_enforce_sender_domain_delay_and_pause(tmp_path):
    limiter = RateLimiter(
        str(tmp_path / "reserve.sqlite"), global_daily_limit=10,
        per_sender_daily_limit=1, per_domain_daily_limit=1, min_delay_seconds=0,
    )
    assert limiter.try_reserve("s1", "d1")[0]
    assert "Sender" in limiter.try_reserve("s1", "d2")[1]
    assert "Domain" in limiter.try_reserve("s2", "d1")[1]
    limiter.min_delay_seconds = 60
    assert "delay" in limiter.try_reserve("s2", "d2")[1]
    limiter.min_delay_seconds = 0
    for _ in range(3):
        limiter.record_failure()
    assert "paused" in limiter.try_reserve("s2", "d2")[1]
    limiter.resume()
    assert limiter.try_reserve("s2", "d2")[0]


def test_rolling_hourly_reservations_are_atomic_and_expire(tmp_path):
    limiter = RateLimiter(
        str(tmp_path / "hourly.sqlite"), global_daily_limit=100,
        per_sender_daily_limit=100, per_domain_daily_limit=100,
        min_delay_seconds=0, global_hourly_limit=3,
    )
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda number: limiter.try_reserve(f"s{number}", "d"), range(12)))
    assert sum(allowed for allowed, _ in results) == 3
    assert "hourly" in limiter.check_can_send("other", "other")[1]
    with sqlite3.connect(limiter.db_path) as connection:
        connection.execute(
            "UPDATE rate_limit_counters SET last_action_at=datetime('now','-61 minutes') "
            "WHERE counter_type='hour_attempt'"
        )
    assert limiter.try_reserve("other", "other")[0]


def test_recorded_sends_count_toward_configured_hourly_limit(tmp_path):
    limiter = RateLimiter(
        str(tmp_path / "hourly-record.sqlite"), global_hourly_limit=1,
        min_delay_seconds=0,
    )
    limiter.record_send("sender", "domain")
    assert "hourly" in limiter.try_reserve("other", "other")[1]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
