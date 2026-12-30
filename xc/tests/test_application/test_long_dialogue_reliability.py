"""A long conversation keeps confirmed facts and the same active id."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from app.application.ai_chat.active_conversation import (
    active_conversation_for,
    remember_active_conversation,
)
from app.application.ai_chat.dialogue_memory import enrich_model_messages


@pytest.fixture
def memory_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, dialogue_db) -> Path:
    monkeypatch.setenv("XCAGI_DIALOGUE_MEMORY_DIR", str(tmp_path))
    return tmp_path


def _ctx(conversation_id: str, turn: str, **extra: object) -> dict[str, object]:
    return {
        "local_user_id": 1,
        "tenant_id": 1,
        "conversation_id": conversation_id,
        "turn_id": turn,
        **extra,
    }


def test_restart_state_points_at_the_previous_conversation(memory_dir: Path, dialogue_db) -> None:
    from app.application.task_conversation_store import task_conversation_store
    from app.db.models import User

    task_conversation_store.prepare_revision(session_id="conv-kept", user_id=1)
    remember_active_conversation(
        _ctx("conv-kept", "9", session_id="private-auth-session"), conversation_id="conv-kept"
    )
    assert active_conversation_for(1, tenant_id="1") == "conv-kept"
    with dialogue_db.begin() as db:
        db.get(User, 1).tenant_id = 2
    task_conversation_store.prepare_revision(session_id="other", user_id=1)
    remember_active_conversation(_ctx("other", "1", tenant_id=2), conversation_id="other")
    assert active_conversation_for(1, tenant_id="1") == ""
    assert active_conversation_for(1, tenant_id="2") == "other"
    with dialogue_db.begin() as db:
        db.get(User, 1).tenant_id = 1
    assert active_conversation_for(1, tenant_id="1") == "conv-kept"
    assert active_conversation_for(1, tenant_id="") == ""
    assert all(
        "private-auth-session" not in path.read_text() for path in memory_dir.glob("*-active.json")
    )


def test_active_pointer_never_uses_an_authentication_session_as_conversation(memory_dir):
    from app.application.task_conversation_store import task_conversation_store

    token = "private-auth-session"
    task_conversation_store.prepare_revision(session_id=token, user_id=1)
    remember_active_conversation({"local_user_id": 1, "tenant_id": 1, "session_id": token})
    assert active_conversation_for(1, tenant_id="1") == ""
    assert list(memory_dir.glob("*-active.json")) == []


@pytest.mark.parametrize("interrupt_write", [False, True])
def test_active_pointer_private_publication_and_interrupted_write(
    memory_dir, monkeypatch, interrupt_write
):
    from app.application.ai_chat import active_conversation as active
    from app.application.task_conversation_store import task_conversation_store

    task_conversation_store.prepare_revision(session_id="private-pointer", user_id=1)
    publish = active.write_private
    observed = []

    def private_file(path, ciphertext):
        before = set(memory_dir.iterdir())
        if not interrupt_write:
            publish(path, ciphertext)
        elif os.name == "posix":
            # Limit the child only. Force a partial write followed by EFBIG.
            script = """
import errno, resource, signal, sys, xcagi_core
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
resource.setrlimit(resource.RLIMIT_FSIZE, (16, 16))
try:
    xcagi_core.write_private(sys.argv[1], sys.stdin.read())
except OSError as exc:
    assert exc.errno == errno.EFBIG or f"(os error {errno.EFBIG})" in str(exc), exc
else:
    raise AssertionError("partial write published")
"""
            result = subprocess.run(
                [sys.executable, "-B", "-c", script, path], input=ciphertext, text=True, capture_output=True
            )
            assert result.returncode == 0, result.stderr
        else:
            with pytest.raises(OSError):
                publish(memory_dir, ciphertext)
        assert set(memory_dir.iterdir()) == (before if interrupt_write else before | {path})
        observed.append(path)
        if interrupt_write:
            raise OSError("interrupted write")

    monkeypatch.setattr(active, "write_private", private_file)
    previous_mask = os.umask(0)
    try:
        remember_active_conversation(_ctx("private-pointer", "1"))
    finally:
        os.umask(previous_mask)
    assert len(observed) == 1 and observed[0].exists() != interrupt_write
    if interrupt_write:
        assert active_conversation_for(1, tenant_id="1") == ""
        assert list(memory_dir.glob("*-active.json")) == []
        return
    assert active_conversation_for(1, tenant_id="1") == "private-pointer"
    if os.name != "nt":
        assert stat.S_IMODE(next(memory_dir.glob("*-active.json")).stat().st_mode) == 0o600


def test_active_route_is_registered_before_the_session_path() -> None:
    from app.fastapi_routes.domains.conversation.conversation_routes import router
    from app.fastapi_routes.domains.conversation.history_routes import router as live_router

    paths = [getattr(route, "path", "") for route in router.routes]
    assert paths.index("/api/conversations/active") < paths.index("/api/conversations/{session_id}")
    live_paths = [getattr(route, "path", "") for route in live_router.routes]
    active = next(route for route in router.routes if route.path == "/api/conversations/active")
    live = next(route for route in live_router.routes if route.path == "/conversations/active")
    assert live.endpoint is active.endpoint
    assert live_paths.index("/conversations/active") < live_paths.index(
        "/conversations/{conversation_id}"
    )
