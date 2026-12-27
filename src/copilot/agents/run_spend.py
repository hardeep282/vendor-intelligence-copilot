"""Counts what one question costs, however that question ends.

Purpose : every paid step reports its cost here the moment the cost is known. When the question
          ends, the total is recorded once. That holds for a normal answer, for a failed step, and
          for a user who closes the page halfway. A cost that arrives after that (a specialist
          that ran past its time limit) is recorded on its own, so it isn't lost.
Inputs  : `record`, a function that takes a cost in USD. The orchestrator passes one that adds to
          the role's daily total and, for the web API, to the caller's own daily budget.
Outputs : calls to `record`. No LLM call and no file access of its own.

Before 27 Dec 2026 the cost was recorded from the finished result. A run nobody waited for has no
finished result, so its cost was never recorded and the spend caps read too low.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from threading import Lock


@dataclass
class RunSpend:
    """One per question. Safe to call from several specialists' threads at once."""

    record: Callable[[float], object]
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)
    _total: float = field(default=0.0, init=False)
    _closed: bool = field(default=False, init=False)

    def add(self, cost_usd: float) -> None:
        """Count one step. After `close()` the cost goes straight to `record`."""
        with self._lock:
            if not self._closed:
                self._total += cost_usd
                return
        if cost_usd > 0:
            self.record(cost_usd)

    def close(self) -> None:
        """Record the total. Only the first call does anything, so calling it twice is safe."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            total = self._total
        self.record(total)


__all__ = ["RunSpend"]
