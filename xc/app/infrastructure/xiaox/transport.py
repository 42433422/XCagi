"""XCAGI Rust RPC over isolated runtime pipes. Only the MCP bridge grants business actions."""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import ipaddress
import json
import logging
import math
import os
import secrets
import sys
import tempfile
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import aclosing
from dataclasses import dataclass, field
from functools import partial, wraps
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from xcagi_core import (
    CODEX_PROTOCOL_VERSION,
    XIAOX_TOOL_NAMES,
    Compaction,
    RuntimeRouter,
    Sampling,
    TurnItems,
    TurnMessages,
    linux_reexec,
    notice_scope,
    project_notice,
    thread_binding,
    wire_config,
    wire_history,
    wire_turn,
)

from app.infrastructure.xiaox.launcher import (
    WindowsRuntimeJob,
    launch_arguments,
    runtime_environment,
    stop_owned_posix_group,
)
from app.utils.operational_errors import BOUNDARY_ERRORS

CODEX_SDK_VERSION = CODEX_PROTOCOL_VERSION  # Persisted receipt field for pre-migration tasks.
CODEX_RUNTIME_VERSION = "0.171.0"


logger = logging.getLogger(__name__)


class XiaoxTransportError(RuntimeError):
    """A stable adapter error; an unknown effect must be reconciled upstream."""

    def __init__(self, code: str, message: str, *, outcome_unknown: bool = False):
        super().__init__(message)
        self.code = code
        self.outcome_unknown = outcome_unknown


def _endpoint(value: str, *, loopback_only: bool) -> str:
    parsed = urlsplit(value)
    host = parsed.hostname or ""
    try:
        local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = False  # Do not trust DNS aliases, even "localhost".
    if (
        parsed.scheme not in {"https", "http"}
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or (parsed.scheme == "http" and not local)
        or (loopback_only and not local)
    ):
        raise ValueError("Xiaox endpoint must use an explicit approved HTTPS or loopback URL")
    return value.rstrip("/")


@dataclass(frozen=True)
class XiaoxTransportConfig:
    runtime_root: Path
    scope_id: str
    model: str
    provider_url: str
    provider_token: str = field(repr=False)
    mcp_url: str
    mcp_token: str = field(repr=False)
    context_window: int
    auto_compact_token_limit: int | None = None
    mcp_tools: tuple[str, ...] = XIAOX_TOOL_NAMES
    codex_bin: str | None = None
    timeout_seconds: float = 60.0
    turn_timeout_seconds: float = 180.0
    native_workspace: bool = False
    sampling_limits: tuple[int, int] | None = None
    read_window: Callable | None = field(default=None, repr=False, compare=False)
    request_fits_context: Callable[[str], bool] | None = field(default=None, repr=False, compare=False)
    _policy: str = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not Path(self.runtime_root).is_absolute():
            raise ValueError("Xiaox runtime_root must be absolute")
        if any(
            not isinstance(v, str) or not v.strip() or "\0" in v
            for v in (self.scope_id, self.model, self.provider_token, self.mcp_token)
        ):
            raise ValueError("Xiaox requires an explicit scope, model and scoped credentials")
        if self.sampling_limits is not None:
            if self.native_workspace and (sys.platform not in {"darwin", "linux"} or self.codex_bin is not None):
                raise ValueError("Workspace sampling requires the pinned sandbox")
            if len(self.sampling_limits) != 2 or any(
                type(v) is not int or v <= 0 for v in self.sampling_limits
            ):
                raise ValueError("Invalid scoped sampling policy")
            _endpoint(self.mcp_url, loopback_only=True)
        # Freeze exactly the tool list checked by the native launcher.
        object.__setattr__(self, "mcp_tools", tuple(self.mcp_tools or ()))
        sizes = (self.context_window, self.auto_compact_token_limit)
        if self.context_window is None or any(type(n) is not int or n < 0 for n in sizes if n is not None):
            raise ValueError("Xiaox context sizes must be unsigned integers")
        policy = wire_config(
            self.model, self.context_window, self.auto_compact_token_limit,
            _endpoint(self.provider_url, loopback_only=True),
            _endpoint(self.mcp_url, loopback_only=False), self.mcp_tools,
            None if self.sampling_limits and not self.native_workspace else self.native_workspace,
        )
        object.__setattr__(self, "_policy", policy)
        for value in (self.timeout_seconds, self.turn_timeout_seconds):
            if not math.isfinite(value) or value <= 0:
                raise ValueError("Xiaox timeouts must be positive and finite")


