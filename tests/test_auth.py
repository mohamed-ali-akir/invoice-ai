from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from invoice_ai.api.auth import LoginThrottle

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def test_parallel_attempts_cannot_exceed_the_limit() -> None:
    throttle = LoginThrottle(max_failures=5)
    with ThreadPoolExecutor(max_workers=16) as pool:
        allowed = list(pool.map(lambda _: throttle.attempt("alice", NOW), range(50)))
    assert sum(allowed) == 5


def test_success_clears_the_count_and_lockout_expires() -> None:
    throttle = LoginThrottle(max_failures=2)
    assert throttle.attempt("alice", NOW) and throttle.attempt("Alice", NOW)
    assert not throttle.attempt("alice", NOW)
    assert throttle.attempt("alice", NOW + timedelta(minutes=16))
    throttle.succeeded("alice")
    assert throttle.attempt("alice", NOW + timedelta(minutes=16))


def test_memory_stays_bounded_with_random_names() -> None:
    throttle = LoginThrottle(max_tracked=100)
    for i in range(1000):
        throttle.attempt(f"inconnu-{i}", NOW + timedelta(minutes=i))
    assert throttle.tracked() <= 100
