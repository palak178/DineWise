"""The rate limiter and the body cap.

Tested as a unit because the window arithmetic is where a limiter is wrong: an off-by-one in
the eviction loop either admits one request too many forever or evicts nothing and locks a
client out permanently, and neither shows up in a route test that sends eleven requests in one
millisecond.

Time is injected rather than slept, so these run instantly and the boundary cases are exact.
"""

from __future__ import annotations

import pytest

from dinewise.api.limits import MAX_BODY_BYTES, RateLimit, RateLimiter


@pytest.fixture
def limiter() -> RateLimiter:
    return RateLimiter(RateLimit(max_requests=3, window_s=60.0))


class TestTheAllowance:
    def test_requests_up_to_the_limit_are_allowed(self, limiter: RateLimiter) -> None:
        assert [limiter.check("a", now=0.0) for _ in range(3)] == [None, None, None]

    def test_the_next_one_is_refused(self, limiter: RateLimiter) -> None:
        for _ in range(3):
            limiter.check("a", now=0.0)
        assert limiter.check("a", now=0.0) is not None

    def test_the_refusal_says_how_long_to_wait(self, limiter: RateLimiter) -> None:
        """A client told only "no" retries immediately, which is how a refused burst becomes a
        tight loop against an endpoint that starts paid work."""
        for _ in range(3):
            limiter.check("a", now=10.0)
        wait = limiter.check("a", now=10.0)
        assert wait == pytest.approx(60.0)

    def test_the_wait_shrinks_as_the_window_advances(self, limiter: RateLimiter) -> None:
        for _ in range(3):
            limiter.check("a", now=0.0)
        assert limiter.check("a", now=50.0) == pytest.approx(10.0)

    def test_clients_are_counted_separately(self, limiter: RateLimiter) -> None:
        """One client must not be able to lock everyone else out."""
        for _ in range(3):
            limiter.check("a", now=0.0)
        assert limiter.check("b", now=0.0) is None


class TestTheWindowSlides:
    def test_an_expired_hit_is_evicted(self, limiter: RateLimiter) -> None:
        for _ in range(3):
            limiter.check("a", now=0.0)
        assert limiter.check("a", now=60.1) is None

    def test_a_hit_exactly_on_the_boundary_is_evicted(self, limiter: RateLimiter) -> None:
        """The eviction comparison is `<=`, so a hit at the exact window edge no longer counts.
        Getting this wrong by one is how a limiter admits one extra request in perpetuity."""
        limiter.check("a", now=0.0)
        limiter.check("a", now=0.0)
        limiter.check("a", now=0.0)
        assert limiter.check("a", now=60.0) is None

    def test_the_window_is_sliding_not_fixed(self, limiter: RateLimiter) -> None:
        """A fixed window lets a client spend the whole allowance in the last second of one
        window and again in the first second of the next - twice the limit across two seconds,
        which for this endpoint is exactly the burst worth stopping."""
        for _ in range(3):
            limiter.check("a", now=59.0)
        assert limiter.check("a", now=61.0) is not None, "two windows' worth went through"

    def test_old_hits_do_not_accumulate_forever(self, limiter: RateLimiter) -> None:
        """A deque that is appended to and never drained is a slow leak in a long-lived API
        process."""
        for tick in range(100):
            limiter.check("a", now=float(tick) * 30.0)
        assert len(limiter._hits["a"]) <= 3


class TestTheBodyCap:
    def test_the_cap_is_far_above_a_real_request_and_far_below_abuse(self) -> None:
        """A `PlanRequest` is well under a kilobyte. The cap has to leave generous headroom for
        a long `style_notes` while still refusing anything that is obviously not a
        questionnaire."""
        assert 8 * 1024 <= MAX_BODY_BYTES <= 1024 * 1024