def _write_private(path: Path, text: str) -> None:
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".xiaox-write-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


class _RuntimeClient:
    """The host owns launch policy and isolation. Rust owns the process and pipes."""

    def __init__(self, plan, plan_path):
        if sys.platform == "win32":
            _write_private(plan_path, json.dumps(plan))
            self._router, self._proc = RuntimeRouter.start(launch_arguments(plan_path), plan["workspace"])
        else:
            self._router, self._proc = RuntimeRouter.start(
                [str(Path(plan["binary"]).resolve(strict=True))], plan["workspace"], runtime_environment(plan)
            )

    def request(self, method, params):
        try:
            inbox = self._router.request(method, json.dumps(params, allow_nan=False))
        except (ValueError, TypeError, OSError):
            self._router.close()
            raise
        return json.loads(inbox.receive())["result"]

    def unsubscribe(self):
        self._router.unsubscribe()

    def next_notification(self, subscription):
        try:
            return json.loads(subscription.receive())
        except ValueError as exc:
            raise XiaoxTransportError(
                "xiaox_invalid_event", "Invalid runtime event", outcome_unknown=True
            ) from exc


def _close_runtime_client(client, job: WindowsRuntimeJob | None = None) -> None:
    process, client._proc = client._proc, None
    if client._router.close():
        logger.warning("Runtime reader stopped before EOF")
    try:
        if job is not None:
            job.close()
        elif process is not None:
            # Signal only the owned private session, before reaping its leader.
            stop_owned_posix_group(process)
    finally:
        if process is not None:
            process.finish()


