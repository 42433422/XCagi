"""Backward-compatible rate-limiter implementations kept outside the core path."""

from __future__ import annotations

import sys
import time
import warnings
from threading import RLock

from xcagi_core import RequestWindows


class SlidingWindowCounter:
    """Deprecated sliding-window counter retained for external callers."""

    def __init__(self, window_size: float = 1.0):
        warnings.warn(
            "SlidingWindowCounter is deprecated and memory-inefficient; use TokenBucket instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        self._window = RequestWindows(window_size, 1)
        self._lock = RLock()

    def add(self) -> int:
        with self._lock:
            return self._window.sample(time.time(), "", sys.maxsize)[1]

    def count(self) -> int:
        with self._lock:
            return self._window.sample(time.time(), "", None)[1]

    def reset(self) -> None:
        with self._lock:
            self._window.clear()
