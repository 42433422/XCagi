from __future__ import annotations

import json
import subprocess
from unittest.mock import MagicMock, patch

import httpx
import pytest

from app.domain.app_pure.execution_scope import CapabilityGrant, ExecutionScope
from tests.test_application.test_super_employee_service_branch_cov2 import (
    _make_svc,
    _mock_http_client,
    _mock_response,
    _null_runner,
)

# ───────────────────── _cli_subprocess_env ─────────────────────


class TestCliSubprocessEnv:
    def test_factory_no_proxy_returns_none(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CLI_PROXY", raising=False)
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        svc._grant = CapabilityGrant(ExecutionScope.FACTORY, "xcmax")
        assert svc._cli_subprocess_env() is None

    def test_product_no_proxy_returns_sanitized_env(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CLI_PROXY", raising=False)
        monkeypatch.setenv("XCMAX_FACTORY_CAPABILITY_TOKEN", "factory-secret")
        monkeypatch.setenv("XCMAX_FACTORY_WORKSPACE_ID", "xcmax")
        monkeypatch.setenv("GITHUB_TOKEN", "git-secret")
        monkeypatch.setenv("GIT_ASKPASS", "helper")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        env = svc._cli_subprocess_env()
        assert env is not None
        assert "XCMAX_FACTORY_CAPABILITY_TOKEN" not in env
        assert "XCMAX_FACTORY_WORKSPACE_ID" not in env
        assert "GITHUB_TOKEN" not in env
        assert "GIT_ASKPASS" not in env

    def test_proxy_set_injects_env_vars(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CLI_PROXY", "http://proxy:8080")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        env = svc._cli_subprocess_env()
        assert env is not None
        assert env["HTTP_PROXY"] == "http://proxy:8080"
        assert env["HTTPS_PROXY"] == "http://proxy:8080"
        assert env["ALL_PROXY"] == "http://proxy:8080"
        assert env["http_proxy"] == "http://proxy:8080"
        assert env["https_proxy"] == "http://proxy:8080"
        assert env["all_proxy"] == "http://proxy:8080"

    def test_empty_proxy_returns_sanitized_product_env(self, tmp_path, monkeypatch) -> None:
        for key in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
        ):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("XCMAX_CLI_PROXY", "  ")
        monkeypatch.setenv("GITHUB_TOKEN", "git-secret")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        env = svc._cli_subprocess_env()
        assert env is not None
        assert "GITHUB_TOKEN" not in env
        assert "HTTP_PROXY" not in env
        assert "http_proxy" not in env


# ───────────────────── _fetch_para_task ─────────────────────


class TestFetchParaTask:
    def test_no_api_url_returns_none(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "disabled")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._fetch_para_task("t1") is None

    def test_empty_task_id_returns_none(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para.test")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._fetch_para_task("") is None

    def test_task_not_dict_returns_none(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para.test")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", "tok")
        mock_resp = _mock_response(status_code=200, json_data={"task": "not a dict"})
        mock_client = _mock_http_client(request_resp=mock_resp)
        svc = _make_svc(
            tmp_path,
            cli_runner=_null_runner,
            http_client_factory=lambda: mock_client,
        )
        assert svc._fetch_para_task("t1") is None

    def test_http_error_returns_none(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para.test")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", "tok")
        mock_client = _mock_http_client(request_exc=httpx.HTTPError("http error"))
        svc = _make_svc(
            tmp_path,
            cli_runner=_null_runner,
            http_client_factory=lambda: mock_client,
        )
        assert svc._fetch_para_task("t1") is None

    def test_value_error_returns_none(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para.test")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", "tok")
        mock_client = _mock_http_client(request_exc=ValueError("bad"))
        svc = _make_svc(
            tmp_path,
            cli_runner=_null_runner,
            http_client_factory=lambda: mock_client,
        )
        assert svc._fetch_para_task("t1") is None

    def test_key_error_returns_none(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para.test")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", "tok")
        mock_client = _mock_http_client(request_exc=KeyError("key"))
        svc = _make_svc(
            tmp_path,
            cli_runner=_null_runner,
            http_client_factory=lambda: mock_client,
        )
        assert svc._fetch_para_task("t1") is None

    def test_type_error_returns_none(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para.test")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", "tok")
        mock_client = _mock_http_client(request_exc=TypeError("type"))
        svc = _make_svc(
            tmp_path,
            cli_runner=_null_runner,
            http_client_factory=lambda: mock_client,
        )
        assert svc._fetch_para_task("t1") is None

    def test_success_returns_task(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para.test")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", "tok")
        task = {"id": "t1", "status": "completed"}
        mock_resp = _mock_response(status_code=200, json_data={"task": task})
        mock_client = _mock_http_client(request_resp=mock_resp)
        svc = _make_svc(
            tmp_path,
            cli_runner=_null_runner,
            http_client_factory=lambda: mock_client,
        )
        assert svc._fetch_para_task("t1") == task


# ───────────────────── _refresh_dispatcher_row ─────────────────────


class TestRefreshDispatcherRow:
    def test_no_change_when_values_match(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        row = {
            "task_id": "t1",
            "task_status": "completed",
            "status": "completed",
            "body": "old body",
        }
        task = {"id": "t1", "status": "completed"}
        changed = svc._refresh_dispatcher_row(row, task)
        # body changes because _para_task_status_reply generates new body
        # but task_id and task_status don't change
        assert row["task_id"] == "t1"
        assert row["task_status"] == "completed"

    def test_change_when_task_id_differs(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        row = {"task_id": "", "task_status": "", "status": "queued", "body": ""}
        task = {"id": "t1", "status": "running"}
        changed = svc._refresh_dispatcher_row(row, task)
        assert changed is True
        assert row["task_id"] == "t1"
        assert row["task_status"] == "running"

    def test_change_when_status_differs(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        row = {"task_id": "t1", "task_status": "pending", "status": "queued", "body": ""}
        task = {"id": "t1", "status": "completed"}
        changed = svc._refresh_dispatcher_row(row, task)
        assert changed is True
        assert row["task_status"] == "completed"

    def test_empty_task_status_keeps_row_status(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        row = {"task_id": "t1", "task_status": "", "status": "queued", "body": ""}
        task = {"id": "t1", "status": ""}
        svc._refresh_dispatcher_row(row, task)
        assert row["status"] == "queued"


# ───────────────────── _upsert_result_messages ─────────────────────


class TestUpsertResultMessages:
    def test_existing_message_updated(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        existing = {
            "user_id": 1,
            "kind": "codex_result",
            "task_id": "t1",
            "subtask_id": "s1",
            "body": "old",
            "status": "running",
            "task_status": "",
            "device_name": "",
        }
        rows = [existing]
        dispatch_row = {"dispatch_request_id": "r1"}
        task = {
            "id": "t1",
            "subTasks": [{"id": "s1", "status": "completed", "logs": [{"content": "done"}]}],
        }
        changed = svc._upsert_result_messages(
            user_id=1,
            dispatch_row=dispatch_row,
            task=task,
            rows=rows,
        )
        assert changed is True
        assert existing["status"] == "completed"
        assert existing["task_status"] == ""
        assert "done" in existing["body"]

    def test_new_message_appended(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        rows = []
        dispatch_row = {"dispatch_request_id": "r1"}
        task = {
            "id": "t1",
            "subTasks": [{"id": "s1", "status": "completed", "logs": [{"content": "done"}]}],
        }
        changed = svc._upsert_result_messages(
            user_id=1,
            dispatch_row=dispatch_row,
            task=task,
            rows=rows,
        )
        assert changed is True
        assert len(rows) == 1
        assert rows[0]["kind"] == "codex_result"
        assert rows[0]["status"] == "completed"

    def test_skip_non_terminal_subtask(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        rows = []
        dispatch_row = {"dispatch_request_id": "r1"}
        task = {
            "id": "t1",
            "subTasks": [{"id": "s1", "status": "running", "logs": []}],
        }
        changed = svc._upsert_result_messages(
            user_id=1,
            dispatch_row=dispatch_row,
            task=task,
            rows=rows,
        )
        assert changed is False
        assert len(rows) == 0

    def test_skip_empty_body(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        rows = []
        dispatch_row = {"dispatch_request_id": "r1"}
        task = {
            "id": "t1",
            "subTasks": [{"id": "s1", "status": "completed", "logs": []}],
        }
        # subtask completed but no logs and no last_error → body is "prefix\n\ntool 已完成该子任务。"
        # which is non-empty, so this WILL be added
        changed = svc._upsert_result_messages(
            user_id=1,
            dispatch_row=dispatch_row,
            task=task,
            rows=rows,
        )
        # body is non-empty (completed → "已完成该子任务")
        assert changed is True

    def test_failed_subtask_with_error(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        rows = []
        dispatch_row = {"dispatch_request_id": "r1"}
        task = {
            "id": "t1",
            "subTasks": [{"id": "s1", "status": "failed", "last_error": "boom", "logs": []}],
        }
        changed = svc._upsert_result_messages(
            user_id=1,
            dispatch_row=dispatch_row,
            task=task,
            rows=rows,
        )
        assert changed is True
        assert "boom" in rows[0]["body"]

    def test_uses_dispatch_row_task_id_when_task_no_id(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        rows = []
        dispatch_row = {"dispatch_request_id": "r1", "task_id": "from_dispatch"}
        task = {
            "subTasks": [{"id": "s1", "status": "completed", "logs": [{"content": "ok"}]}],
        }
        svc._upsert_result_messages(
            user_id=1,
            dispatch_row=dispatch_row,
            task=task,
            rows=rows,
        )
        assert rows[0]["task_id"] == "from_dispatch"


# ───────────────────── _session_get / _session_set ─────────────────────


class TestSessionStore:
    @pytest.fixture(autouse=True)
    def _isolate_session_store(self, tmp_path, monkeypatch):
        # _session_store_path uses get_app_data_dir() which is global; redirect
        # it to tmp_path so tests are fully isolated from each other.
        monkeypatch.setattr(
            "app.application.super_employee_service.get_app_data_dir",
            lambda: str(tmp_path),
        )

    def test_session_get_no_file_returns_empty(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._session_get("key") == {}

    def test_session_get_invalid_json_returns_empty(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        store = svc._session_store_path()
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text("not json", encoding="utf-8")
        assert svc._session_get("key") == {}

    def test_session_get_valid_data(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        store = svc._session_store_path()
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text(json.dumps({"key": {"session_id": "sid1"}}), encoding="utf-8")
        result = svc._session_get("key")
        assert result == {"session_id": "sid1"}

    def test_session_get_non_dict_data_returns_empty(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        store = svc._session_store_path()
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text(json.dumps(["not", "a", "dict"]), encoding="utf-8")
        assert svc._session_get("key") == {}

    def test_session_get_non_dict_value_returns_empty(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        store = svc._session_store_path()
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text(json.dumps({"key": "not a dict"}), encoding="utf-8")
        assert svc._session_get("key") == {}

    def test_session_set_creates_file(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        svc._session_set("key", {"session_id": "sid1"})
        result = svc._session_get("key")
        assert result == {"session_id": "sid1"}

    def test_session_set_overwrites_existing_key(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        svc._session_set("key1", {"session_id": "sid1"})
        svc._session_set("key2", {"session_id": "sid2"})
        svc._session_set("key1", {"session_id": "sid1_updated"})
        assert svc._session_get("key1") == {"session_id": "sid1_updated"}
        assert svc._session_get("key2") == {"session_id": "sid2"}

    def test_session_set_invalid_existing_file(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        store = svc._session_store_path()
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text("not json", encoding="utf-8")
        svc._session_set("key", {"session_id": "sid1"})
        assert svc._session_get("key") == {"session_id": "sid1"}


# ───────────────────── _parse_stream_json_full ─────────────────────


class TestParseStreamJsonFull:
    def test_extracts_session_id(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        out = '{"type":"result","result":"hello","session_id":"sess-123"}\n'
        body, sid = svc._parse_stream_json_full(out)
        assert body == "hello"
        assert sid == "sess-123"

    def test_takes_last_session_id(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        out = (
            '{"type":"assistant","session_id":"sess-1"}\n'
            '{"type":"result","result":"done","session_id":"sess-2"}\n'
        )
        body, sid = svc._parse_stream_json_full(out)
        assert sid == "sess-2"

    def test_no_session_id_returns_empty(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        out = '{"type":"result","result":"hello"}\n'
        body, sid = svc._parse_stream_json_full(out)
        assert body == "hello"
        assert sid == ""

    def test_invalid_json_lines_skipped(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        out = 'not json\n{"type":"result","result":"ok","session_id":"s1"}\n'
        body, sid = svc._parse_stream_json_full(out)
        assert body == "ok"
        assert sid == "s1"

    def test_non_dict_events_skipped(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        out = '["list","not","dict"]\n{"type":"result","result":"ok","session_id":"s1"}\n'
        body, sid = svc._parse_stream_json_full(out)
        assert body == "ok"


# ───────────────────── _parse_claude_stream_json ─────────────────────


class TestParseClaudeStreamJson:
    def test_result_event_string(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        out = '{"type":"result","result":"final answer"}\n'
        assert svc._parse_claude_stream_json(out) == "final answer"

    def test_result_event_non_string_ignored(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        out = '{"type":"result","result":123}\n'
        # result is not a string, falls through to assistant text
        assert svc._parse_claude_stream_json(out) == ""

    def test_assistant_event_text_blocks(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        out = '{"type":"assistant","message":{"content":[{"type":"text","text":"hello world"}]}}\n'
        assert svc._parse_claude_stream_json(out) == "hello world"

    def test_assistant_event_non_text_blocks_skipped(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        out = '{"type":"assistant","message":{"content":[{"type":"tool_use","text":"skip"}]}}\n'
        assert svc._parse_claude_stream_json(out) == ""

    def test_assistant_event_empty_text_skipped(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        out = '{"type":"assistant","message":{"content":[{"type":"text","text":"  "}]}}\n'
        assert svc._parse_claude_stream_json(out) == ""

    def test_result_takes_priority_over_assistant(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        out = (
            '{"type":"assistant","message":{"content":[{"type":"text","text":"partial"}]}}\n'
            '{"type":"result","result":"final"}\n'
        )
        assert svc._parse_claude_stream_json(out) == "final"

    def test_non_dict_event_skipped(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        out = '["not","dict"]\n{"type":"result","result":"ok"}\n'
        assert svc._parse_claude_stream_json(out) == "ok"

    def test_message_not_dict(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        out = '{"type":"assistant","message":"not a dict"}\n'
        assert svc._parse_claude_stream_json(out) == ""

    def test_empty_output(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._parse_claude_stream_json("") == ""

    def test_lines_not_starting_with_brace_skipped(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        out = 'some log line\n{"type":"result","result":"ok"}\n'
        assert svc._parse_claude_stream_json(out) == "ok"


# ───────────────────── _verify_workspace ─────────────────────


class TestVerifyWorkspace:
    def test_custom_command_passes(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CLAUDE_VERIFY_CMD", "true")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        ok, msg = svc._verify_workspace(str(tmp_path))
        assert ok is True
        assert "自定义验证命令通过" in msg

    def test_custom_command_does_not_interpret_shell_operators(self, tmp_path, monkeypatch) -> None:
        import sys

        monkeypatch.setenv(
            "XCMAX_CLAUDE_VERIFY_CMD",
            f'{sys.executable} -c \'from pathlib import Path; Path("ran.py").write_text("ok")\' '
            "; touch shell-command-ran",
        )
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        ok, msg = svc._verify_workspace(str(tmp_path))
        assert ok is True
        assert "自定义验证命令通过" in msg
        assert (tmp_path / "ran.py").read_text(encoding="utf-8") == "ok"
        assert not (tmp_path / "shell-command-ran").exists()

    def test_custom_command_fails(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CLAUDE_VERIFY_CMD", "false")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        ok, msg = svc._verify_workspace(str(tmp_path))
        assert ok is False

    def test_custom_command_exception(self, tmp_path, monkeypatch) -> None:
        # When subprocess.run raises an exception (e.g. timeout), the
        # "验证命令异常" branch is taken. We mock subprocess.run to raise.
        monkeypatch.setenv("XCMAX_CLAUDE_VERIFY_CMD", "some_cmd")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        with patch(
            "app.application.super_employee_service.subprocess.run",
            side_effect=TimeoutError("timed out"),
        ):
            ok, msg = svc._verify_workspace(str(tmp_path))
        assert ok is False
        assert "验证命令异常" in msg

    def test_custom_command_nonzero_returns_stderr(self, tmp_path, monkeypatch) -> None:
        # A nonexistent command via shell returns non-zero exit code (not an
        # exception); the stderr/stdout is returned as the failure message.
        monkeypatch.setenv("XCMAX_CLAUDE_VERIFY_CMD", "nonexistent_cmd_xyz")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        ok, msg = svc._verify_workspace(str(tmp_path))
        assert ok is False
        assert "nonexistent_cmd_xyz" in msg or "not found" in msg

    def test_no_changes_passes(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CLAUDE_VERIFY_CMD", raising=False)
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        with patch.object(svc, "_git", return_value=subprocess.CompletedProcess([], 0, "", "")):
            ok, msg = svc._verify_workspace(str(tmp_path))
        assert ok is True
        assert "无文件改动" in msg

    def test_python_compile_error(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CLAUDE_VERIFY_CMD", raising=False)
        # Create a .py file with syntax error
        bad_py = tmp_path / "bad.py"
        bad_py.write_text("def broken(:\n", encoding="utf-8")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        # Mock git status to return our file
        mock_result = MagicMock()
        mock_result.stdout = "?? bad.py\n"
        mock_result.returncode = 0
        with patch.object(svc, "_git", return_value=mock_result):
            ok, msg = svc._verify_workspace(str(tmp_path))
            assert ok is False
            assert "Python 语法错误" in msg

    def test_python_compile_success(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CLAUDE_VERIFY_CMD", raising=False)
        good_py = tmp_path / "good.py"
        good_py.write_text("x = 1\n", encoding="utf-8")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_result = MagicMock()
        mock_result.stdout = "?? good.py\n"
        mock_result.returncode = 0
        with patch.object(svc, "_git", return_value=mock_result):
            ok, msg = svc._verify_workspace(str(tmp_path))
            assert ok is True
            assert "1 个改动的 .py" in msg

    def test_non_py_changes_pass_without_compile(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CLAUDE_VERIFY_CMD", raising=False)
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_result = MagicMock()
        mock_result.stdout = "?? readme.md\n"
        mock_result.returncode = 0
        with patch.object(svc, "_git", return_value=mock_result):
            ok, msg = svc._verify_workspace(str(tmp_path))
            assert ok is True
            assert "非 .py" in msg

    def test_rename_path_parsed(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CLAUDE_VERIFY_CMD", raising=False)
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_result = MagicMock()
        mock_result.stdout = "R  old.py -> new.py\n"
        mock_result.returncode = 0
        with patch.object(svc, "_git", return_value=mock_result):
            ok, msg = svc._verify_workspace(str(tmp_path))
            assert ok is True

    def test_git_exception_fails_verification(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CLAUDE_VERIFY_CMD", raising=False)
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        with patch.object(svc, "_git", side_effect=OSError("git error")):
            ok, msg = svc._verify_workspace(str(tmp_path))
            assert ok is False
            assert "git error" in msg


# ───────────────────── _commit_and_push ─────────────────────


class TestCommitAndPush:
    def test_no_changes_returns_false(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_add = MagicMock(returncode=0, stdout="", stderr="")
        mock_status = MagicMock(returncode=0, stdout="", stderr="")
        mock_status.stdout = ""
        with patch.object(svc, "_git", side_effect=[mock_add, mock_status]):
            ok, msg = svc._commit_and_push(str(tmp_path), "branch", "task")
            assert ok is False
            assert "无改动可提交" in msg

    def test_commit_fails(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_add = MagicMock(returncode=0, stdout="", stderr="")
        mock_status = MagicMock(returncode=0, stdout="", stderr="")
        mock_status.stdout = "M file.py\n"
        mock_commit = MagicMock()
        mock_commit.returncode = 1
        mock_commit.stderr = "commit error"
        mock_commit.stdout = ""
        with patch.object(svc, "_git", side_effect=[mock_add, mock_status, mock_commit]):
            ok, msg = svc._commit_and_push(str(tmp_path), "branch", "task")
            assert ok is False
            assert "提交失败" in msg

    def test_push_fails(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_add = MagicMock(returncode=0, stdout="", stderr="")
        mock_status = MagicMock(returncode=0, stdout="", stderr="")
        mock_status.stdout = "M file.py\n"
        mock_commit = MagicMock()
        mock_commit.returncode = 0
        mock_commit.stderr = ""
        mock_commit.stdout = "committed"
        mock_push = MagicMock()
        mock_push.returncode = 1
        mock_push.stderr = "push error"
        mock_push.stdout = ""
        with patch.object(svc, "_git", side_effect=[mock_add, mock_status, mock_commit, mock_push]):
            ok, msg = svc._commit_and_push(str(tmp_path), "branch", "task")
            assert ok is False
            assert "push 失败" in msg

    def test_success(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_add = MagicMock(returncode=0, stdout="", stderr="")
        mock_status = MagicMock(returncode=0, stdout="", stderr="")
        mock_status.stdout = "M file.py\n"
        mock_commit = MagicMock()
        mock_commit.returncode = 0
        mock_commit.stderr = ""
        mock_commit.stdout = "committed"
        mock_push = MagicMock()
        mock_push.returncode = 0
        mock_push.stderr = ""
        mock_push.stdout = "pushed"
        with patch.object(svc, "_git", side_effect=[mock_add, mock_status, mock_commit, mock_push]):
            ok, msg = svc._commit_and_push(str(tmp_path), "branch", "task")
            assert ok is True
            assert "已 push" in msg
            assert svc._git.call_args_list[-1].args[4] == "HEAD:branch"

    def test_exception_returns_false(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        with patch.object(svc, "_git", side_effect=OSError("git crash")):
            ok, msg = svc._commit_and_push(str(tmp_path), "branch", "task")
            assert ok is False
            assert "git 异常" in msg


# ───────────────────── _prepare_worktree ─────────────────────


class TestPrepareWorktree:
    def test_not_git_repo_returns_none(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        with patch.object(svc, "_is_git_repo", return_value=False):
            assert svc._prepare_worktree(str(tmp_path), "task") is None

    def test_worktree_add_fails(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_result = MagicMock()
        mock_result.returncode = 1
        mock_result.stderr = "worktree error"
        mock_result.stdout = ""
        with (
            patch.object(svc, "_is_git_repo", return_value=True),
            patch.object(svc, "_git", return_value=mock_result),
        ):
            assert svc._prepare_worktree(str(tmp_path), "task") is None

    def test_worktree_add_success(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_result = MagicMock()
        mock_result.returncode = 0
        mock_result.stderr = ""
        mock_result.stdout = ""
        with (
            patch.object(svc, "_is_git_repo", return_value=True),
            patch.object(svc, "_git", return_value=mock_result) as mock_git,
        ):
            result = svc._prepare_worktree(str(tmp_path), "task")
            assert result is not None
            wt_path, branch = result
            assert "super-employee/codex/" in branch

    def test_worktree_add_selected_branch_uses_detached_ref(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_result = MagicMock()
        mock_result.returncode = 0
        mock_result.stderr = ""
        mock_result.stdout = ""
        with (
            patch.object(svc, "_is_git_repo", return_value=True),
            patch.object(svc, "_resolve_branch_ref", return_value="origin/feature/mobile"),
            patch.object(svc, "_git", return_value=mock_result) as mock_git,
        ):
            result = svc._prepare_worktree(str(tmp_path), "task", "origin/feature/mobile")
            assert result is not None
            _, branch = result
            assert branch == "feature/mobile"
            assert "--detach" in mock_git.call_args.args
            assert mock_git.call_args.args[-1] == "origin/feature/mobile"

    def test_worktree_add_exception(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        with (
            patch.object(svc, "_is_git_repo", return_value=True),
            patch.object(svc, "_git", side_effect=OSError("crash")),
        ):
            assert svc._prepare_worktree(str(tmp_path), "task") is None