class XiaoxTransport:
    """One scoped thread; no automatic turn retry, business replay or fallback."""

    def __init__(self, config: XiaoxTransportConfig):
        self.config = config
        scope_hash = hashlib.sha256(config.scope_id.encode()).hexdigest()
        runtime_root = Path(config.runtime_root)
        legacy_dir = runtime_root / scope_hash
        try:
            use_legacy = os.name != "nt" and legacy_dir.exists()
        except OSError:
            use_legacy = False
        self.runtime_dir = legacy_dir if use_legacy else runtime_root / scope_hash[:24]
        self.workspace = self.runtime_dir / "workspace"
        self.thread_id = ""
        self.turn_id = ""
        self._client: Any = None
        self._job: WindowsRuntimeJob | None = None
        self._streaming = False
        self._scope_hash = scope_hash
        self._sampling_open = False
        self._sampler: Sampling | None = None
        self._workspace = None

    def _prepare(self, binary: Path | None = None) -> Path:
        for directory in (self.runtime_dir, self.workspace, self.runtime_dir / "tmp"):
            if directory.is_symlink():
                raise XiaoxTransportError(
                    "xiaox_scope_invalid", "Runtime directory is not isolated"
                )
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not self.config._policy:
            return self.runtime_dir / "launch.json"
        policy = self.config._policy
        if self.config.native_workspace:
            if sys.platform == "darwin":
                # Codex Seatbelt adds implicit global scratch grants even for :minimal.
                policy = "".join(
                    f'permissions.xcagi-task.filesystem."{path}" = "none"\n'
                    for path in ("/private/tmp", "/private/var/tmp")
                ) + policy
            if binary is not None and (sys.platform == "linux" or self.config.sampling_limits):
                policy = linux_reexec(str(binary)) + policy
        _write_private(self.runtime_dir / "config.toml", policy)
        return self.runtime_dir / "launch.json"

    async def __aenter__(self) -> XiaoxTransport:
        try:
            if CODEX_PROTOCOL_VERSION != CODEX_RUNTIME_VERSION:
                raise XiaoxTransportError("xiaox_sdk_version_mismatch", "Runtime protocol mismatch")
            if self.config.sampling_limits and not self.config.native_workspace:
                self._prepare()
                self._sampling_open = True
                return self
            binary = self.config.codex_bin
            if binary is None:
                bundled = importlib.import_module("codex_cli_bin")
                installed_path = bundled.bundled_codex_path()
                if not isinstance(installed_path, Path):
                    raise XiaoxTransportError(
                        "xiaox_runtime_unavailable", "Pinned Xiaox runtime is unavailable"
                    )
                binary = str(installed_path)
            binary_path = Path(binary)
            if not binary_path.is_absolute() or not binary_path.is_file():
                raise XiaoxTransportError(
                    "xiaox_runtime_unavailable", "Pinned Xiaox runtime is unavailable"
                )
            if sys.platform == "linux" or self.config.sampling_limits:
                binary_path = binary_path.resolve(strict=True)
            plan_path = self._prepare(binary_path)
            if self.config.sampling_limits:
                from xcagi_core import WorkspaceSession

                self._workspace = WorkspaceSession(binary_path, self.runtime_dir, self._scope_hash)
                self._sampling_open = True
                return self
            if sys.platform == "win32":
                self._job = WindowsRuntimeJob()
            self._client = _RuntimeClient(
                {
                    "binary": str(binary_path),
                    "state_dir": str(self.runtime_dir),
                    "workspace": str(self.workspace),
                    "provider_token": self.config.provider_token,
                    "mcp_token": self.config.mcp_token,
                    "job_name": self._job.name if self._job is not None else None,
                },
                plan_path,
            )
            if not await self._call(self._client._router.handshake, self.config.native_workspace):
                raise XiaoxTransportError(
                    "xiaox_runtime_version_mismatch", "Pinned Xiaox runtime is required"
                )
            return self
        except ImportError:
            await self.close()
            raise XiaoxTransportError(
                "xiaox_runtime_unavailable", "Install the pinned Xiaox runtime"
            ) from None
        except (XiaoxTransportError, asyncio.CancelledError):
            await self.close()
            raise
        except BOUNDARY_ERRORS:
            await self.close()
            raise XiaoxTransportError(
                "xiaox_start_failed", "Xiaox runtime could not be started"
            ) from None
        finally:
            (self.runtime_dir / "launch.json").unlink(missing_ok=True)

    async def __aexit__(self, *_exc: Any) -> None:
        await self.close()

    async def _call(
        self,
        fn: Callable,
        *args: Any,
        outcome_unknown: bool = False,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> Any:
        @wraps(fn)
        def invoke() -> Any:
            # StopIteration cannot safely cross an asyncio Future on all supported
            # Python versions. Normalize EOF inside the worker, not after await.
            try:
                return fn(*args, **kwargs)
            except (StopIteration, EOFError) as exc:
                raise XiaoxTransportError(
                    "xiaox_connection_lost",
                    "Xiaox transport reached EOF",
                    outcome_unknown=outcome_unknown,
                ) from exc

        try:
            async with asyncio.timeout(timeout or self.config.timeout_seconds):
                return await asyncio.to_thread(invoke)
        except TimeoutError:
            raise XiaoxTransportError(
                "xiaox_timeout", "Xiaox request timed out", outcome_unknown=outcome_unknown
            ) from None
        except XiaoxTransportError:
            raise
        except BOUNDARY_ERRORS as exc:
            code = (
                "xiaox_connection_lost"
                if isinstance(exc, ConnectionError)
                else "xiaox_request_failed"
            )
            logger.warning(
                "Xiaox runtime call failed: %s: %s", type(exc).__name__, exc, exc_info=True
            )
            raise XiaoxTransportError(
                code, "Xiaox runtime request failed", outcome_unknown=outcome_unknown
            ) from None

    def _subscribe(self):
        client = self._client
        if client is None or not self.thread_id or self._streaming:
            raise XiaoxTransportError("xiaox_session_invalid", "No idle scoped thread")
        # Compaction and ordinary turns can both emit events before the ACK.
        subscription = client._router.subscribe()
        self._streaming = True
        return client, subscription

    async def _next_notice(self, client, subscription, project):
        # The turn deadline, not the short RPC timeout, covers real model latency.
        notice = await self._call(
            client.next_notification, subscription, timeout=self.config.turn_timeout_seconds, outcome_unknown=True
        )
        if notice is None:
            raise XiaoxTransportError("xiaox_connection_lost", "Notification EOF", outcome_unknown=True)
        return self._project(project, notice)

    @staticmethod
    def _project(project, notice):
        try:
            return project(notice["method"], notice["params"])
        except (TypeError, ValueError) as exc:
            code = str(exc) if isinstance(exc, ValueError) else "xiaox_invalid_event"
            raise XiaoxTransportError(code, "Invalid runtime notification", outcome_unknown=True) from exc

    async def start_thread(
        self, *, developer_instructions: str = "", history: list[dict[str, str]] | None = None
    ) -> str:
        return await self._open_thread(None, developer_instructions, history)

    async def resume_thread(
        self, thread_id: str, *, developer_instructions: str | None = None
    ) -> str:
        if not isinstance(thread_id, str) or not thread_id.strip():
            raise XiaoxTransportError("xiaox_scope_mismatch", "Missing original thread")
        return await self._open_thread(thread_id, developer_instructions)

    async def _open_thread(self, resume, instructions, history=None) -> str:
        if self._sampling_open and not self.thread_id:
            return await self._open_sampling(resume, instructions, history)
        if self._client is None or self.thread_id:
            raise XiaoxTransportError("xiaox_session_invalid", "Open one thread per runtime session")
        path = self.runtime_dir / "binding.json"
        cwd, model, native = str(self.workspace), self.config.model, self.config.native_workspace
        thread_id = await self._call(
            self._client._router.open_thread, (cwd, model, native), (self._scope_hash, path),
            instructions, resume, XiaoxTransportError,
        )
        if history:
            await self._call(self._client.request, "thread/inject_items", wire_history(thread_id, history))
        if resume is None:
            _write_private(path, json.dumps(thread_binding(self._scope_hash, thread_id, model, native)))
        self.thread_id = thread_id
        return thread_id

    def _checkpoint(self, snapshot: str) -> None:
        if any(token in snapshot for token in (self.config.provider_token, self.config.mcp_token)):
            raise XiaoxTransportError("xiaox_history_invalid", "Credential in thread history")
        _write_private(self.runtime_dir / "binding.json", snapshot)

    async def _open_sampling(self, resume, instructions, history):
        from .sampling_io import list_tools

        path = self.runtime_dir / "binding.json"
        thread = resume or "xcagi-" + secrets.token_hex(16)
        if path.is_symlink() or not thread.startswith("xcagi-") or bool(resume) != path.is_file():
            raise XiaoxTransportError("xiaox_scope_mismatch", "Missing or conflicting thread binding")
        options = {"items": wire_history(thread, history)["items"] if history else [],
                   "workspace": self._workspace is not None}
        try:
            snapshot = path.read_text(encoding="utf-8") if resume else None
            options["tools"] = await list_tools(self.config)
            sampler = Sampling(self._scope_hash, thread, self.config.model, instructions or "", json.dumps(options), snapshot)
            if not resume:
                self._checkpoint(sampler.snapshot())
        except (ValueError, OSError) as exc:
            raise XiaoxTransportError("xiaox_history_invalid", "Invalid scoped history") from exc
        self._sampler, self.thread_id = sampler, thread
        return thread

    def _check_turn(self, deadline):
        if not self._sampling_open:
            raise XiaoxTransportError("xiaox_interrupted", "Sampling was interrupted", outcome_unknown=True)
        # timeout_at only cancels on a loop tick. A buffered stream can remain synchronous.
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError

    async def _native_turn(self, inputs=None):
        """Keep a single deadline, including tool waits, without cancelling the event consumer."""
        sampler = self._sampler
        if sampler is None or self._streaming or not self._sampling_open:
            raise XiaoxTransportError("xiaox_session_invalid", "No idle scoped thread")
        self._streaming = True
        self.turn_id = secrets.token_hex(16)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.config.turn_timeout_seconds
        committed = False
        observations = TurnItems()
        try:
            async with aclosing(self._exchange(sampler, inputs, deadline, observations)) as events:
                while True:
                    self._check_turn(deadline)
                    async with asyncio.timeout_at(deadline):
                        event = await anext(events)
                    self._check_turn(deadline)
                    if isinstance(event, str):
                        self._checkpoint(event)
                        committed = True
                        break
                    yield event
            if inputs is None:
                yield {"thread_id": self.thread_id, "turn_id": self.turn_id}
            else:
                terminal = {"id": self.turn_id, "status": "completed", "items": []}
                yield project_notice(self.thread_id, self.turn_id, observations,
                                     "turn/completed", {"threadId": self.thread_id, "turn": terminal})
        except TimeoutError as exc:
            raise XiaoxTransportError("xiaox_timeout", "Native turn timed out", outcome_unknown=True) from exc
        except (ValueError, OSError) as exc:
            code = str(exc)
            if inputs is None:
                code = "xiaox_compaction_failed"
            elif not code.isascii() or not code.isidentifier() or len(code) > 96:
                code = "xiaox_request_failed"
            raise XiaoxTransportError(code, "Native sampling failed", outcome_unknown=True) from exc
        finally:
            self.turn_id = ""
            self._streaming = False
            if not committed:
                await self.close()

    async def _exchange(self, sampler, inputs, deadline, observations):
        from .sampling_io import call_tools, model_lines

        if inputs is None:
            body = sampler.compact_request(self.turn_id, self.config.sampling_limits[0])
            async with aclosing(model_lines(self.config, body)) as lines:
                async for line in lines:
                    sampler.push(line)
            yield sampler.compact_result()
            return
        project = partial(project_notice, self.thread_id, self.turn_id, observations)
        sampler.start(self.turn_id, *self.config.sampling_limits, *inputs)
        yield self._event("turn/started", {"threadId": self.thread_id,
                                           "turn": {"id": self.turn_id, "status": "inProgress"}})
        window = ()
        while True:
            self._check_turn(deadline)
            if self.config.request_fits_context is None:
                kind, data = sampler.poll(*window)
            else:
                kind, data = sampler.poll(*window, fits_context=self.config.request_fits_context)
            if kind == "sample":
                async with aclosing(model_lines(self.config, data)) as lines:
                    async for line in lines:
                        self._check_turn(deadline)
                        for notice in sampler.push(line):
                            if event := self._project(project, json.loads(notice)):
                                yield event
                window = ()
                if sampler.eof() and self.config.read_window:
                    window = await asyncio.to_thread(self.config.read_window, self.config.mcp_token)
            elif kind == "notify":
                if event := self._project(project, json.loads(data)):
                    yield event
            elif kind in {"mcp", "mcp_batch"}:
                commands = json.loads(data)
                await call_tools(self.config, [commands] if kind == "mcp" else commands, sampler)
            elif kind == "workspace" and self._workspace is not None:
                remaining = int((deadline - asyncio.get_running_loop().time()) * 1000)
                if remaining < 1:
                    raise TimeoutError
                await asyncio.to_thread(self._workspace.execute, sampler, remaining)
            elif kind == "checkpoint":
                yield data
                return
            else:
                raise XiaoxTransportError("xiaox_session_invalid", "Unexpected sampling operation")

    async def _read_terminal_turn(self, turn_id: str) -> dict[str, Any] | None:
        """Read the original scoped turn, never start a second execution."""
        timeout = min(self.config.timeout_seconds, 5.0)
        read = self._client._router.terminal_read(timeout)
        try:
            return await self._call(
                read.receive, self.thread_id, turn_id, XiaoxTransportError,
                timeout=timeout, outcome_unknown=True,
            )
        except XiaoxTransportError as exc:
            if exc.code == "xiaox_scope_mismatch":
                raise
            return None
        finally:
            read.close()

    def _event(self, method, payload, **extra):
        return dict(method=method, thread_id=self.thread_id, turn_id=self.turn_id, payload=payload, **extra)

    def _readback_items(self, turn: dict[str, Any], observations: TurnItems):
        """Recover observed items only from the full original native terminal turn."""
        for index in observations.readback_indices(self.turn_id, turn):
            item = turn["items"][index]
            identity = item["id"]
            payload = {"threadId": self.thread_id, "turnId": self.turn_id, "item": item}
            yield self._event("item/completed", payload, item_id=identity, observation_source="native_snapshot")
            observations.finish(identity)

    def _terminal_readback_events(
        self, terminal: dict[str, Any], observations: TurnItems
    ) -> Iterator[dict[str, Any]]:
        """Project the original native terminal and only its observed items."""
        event = project_notice(
            self.thread_id, self.turn_id, observations, "turn/completed",
            {"threadId": self.thread_id, "turn": terminal},
        )
        event["observation_source"] = "native_snapshot"
        yield event
        yield from self._readback_items(terminal, observations)

    async def stream_turn(
        self,
        text: str | None,
        *,
        goal_feedback: str | None = None,
        output_schema: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        if self.config.sampling_limits:
            inputs = (text, goal_feedback, json.dumps(output_schema) if output_schema is not None else None)
            async with aclosing(self._native_turn(inputs)) as stream:
                async for event in stream:
                    yield event
            return
        params = wire_turn(self.thread_id, text, goal_feedback, output_schema)
        client, subscription = self._subscribe()
        completed = False
        observations = TurnItems()
        try:
            async with asyncio.timeout(self.config.turn_timeout_seconds):
                result = await self._call(
                    client.request, "turn/start", params,
                    outcome_unknown=True,
                )
                payload = {"threadId": self.thread_id, "turn": result["turn"]}
                try:
                    self.turn_id = notice_scope(self.thread_id, "", payload)
                except (TypeError, ValueError) as exc:
                    raise XiaoxTransportError(
                        "xiaox_invalid_event", "Runtime started an invalid turn", outcome_unknown=True
                    ) from exc
                project = partial(project_notice, self.thread_id, self.turn_id, observations)
                yield self._event("turn/started", payload)
                while True:
                    try:
                        event = await self._next_notice(client, subscription, project)
                    except XiaoxTransportError as exc:
                        if exc.code not in {"xiaox_connection_lost", "xiaox_request_failed", "xiaox_timeout"}:
                            raise
                        terminal = await self._read_terminal_turn(self.turn_id)
                        if terminal is None:
                            raise
                        completed = True
                        for recovered in self._terminal_readback_events(terminal, observations):
                            yield recovered
                        break
                    if event is None:
                        continue
                    if event["method"] == "turn/completed":
                        turn = event["payload"]["turn"]
                        # Persist the authenticated terminal before any optional
                        # readback can block, fail, or be cancelled by the host.
                        completed = True
                        yield event
                        if event["terminal_readback_pending"]:
                            for recovered in self._readback_items(turn, observations):
                                yield recovered
                            if observations.unsettled():
                                terminal = await self._read_terminal_turn(self.turn_id)
                                if terminal and terminal["status"] == turn["status"]:
                                    for recovered in self._readback_items(terminal, observations):
                                        yield recovered
                        break
                    yield event
        except TimeoutError:
            # The authenticated terminal was already delivered. A timeout while
            # backfilling optional items is equivalent to unavailable readback:
            # unresolved items remain pending, but the native terminal cannot
            # be downgraded to an unknown turn or trigger a second execution.
            if completed:
                return
            # The execution deadline may expire just after the native turn settles.
            # Outside that deadline, allow only the existing bounded read of the
            # original turn, never another turn/start or a business replay.
            if self.turn_id:
                terminal = await self._read_terminal_turn(self.turn_id)
                if terminal is not None:
                    completed = True
                    for recovered in self._terminal_readback_events(terminal, observations):
                        yield recovered
                    return
            raise XiaoxTransportError(
                "xiaox_timeout", "Xiaox turn timed out", outcome_unknown=True
            ) from None
        finally:
            client.unsubscribe()
            self._streaming = False
            if not completed:
                await self.close()
            self.turn_id = ""

    async def _close_workspace(self):
        workspace, self._workspace = self._workspace, None
        if workspace is not None:
            await asyncio.to_thread(workspace.close)

    async def interrupt(self) -> None:
        if self.turn_id:
            self._sampling_open = False
            await self._close_workspace()
        if self._client is not None and self.turn_id:
            await self._call(
                self._client.request, "turn/interrupt",
                {"threadId": self.thread_id, "turnId": self.turn_id}, outcome_unknown=True
            )

    @property
    def process_id(self) -> int | None:
        if self._sampling_open:
            return os.getpid()
        process = getattr(self._client, "_proc", None)
        return process.pid if process is not None and process.poll() is None else None

    async def compact_thread(self) -> dict[str, str]:
        """Force compaction and observe completion, not merely its ACK."""
        if self.config.sampling_limits:
            async with aclosing(self._native_turn()) as stream:
                return await anext(stream)
        client, subscription = self._subscribe()
        project = Compaction(self.thread_id).notice
        completed = False
        try:
            async with asyncio.timeout(self.config.turn_timeout_seconds):
                await self._call(client.request, "thread/compact/start", {"threadId": self.thread_id}, outcome_unknown=True)
                while (receipt := await self._next_notice(client, subscription, project)) is None:
                    pass
                completed = True
                return receipt
        except TimeoutError:
            raise XiaoxTransportError(
                "xiaox_timeout",
                "Runtime compaction completion was not observed",
                outcome_unknown=True,
            ) from None
        finally:
            self._streaming = False
            if not completed:
                await self.close()  # Wake the subscriber before removing its route.
            client.unsubscribe()

    async def close(self) -> None:
        self._sampling_open = False
        self._sampler = None
        await self._close_workspace()
        client, self._client = self._client, None
        job, self._job = self._job, None
        if client is not None:
            await asyncio.to_thread(_close_runtime_client, client, job)
        elif job is not None:
            job.close()
        (self.runtime_dir / "launch.json").unlink(missing_ok=True)


def verify_packaged_runtime() -> None:
    """Launch and initialize the real CLI without requesting any model response.

    Run through the same isolated launcher as production, including the frozen
    executable branch. This proves packaging/protocol startup, not provider or
    business qualification; it cannot write a qualification receipt.
    """
    messages = TurnMessages()
    messages.complete("final", "XCAGI", "final_answer", True)
    messages.complete("late", "draft", "partial_answer", True)
    terminal = {"threadId": "t", "turn": {"id": "a", "status": "completed"}}
    event = project_notice("t", "a", TurnItems(), "turn/completed", terminal)
    if messages.response() != "XCAGI" or event["turn_id"] != "a" or event["terminal_readback_pending"]:
        raise RuntimeError("XCAGI native turn probe failed")
    with tempfile.TemporaryDirectory(prefix="xcagi-xiaox-probe-") as temporary:
        config = XiaoxTransportConfig(
            runtime_root=Path(temporary).resolve(),
            scope_id="packaged-protocol-probe",
            model="packaging-probe-no-model-call",
            provider_url="http://127.0.0.1:1/v1",
            provider_token=secrets.token_urlsafe(32),
            mcp_url="http://127.0.0.1:1/mcp",
            mcp_token=secrets.token_urlsafe(32),
            context_window=32768,
            # Retain the transport's bounded default for cold frozen/Rosetta
            # startup. This probe initializes the protocol, never a model turn.
        )

        async def initialize() -> None:
            runtime = XiaoxTransport(config)
            try:
                async with runtime:
                    pass
            finally:
                diagnostic = runtime.runtime_dir / "launcher-status.json"
                if diagnostic.is_file():
                    print(
                        "[frozen-runtime-probe] launcher " + diagnostic.read_text(encoding="utf-8"),
                        file=sys.stderr,
                        flush=True,
                    )

        asyncio.run(initialize())
    print(f"[frozen-runtime-probe] XCAGI RPC/CLI {CODEX_RUNTIME_VERSION} initialize OK")


def execute_queued_runtime(repository: Any, execution: Any, owner: str) -> dict[str, Any]:
    import copy
    import logging

    from app.application.agent_runtime.gateway import _failure
    from app.domain.task_lifecycle.adapters import AGENT_TERMINAL_STATES
    from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
    from app.infrastructure.xiaox.queued_runtime import (
        _ClaimedRuntimeRepository,
        _execute_queued_runtime,
        _return_queue_result,
    )
    from app.utils.operational_errors import RECOVERABLE_ERRORS

    logger = logging.getLogger(__name__)
    try:
        result = _execute_queued_runtime(repository, execution, owner)
    except XiaoxBindingError as exc:
        code, message = exc.code, str(exc)
        result = _failure(code, message, run_id=execution.run_id)
        result["execution_state"] = code if code in {"paused", "cancelled"} else "blocked"
        if code == "reconciliation_required":
            result.update(execution_state="unknown", reconciliation_required=True)

        def blocked(run: Any, metadata: dict[str, Any]) -> None:
            if run.status in AGENT_TERMINAL_STATES:
                return
            if run.status != "paused":
                run.status = "blocked"
                run.error = message
                run.final_output["xiaox_result"] = copy.deepcopy(result)
            key = (run.metadata.get("_xiaox_queued_request") or {}).get("request_key", "")
            if key in (run.metadata.get("runtime_requests") or {}):
                _return_queue_result(run, key, result)
            if result.get("reconciliation_required"):
                run.metadata.update(
                    non_retryable=True, recovery={"state": "manual_reconciliation_required"}
                )
            metadata.update(revoked=True, coordinator_active=False, close_reason=code)

        XiaoxBindingStore(_ClaimedRuntimeRepository(repository, execution, owner)).update(
            execution.run_id, blocked
        )
    from app.application.agent_orchestrator.resume_transaction import unresolved_effects
    from app.db.models.agent import AgentRunRecord

    claimed = _ClaimedRuntimeRepository(repository, execution, owner)
    with claimed.transaction() as db:
        record = db.get(AgentRunRecord, execution.run_id)
        current = claimed._record_to_run(record) if record is not None else None
        if current is not None:
            unresolved_effects(db, current, clear_confirmed=True)
    try:
        run = repository.get(execution.run_id)
    except RECOVERABLE_ERRORS:
        logger.warning("queued runtime receipt could not be read for chat history", exc_info=True)
        return result
    if run is not None:
        context = run.metadata.get("runtime_context") or {}
        pending = run.metadata.get("_xiaox_queued_request") or {}
        original = (run.metadata.get("runtime_requests") or {}).get(pending.get("request_key"), {})
        if (context.get("session_id") or context.get("conversation_id")) and not context.get(
            "parent_run_id"
        ):
            from app.application.ai_chat.conversation_history import reconcile_queued_chat_reply

            reconcile_queued_chat_reply(
                context, str(original.get("turn_id") or ""), run.run_id, run=run
            )
    return result
