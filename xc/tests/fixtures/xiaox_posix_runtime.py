"""Xiaox app-server protocol fixtures for the pinned CLI and POSIX test peer."""

import json
import os
import subprocess
import sys

import pytest


def pinned_cli():
    from codex_cli_bin import bundled_codex_path

    from app.infrastructure.xiaox.launcher import verify_installation

    verify_installation()
    return str(bundled_codex_path())


@pytest.fixture(scope="session")
def cli_protocol(tmp_path_factory):
    """Use the installed app-server's schema as an independent wire contract."""
    root = tmp_path_factory.mktemp("app-server")
    subprocess.run(
        [pinned_cli(), "app-server", "generate-json-schema", "--out", str(root)],
        cwd=root, env={**os.environ, "CODEX_HOME": str(root)}, check=True, timeout=30,
    )
    return json.loads((root / "v2" / "ThreadReadResponse.json").read_bytes())["definitions"]


@pytest.fixture
def fake_runtime(tmp_path):
    if os.name == "nt":
        pytest.skip("The process contract fixture uses a POSIX executable script")
    path = tmp_path / "fake-xiaox"
    log = tmp_path / "protocol.jsonl"
    source = """
import json, os, sys
from pathlib import Path
log = Path(LOG_PATH)
with log.open("a") as out:
    out.write(json.dumps({"runtime_env":dict(os.environ), "cwd":os.getcwd()}) + "\\n")
def send(value):
    print(json.dumps(value), flush=True)
def notify(method, params):
    send({"method": method, "params": params})
def reply(**result):
    send({"id": msg["id"], "result": result})
def message(text):
    return {"type":"agentMessage", "id":"message-1", "phase":"final_answer", "text":text}
def item(method, **payload):
    notify(method, {"threadId":"thread-1", "turnId":"turn-1", **payload})
def turn(status="inProgress", *items):
    return {"id":"turn-1", "items":items, "itemsView":"full", "status":status}
def finish(status="completed"):
    notify("turn/completed", {"threadId":"thread-1", "turn":turn(status)})
def thread():
    return {"id":"thread-1","sessionId":"thread-1","cliVersion":"0.171.0", "createdAt":1,
      "updatedAt":1,"cwd":os.getcwd(),"ephemeral":False,"modelProvider":"xcmax_gateway",
      "preview":"","source":"unknown","status":{"type":"idle"},"turns":[]}
read_count = 0
late_snapshot = None
for line in sys.stdin:
    msg = json.loads(line)
    with log.open("a") as out:
        out.write(json.dumps(msg) + "\\n")
    if late_snapshot:
        send(late_snapshot)
        late_snapshot = None
    method = msg.get("method")
    if method == "initialize":
        reply(userAgent="xiaox/0.171.0")
    elif method in ("thread/start", "thread/resume"):
        p = msg["params"]
        send({"id":msg["id"],"result":{"thread":thread(),"model":p["model"],
          "modelProvider":p["modelProvider"],"cwd":os.getcwd(),"approvalPolicy":"never",
          "approvalsReviewer":"user","sandbox":{"type":"readOnly"},"instructionSources":[]}})
    elif method in ("thread/inject_items", "turn/interrupt", "thread/compact/start"):
        reply()
        if method == "turn/interrupt":
            finish("interrupted")
        elif method == "thread/compact/start":
            notify("turn/started", {"threadId":"thread-1", "turn":turn()})
            item("item/completed", item={"type":"contextCompaction", "id":"compact-1"})
            finish()
    elif method == "turn/start":
        inputs = msg["params"]["input"]
        mode = inputs[0]["text"] if inputs else "tool-output"
        if mode == "tool-output" and msg["params"].get("toolOutput", {}).get("output") == "__reject_tool_output__":
            send({"id":msg["id"],"error":{"code":-32602,"message":"Unsupported toolOutput"}})
            continue
        reply(turn=turn())
        notify("turn/started", {"threadId":"thread-1", "turn":turn()})
        if mode == "disconnect":
            sys.exit(0)
        if mode in ("late-terminal-receipt", "still-running-receipt", "delta-only"):
            draft = "unverified draft" if mode == "delta-only" else "draft"
            item("item/agentMessage/delta", itemId="message-1", delta=draft)
            if mode == "delta-only":
                finish()
        elif mode in ("late-message", "delayed-snapshot"):
            item("item/started", item=message(""))
            finish()
        elif mode == "approval":
            send({"id":"approval-1","method":"item/commandExecution/requestApproval",
              "params":{"threadId":"thread-1","turnId":"turn-1","itemId":"shell-1"}})
        elif mode != "wait":
            item("item/completed", item=message("verified receipt"))
            finish("failed" if mode == "failure" else "completed")
    elif method == "thread/read":
        saved = thread()
        read_count += 1
        pending = mode == "still-running-receipt" or (mode == "late-terminal-receipt" and read_count == 1)
        saved["turns"] = [turn("inProgress" if pending else "completed", message("readback reply"))]
        if mode == "delayed-snapshot":
            late_snapshot = {"id":msg["id"], "result":{"thread":saved}}
        else:
            reply(thread=saved)
    elif msg.get("id") == "approval-1":
        finish()
""".replace("LOG_PATH", repr(str(log)))
    path.write_text(f"#!{sys.executable}\n" + source, encoding="utf-8")
    path.chmod(0o700)
    return path, log
