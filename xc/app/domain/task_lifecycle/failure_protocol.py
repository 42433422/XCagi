"""Failure facts and recovery decisions for the existing execution owners.

These helpers do not authorize an operation, schedule retries or verify effects.
Callers supply host-owned dispatch/read facts; persisted receipts keep their
original identity, attempt budget, approval and independent verification.
"""

from __future__ import annotations

import asyncio
import errno
import sqlite3
from typing import Any

from xcagi_core import exception_recovery, http_failure_kind, receipt_recovery

from app.domain.task_lifecycle.results import execution_result_envelopes
from app.utils.operational_errors import is_database_lock_error


def _fields(kind: str, action: str, outcome: str) -> dict[str, Any]:
    return {
        "failure_kind": kind,
        "recovery_action": action,
        "retryable": action == "retry",
        "outcome": outcome,
        "reconciliation_required": action == "reconcile",
    }


def _exception_kind(error: BaseException) -> str:
    if isinstance(error, asyncio.CancelledError):
        return "cancelled"
    if isinstance(error, PermissionError):
        return "authorization"
    if isinstance(error, (FileNotFoundError, IsADirectoryError, NotADirectoryError)):
        return "not_found"
    if isinstance(error, (ValueError, UnicodeError)):
        return "invalid_input"
    if isinstance(
        error,
        (TypeError, AttributeError, LookupError, RuntimeError, ArithmeticError, AssertionError),
    ):
        return "programming_error"
    status = getattr(error, "status_code", None)
    if type(status) is not int:
        status = getattr(getattr(error, "response", None), "status_code", None)
    if type(status) is int:
        return http_failure_kind(status)
    if isinstance(error, OSError):
        return "resource_exhausted" if error.errno in {errno.ENOSPC, errno.ENOMEM} else "transient"
    # Only known transport families grant safe read retries. Importing a model
    # SDK into the domain would couple this protocol to a second retry owner.
    if type(error).__module__.split(".")[0] in {"httpx", "httpx2"} and type(error).__name__ in {
        "ConnectError",
        "ConnectTimeout",
        "PoolTimeout",
        "ReadError",
        "ReadTimeout",
        "WriteError",
        "WriteTimeout",
        "RemoteProtocolError",
        "ProxyError",
        "NetworkError",
    }:
        return "transient"
    original = getattr(error, "orig", error)
    if is_database_lock_error(error):
        return "transient"
    code = getattr(original, "sqlite_errorcode", None)
    if isinstance(original, sqlite3.OperationalError) and type(code) is int:
        return (
            "transient"
            if code & 0xFF in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
            else "dependency_failure"
        )
    return "dependency_failure" if isinstance(error, ImportError) else "unclassified"


def failure_details(
    error: BaseException, *, read_only: bool, dispatched: bool = True, uncertain: bool = False
) -> dict[str, Any]:
    """Classify a caught exception without exposing its message or replaying it.

    A write handler may commit before raising any exception. Even a connection
    error inside that handler cannot prove that the whole action was unstarted.
    """
    return _fields(
        *exception_recovery(
            _exception_kind(error), bool(read_only), bool(dispatched), bool(uncertain)
        )
    )


def recovery_decision(result: dict[str, Any]) -> dict[str, Any]:
    """Project one normalized receipt; never infer replay safety from HTTP alone.

    Legacy unclassified failures remain eligible for an explicitly supplied
    repair policy. A retry flag is considered only after uncertainty, control
    waits, terminal failures and invalid contracts have been ruled out.
    """
    rows = list(execution_result_envelopes(result, include_execution=True))
    return _fields(*receipt_recovery(result, rows))
