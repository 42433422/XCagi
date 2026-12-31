"""Synthetic signed drag-and-drop receipt: real local upload and registry, mocked market."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.application import mod_delivery_receipt_outbox as outbox
from app.application import private_mod_delivery_artifacts as remote
from app.fastapi_routes.mod_store.install_routes import InstallRoutes
from app.fastapi_routes.mod_store.packages import PackageInstaller
from app.infrastructure.mods import employee_registry, solution_employee_proof
from app.infrastructure.mods.artifact_package import peek_artifact
from app.infrastructure.mods.package import ModPackage
from app.mod_sdk import tenant_employee_packs


def test_signed_upload_offline_replay_is_account_and_digest_bound(tmp_path, monkeypatch):
    directory = tmp_path / "mods"
    directory.mkdir()
    registry = employee_registry.EmployeeRegistry(str(directory))
    monkeypatch.setattr(employee_registry, "get_employee_registry", lambda: registry)
    monkeypatch.setattr(solution_employee_proof, "get_employee_registry", lambda: registry)
    monkeypatch.setattr(tenant_employee_packs, "_record_path", lambda: tmp_path / "owned.json")
    monkeypatch.setattr("app.utils.path_io.path_utils.get_app_data_dir", lambda: str(tmp_path))
    monkeypatch.setattr("app.mod_sdk.employee_runtime.refresh_employee_pack_runtime", lambda pid=None: None)
    monkeypatch.setattr("app.fastapi_routes.mod_store.requests.request_owner_scope", lambda request: "tenant:1")
    monkeypatch.setattr(outbox, "employee_receipt_identity", lambda request: ("tenant:1", int(request.headers["x-test-account"])))
    async def token(request):
        return ""  # installation occurs offline; token is supplied later on authenticated refresh
    monkeypatch.setattr("app.application.private_mod_delivery_context._private_delivery_market_token", token)

    key = Ed25519PrivateKey.generate()
    signing = tmp_path / "synthetic-key.pem"
    signing.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    monkeypatch.setattr("app.infrastructure.mods.trusted_keys.load_trusted_public_keys", lambda: [key.public_key()])
    source = tmp_path / "source"
    source.mkdir()
    (source / "manifest.json").write_text(json.dumps({
        "id": "synthetic-employee", "name": "Synthetic", "version": "1.0.0",
        "scope": "global", "artifact": "employee_pack", "employee": {"id": "synthetic-employee", "label": "Synthetic"},
    }))
    (source / "README.md").write_text("fixture only")
    archive = Path(ModPackage(str(source)).create_package(str(tmp_path / "packages"), include_signature=True, private_key=str(signing)))
    sha = hashlib.sha256(archive.read_bytes()).hexdigest()

    packages = PackageInstaller(get_json=None, download=None, normalize_catalog=str, normalize_upload=str,
        artifact=peek_artifact, mods=lambda: None, employees=lambda: registry, foundation=None, logger=logging.getLogger("test"))
    app = FastAPI()
    app.include_router(InstallRoutes(packages=lambda: packages, commands=lambda: None).router)
    client = TestClient(app)
    response = client.post("/upload", files={"file": ("fixture.xcemp", archive.read_bytes())}, headers={"x-test-account": "11"})
    assert response.status_code == 200 and response.json()["success"], response.text
    assert (directory / "_employees" / "synthetic-employee" / ".xcagi-install-receipt.json").exists()
    events = list(outbox._employee_events(("tenant:1", 11)).glob("*.json"))
    assert len(events) == 1
    receipt = json.loads(events[0].read_text())["payload"]
    assert receipt["stage"] == "installed" and receipt["package_sha256"] == sha
    assert set(receipt) == {"receipt_id", "artifact_id", "installed_version", "package_sha256", "stage", "observed_at"}

    sent = []
    grants = []
    fail_once = True
    async def market(token, path, *, method="GET", payload=None):
        nonlocal fail_once
        if method == "GET":
            return {"success": True, "data": {"market_user_id": int(token), "artifacts": grants}}
        sent.append(dict(payload))
        if fail_once:
            fail_once = False
            raise remote.DeliveryRemoteError("response lost")
        return {"success": True, "data": {"receipt_id": payload["receipt_id"], "verification_status": "pending_verification"}}
    monkeypatch.setattr(remote, "custom_delivery_remote_json", market)

    def retry(uid):
        request = Request({"type": "http", "headers": [(b"x-test-account", str(uid).encode())]})
        asyncio.run(outbox._retry_employee_events(request, str(uid)))

    retry(22)
    retry(11)
    assert sent == []
    grants.append({"artifact_id": "synthetic-employee", "installed_version": "1.0.0", "package_sha256": "0" * 64})
    retry(11)
    assert sent == []
    grants.append({"artifact_id": "synthetic-employee", "installed_version": "1.0.0", "package_sha256": sha})
    retry(11)
    assert not json.loads(events[0].read_text())["reported"]
    retry(11)
    retry(11)
    assert sent == [receipt, receipt]
    assert json.loads(events[0].read_text())["reported"]

    response = client.post("/upload", files={"file": ("fixture.xcemp", archive.read_bytes())}, headers={"x-test-account": "11"})
    assert response.json()["success"]
    payloads = [json.loads(path.read_text())["payload"] for path in outbox._employee_events(("tenant:1", 11)).glob("*.json")]
    assert len({p["receipt_id"] for p in payloads}) == 2
    request = Request({"type": "http", "headers": [(b"x-test-account", b"11")]})
    observation = outbox.prepare_employee_uninstall(request, "synthetic-employee")
    assert observation
    assert registry.uninstall_pack("synthetic-employee")[0]
    tenant_employee_packs.unmark_tenant_owned_pack("synthetic-employee")
    outbox.record_employee_uninstall(observation)
    retry(11)
    assert [row["stage"] for row in sent[-2:]] == ["installed", "uninstalled"]


    # A valid signed archive rejected by the real registry reports failure, not installation.
    manifest = json.loads((source / "manifest.json").read_text())
    manifest.update(version="2.0.0", scope="host", host_mod="fixture-host")
    (source / "manifest.json").write_text(json.dumps(manifest))
    bad_scope = Path(ModPackage(str(source)).create_package(
        str(tmp_path / "packages"), include_signature=True, private_key=str(signing)))
    failure = client.post("/upload", files={"file": ("bad-scope.xcemp", bad_scope.read_bytes())},
                          headers={"x-test-account": "11"})
    assert failure.status_code == 200 and failure.json()["success"] is False
    grants.append({"artifact_id": "synthetic-employee", "installed_version": "2.0.0",
                   "package_sha256": hashlib.sha256(bad_scope.read_bytes()).hexdigest()})
    retry(11)
    assert sent[-1]["stage"] == "install_failed" and sent[-1]["installed_version"] == "2.0.0"

    # An unsigned archive is never eligible for receipt telemetry even if the legacy
    # registry supports development-mode registration.
    manifest.update(version="3.0.0", scope="global")
    (source / "manifest.json").write_text(json.dumps(manifest))
    unsigned = Path(ModPackage(str(source)).create_package(str(tmp_path / "packages"), include_signature=False))
    previous = len(list(outbox._employee_events(("tenant:1", 11)).glob("*.json")))
    client.post("/upload", files={"file": ("unsigned.xcemp", unsigned.read_bytes())}, headers={"x-test-account": "11"})
    assert len(list(outbox._employee_events(("tenant:1", 11)).glob("*.json"))) == previous
