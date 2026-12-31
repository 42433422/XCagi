"""Synthetic public package, real test signature, loopback transfer and client routes."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import subprocess
import sys
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.infrastructure.mods import install_receipts as installs
from app.infrastructure.mods.package_signing import verify_signed_package_bytes
from app.middleware.csrf import CSRFMiddleware
from scripts.dev import mod_publish_plan, publish_modstore

MID = "unknown-ui-fixture"
HOST_VERSION = "1.0.2.7"


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def commit(root):
    git(root, "add", "xc")
    git(root, "commit", "-qm", "synthetic UI release")
    sha = git(root, "rev-parse", "HEAD")
    git(root, "update-ref", "refs/remotes/origin/main", sha)
    return sha


@pytest.fixture
def hotfix_distribution(monkeypatch):
    state = {
        "raw": b"",
        "metadata": {},
        "download_count": 0,
        "interrupt": False,
        "last_error": "",
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def _send(self, value, code=200):
            raw = value if isinstance(value, bytes) else json.dumps(value).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header(
                "Content-Type",
                (
                    "application/octet-stream"
                    if isinstance(value, bytes)
                    else "application/json"
                ),
            )
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            try:
                assert self.path == "/v1/packages"
                assert (
                    self.headers.get("Authorization") == "Bearer test-only-publication"
                )
                body = self.rfile.read(int(self.headers["Content-Length"]))
                form = BytesParser(policy=default).parsebytes(
                    f"Content-Type: {self.headers['Content-Type']}\r\nMIME-Version: 1.0\r\n\r\n".encode()
                    + body
                )
                values = {
                    part.get_param(
                        "name", header="Content-Disposition"
                    ): part.get_payload(decode=True)
                    for part in form.iter_parts()
                }
                raw = next(
                    value for value in values.values() if value.startswith(b"PK")
                )
                metadata = next(
                    json.loads(value)
                    for value in values.values()
                    if value.startswith(b"{")
                )
                manifest = verify_signed_package_bytes(raw)["manifest"]
                digest = hashlib.sha256(raw).hexdigest()
                assert manifest["id"] == metadata["id"] == MID
                assert manifest["version"] == metadata["version"] == "1.0.1"
                assert metadata["automation_provenance"]["package_sha256"] == digest
                state.update(raw=raw, metadata=metadata)
                self._send(
                    {
                        "ok": True,
                        "package": {"sha256": digest},
                        "review": {"summary": {"pass": True}},
                    }
                )
            except (AssertionError, StopIteration, KeyError, ValueError) as exc:
                state["last_error"] = str(exc)
                self._send({}, 400)

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/api/market/catalog":
                item = {
                    "id": 42,
                    "pkg_id": MID,
                    "version": "1.0.1",
                    "artifact": "mod",
                    "compliance_status": "approved",
                    "product_type": "module",
                    "material_category": "mod_asset",
                }
                self._send(
                    {
                        "items": [item] if state["raw"] else [],
                        "total": int(bool(state["raw"])),
                    }
                )
            elif path == f"/v1/packages/{MID}/1.0.1":
                self._send(
                    {
                        **state["metadata"],
                        "sha256": state.get(
                            "detail_sha", hashlib.sha256(state["raw"]).hexdigest()
                        ),
                    }
                )
            elif path in (
                f"/v1/packages/{MID}/1.0.1/download",
                "/api/market/catalog/42/download",
            ):
                state["download_count"] += 1
                if state.get("deny_status"):
                    self._send({}, state["deny_status"])
                    return
                if state["interrupt"]:
                    state["interrupt"] = False
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(state["raw"])))
                    self.end_headers()
                    self.wfile.write(state["raw"][:12])
                    self.wfile.flush()
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.connection.close()
                    return
                self._send(state["raw"])
            else:
                self._send({}, 404)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("XCAGI_CATALOG_BASE_URL", origin + "/v1")
    monkeypatch.setenv("XCAGI_MARKET_CATALOG_URL", origin + "/api/market/catalog")
    monkeypatch.setenv("XCAGI_CATALOG_USE_MARKET", "1")
    monkeypatch.delenv("XCAGI_CATALOG_TOKEN", raising=False)
    try:
        yield origin, state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_same_host_public_ui_signed_publish_detect_apply_reconnect_and_rollback(
    tmp_path, monkeypatch, signed_runtime_mod, mod_accounts, hotfix_distribution
):
    from cryptography.hazmat.primitives import serialization

    from app.db.models.user import Session
    from app.fastapi_routes import mod_store_routes, mods_routes
    from app.fastapi_routes.mod_runtime_frontend import router as runtime_router
    from app.infrastructure.mods import mod_manager, trusted_keys

    # All local records and credentials are fixtures; the signed host version does not change.
    root = tmp_path / "synthetic-source"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.name", "Fixture")
    git(root, "config", "user.email", "fixture@example.invalid")
    source = root / "xc" / "mods" / MID
    entry = source / "frontend/runtime/index.js"
    entry.parent.mkdir(parents=True)
    manifest = {
        "id": MID,
        "name": "Fixture UI",
        "version": "1.0.0",
        "artifact": "mod",
        "scope": "global",
        "public_listing": True,
        "frontend": {
            "runtime": {
                "sdk_version": 1,
                "entry": "frontend/runtime/index.js",
                "routes": [{"path": f"/mod/{MID}/home"}],
            }
        },
    }
    (source / "manifest.json").write_text(json.dumps(manifest))
    entry.write_text(
        "export function mount(node) { node.textContent='old'; return () => {} }"
    )
    (root / "xc/VERSION.md").write_text(HOST_VERSION)
    base = commit(root)
    signed_runtime_mod.install(source=source)
    old = installs.read_verified_install(MID)
    assert old and old["owner_scope"] == "tenant:1"
    manifest["version"] = "1.0.1"
    (source / "manifest.json").write_text(json.dumps(manifest))
    entry.write_text(
        "export function mount(node) { if (node.syntheticFailure) throw Error('synthetic render failure'); node.textContent='new'; return () => {} }"
    )
    sha = commit(root)
    report = mod_publish_plan.host_hotfix_scope(root, sha, base)
    assert (
        report["status"] == "candidate_only" and report["release_authorized"] is False
    )
    assert (root / "xc/VERSION.md").read_text() == HOST_VERSION
    package, _, _ = signed_runtime_mod.build_package(source=source)
    origin, state = hotfix_distribution
    roster = tmp_path / "empty-fixture-roster.json"
    roster.write_text("{}")
    published = publish_modstore.publish_package(
        Path(package),
        base_url=origin,
        token="test-only-publication",
        source_repository="fixture/xcagi",
        source_sha=sha,
        workflow_run_id="1",
        duty_roster=roster,
    )
    assert published["sha256"] == hashlib.sha256(state["raw"]).hexdigest()
    assert not state["last_error"]

    # Actual client-facing routes, production package downloader/installer, real SQLite sessions.
    manager = mod_manager.ModManager(mods_root=str(signed_runtime_mod.root))
    monkeypatch.setattr(mod_manager, "get_mod_manager", lambda: manager)
    monkeypatch.setattr(mod_manager, "is_mods_disabled", lambda: False)
    monkeypatch.setattr(mod_store_routes, "_mod_manager", lambda: manager)
    monkeypatch.setattr(mods_routes, "router", None)
    with mod_accounts.sessions.begin() as db:
        row = db.query(Session).filter_by(session_id="mod-session-1").one()
        row.entitled_mod_ids_json = json.dumps([MID, "taiyangniao-pro"])

    async def no_private_provider(_request):
        return ""

    monkeypatch.setattr(
        "app.application.private_mod_delivery_context._private_delivery_market_token",
        no_private_provider,
    )
    # The synthetic install inventory is derived from verified actual receipt (not a canned version).
    monkeypatch.setattr(
        mod_store_routes,
        "_installed_by_id",
        lambda: {
            MID: {"version": installs.read_verified_install(MID)["package_version"]}
        },
    )
    app = FastAPI()
    app.include_router(mod_store_routes.router, prefix="/api/mod-store")
    app.include_router(runtime_router, prefix="/api/mods")
    app.include_router(mods_routes.get_mods_router())
    app.add_middleware(CSRFMiddleware)
    public_key = tmp_path / "fixture-public.pem"
    public_key.write_bytes(
        trusted_keys.load_trusted_public_keys()[0].public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )

    def restart_install():
        subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from app.infrastructure.mods.install_receipts import activate_pending_install; sys.exit(0 if activate_pending_install(sys.argv[1], mods_root=sys.argv[2]) else 1)",
                MID,
                str(signed_runtime_mod.root),
            ],
            check=True,
            timeout=30,
            cwd=Path(__file__).resolve().parents[2],
            env={**os.environ, "XCAGI_MOD_PUBLIC_KEY": str(public_key)},
        )

    def render_fixture(content: str, fail=False):
        data = (
            "data:text/javascript;base64," + base64.b64encode(content.encode()).decode()
        )
        return subprocess.run(
            [
                "node",
                "--input-type=module",
                "-e",
                "const m=await import(process.argv[1]);const target={syntheticFailure:process.argv[2]==='true'};m.mount(target);console.log(target.textContent)",
                data,
                str(fail).lower(),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )

    with TestClient(app) as client:
        client.cookies.set("session_id", "mod-session-1")
        client.cookies.set("csrf_token", "fixture-csrf-token")
        headers = {"X-CSRF-Token": "fixture-csrf-token"}
        before = client.get(f"/api/mods/runtime/{MID}")
        assert before.status_code == 200, before.text
        assert manager.load_mod(MID), manager._recent_load_failures
        discovered = client.get("/api/mod-store/updates")
        assert discovered.status_code == 200, discovered.text
        assert (
            discovered.json()["data"]["updates_available"][0]["source"]
            == "public_catalog"
        )
        client.cookies.set("session_id", "mod-session-2")
        assert (
            client.get("/api/mod-store/updates").json()["data"]["updates_available"]
            == []
        )
        count = state["download_count"]
        denied = client.post(
            "/api/mod-store/update",
            json={"mod_id": MID, "version": "1.0.1"},
            headers=headers,
        )
        assert denied.status_code == 409 and state["download_count"] == count
        assert (
            installs.read_verified_install(MID)["package_sha256"]
            == old["package_sha256"]
        )
        client.cookies.set("session_id", "mod-session-1")
        state["detail_sha"] = "0" * 64
        refused = client.post(
            "/api/mod-store/update",
            json={"mod_id": MID, "version": "1.0.1"},
            headers=headers,
        )
        assert refused.status_code == 502
        assert (
            installs.read_verified_install(MID)["package_sha256"]
            == old["package_sha256"]
        )
        state.pop("detail_sha")
        state["interrupt"] = True
        count = state["download_count"]
        updated = client.post(
            "/api/mod-store/update",
            json={"mod_id": MID, "version": "1.0.1"},
            headers=headers,
        )
        assert updated.status_code == 200 and updated.json()["success"], updated.text
        assert state["download_count"] == count + 2
        current = installs.read_verified_install(MID)
        assert (
            current
            and current["owner_scope"] == "tenant:1"
            and current["package_sha256"] == published["sha256"]
        )
        assert current["requires_restart"] is True
        assert client.get(f"/api/mods/runtime/{MID}").status_code == 409
        restart_install()
        metadata = client.get(f"/api/mods/runtime/{MID}").json()["data"]
        assert metadata["package_version"] == "1.0.1"
        new_asset = client.get(metadata["entry_url"]).text
        assert "node.textContent='new'" in new_asset
        rendered = render_fixture(new_asset)
        assert rendered.returncode == 0 and rendered.stdout.strip() == "new"
        failed = render_fixture(new_asset, fail=True)
        assert failed.returncode != 0 and "synthetic render failure" in failed.stderr
        count = state["download_count"]
        repeat = client.post(
            "/api/mod-store/update",
            json={"mod_id": MID, "version": "1.0.1"},
            headers=headers,
        )
        assert repeat.status_code == 409 and state["download_count"] == count
        rollback = client.post(
            f"/api/mods/{MID}/rollback",
            params={"from_version": "1.0.1", "to_version": "1.0.0"},
            headers=headers,
        )
        assert rollback.status_code == 200, rollback.text
        restart_install()
        restored = client.get(f"/api/mods/runtime/{MID}").json()["data"]
        assert restored["package_version"] == "1.0.0"
        old_asset = client.get(restored["entry_url"]).text
        assert "node.textContent='old'" in old_asset
        rendered = render_fixture(old_asset, fail=True)
        assert rendered.returncode == 0 and rendered.stdout.strip() == "old"
        assert (
            installs.read_verified_install(MID)["package_sha256"]
            == old["package_sha256"]
        )


def test_verified_account_package_is_not_recategorized_as_public(signed_runtime_mod):
    from app.fastapi_routes.mod_store.updates import _verified_public_global

    signed_runtime_mod.install()
    receipt = installs.read_verified_install(MID)
    assert receipt and receipt["owner_scope"] == "tenant:1"
    assert _verified_public_global(receipt) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_catalog_auth_failure_is_not_retried_or_hidden(
    tmp_path, hotfix_distribution, status
):
    from fastapi import HTTPException

    from app.infrastructure.mods.catalog_client import catalog_download_to

    _, state = hotfix_distribution
    state["deny_status"] = status
    destination = tmp_path / "existing.package"
    destination.write_bytes(b"untouched existing fixture")
    with pytest.raises(HTTPException) as exc:
        await catalog_download_to("/api/market/catalog/42/download", destination)
    assert exc.value.status_code == 502 and f" {status}:" in exc.value.detail
    assert state["download_count"] == 1
    assert destination.read_bytes() == b"untouched existing fixture"
