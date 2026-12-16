"""Rate limiting and request-size caps.

In-process and deliberately simple: a fixed-window counter keyed on client address. This is
a demo deployment behind one or two replicas, and a Redis-backed limiter would be a dependency
bought for an availability problem that does not exist here. The limit that matters is on
`POST /api/plan`, because that is the endpoint that spends money - polling is cheap and a
limit there would break the UI's 500ms tick.

Said plainly rather than dressed up, because it is worth knowing what this does *not* do: with
more than one replica each keeps its own counter, so the effective limit is per-replica. For
the purpose it serves - stopping one client from starting fifty runs - that is sufficient, and
pretending otherwise would be the kind of claim this project avoids making.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from typing import Final

__all__ = ["MAX_BODY_BYTES", "RateLimit", "RateLimiter"]

MAX_BODY_BYTES: Final[int] = 64 * 1024
"""Largest accepted request body. A `PlanRequest` is well under a kilobyte; anything in the
tens of kilobytes is either a mistake or someone probing, and parsing it first to find out
is the expensive way to discover that."""


@dataclass(frozen=True)
class RateLimit:
    """How many requests, over how long."""

    max_requests: int = 10
    window_s: float = 60.0


@dataclass
class RateLimiter:
    """Sliding-window limiter keyed on an opaque client key.

    A deque of timestamps per key rather than a counter: a fixed window lets a client spend
    its whole allowance in the last second of one window and again in the first second of the
    next, which for an endpoint that starts paid work is exactly the burst worth stopping.
    """

    limit: RateLimit = field(default_factory=RateLimit)
    _hits: dict[str, deque[float]] = field(default_factory=dict)

    def check(self, key: str, *, now: float | None = None) -> float | None:
        """Record a hit. Returns `None` if allowed, or seconds to wait if refused.

        Returning the wait rather than a bool so the caller can send `Retry-After`: a client
        told only "no" retries immediately, which is how a refused burst becomes a tight loop.
        """
        at = now if now is not None else time.monotonic()
        window = self._hits.setdefault(key, deque())
        cutoff = at - self.limit.window_s
        while window and window[0] <= cutoff:
            window.popleft()
        if len(window) >= self.limit.max_requests:
            return max(0.0, window[0] + self.limit.window_s - at)
        window.append(at)
        return None

    def reset(self) -> None:
        self._hits.clear()
