"""Budgeted process groups for workbook recalculation. Employee claims live in AgentRun."""

from __future__ import annotations

import math
import os
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass

from app.application.tool_execution_deadline import remaining_invocation_seconds


class ToolNotStarted(TimeoutError):
    """The trusted budget expired before any worker was spawned."""


class ProcessLimitsUnavailable(RuntimeError):
    """A requested child resource boundary could not be established."""


@dataclass(frozen=True)
class ProcessLimits:
    cpu_seconds: int
    address_space_bytes: int
    file_size_bytes: int
    open_files: int = 256


def _limited_command(command, limits: ProcessLimits):
    # prlimit applies limits before exec without a preexec_fn in a threaded host.
    # These are per-process/per-file limits, not aggregate PID or cgroup limits.
    limiter = shutil.which("prlimit") if sys.platform == "linux" else None
    if limiter is None:
        raise ProcessLimitsUnavailable("Linux prlimit is required for bounded execution")
    import resource

    options = (
        ("cpu", resource.RLIMIT_CPU, limits.cpu_seconds),
        ("as", resource.RLIMIT_AS, limits.address_space_bytes),
        ("fsize", resource.RLIMIT_FSIZE, limits.file_size_bytes),
        ("nofile", resource.RLIMIT_NOFILE, limits.open_files),
    )
    bounded = [limiter]
    try:
        for name, kind, cap in options:
            if type(cap) is not int or cap <= 0:
                raise ValueError("invalid child resource limit")
            inherited = resource.getrlimit(kind)
            effective = min(
                [cap, *(value for value in inherited if value != resource.RLIM_INFINITY)]
            )
            bounded.append(f"--{name}={effective}:{effective}")
    except (OSError, ValueError) as exc:
        raise ProcessLimitsUnavailable("cannot establish inherited child limits") from exc
    return [*bounded, "--", *command]


def run_process(command, *, input, cwd, timeout, env=None, limits: ProcessLimits | None = None):
    """Reap the process group on timeout/interruption; effects remain unknown."""
    budget = remaining_invocation_seconds(math.inf if timeout is None else timeout)
    if budget <= 0:
        raise ToolNotStarted("invocation budget expired before process start")
    if limits is not None:
        command = _limited_command(command, limits)
        if not remaining_invocation_seconds(budget):
            raise ToolNotStarted("invocation budget expired while preparing process limits")
    with subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=cwd,
        env=env,
        start_new_session=True,
    ) as process:
        completed = False
        try:
            # Charge setup and spawn time to the same trusted parent deadline.
            budget = remaining_invocation_seconds(budget)
            stdout, stderr = process.communicate(
                input=input, timeout=budget if math.isfinite(budget) else None
            )
            completed = True
            return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
        finally:
            if not completed:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.communicate()
