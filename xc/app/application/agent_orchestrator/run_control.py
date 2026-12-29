"""Process-local operation locks. Control commands live in the run repository."""

from __future__ import annotations

import threading
from weakref import WeakValueDictionary

_LOCK = threading.RLock()
_OPERATION_LOCKS: WeakValueDictionary[str, threading.RLock] = WeakValueDictionary()


def run_operation_lock(run_id: str) -> threading.RLock:
    """Owners and waiters keep the same reentrant lock alive for this run."""
    with _LOCK:
        lock = _OPERATION_LOCKS.get(run_id)
        if lock is None:
            lock = _OPERATION_LOCKS[run_id] = threading.RLock()
        return lock


__all__ = ["run_operation_lock"]
