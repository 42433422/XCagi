from __future__ import annotations

from hashlib import sha256
from io import BytesIO
import json
from uuid import uuid4
from zipfile import ZipFile

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from modstore_server import employee_install_receipts_api as api
from modstore_server.auth_service import create_access_token
from modstore_server.models import User, get_session_factory, init_db


@pytest.fixture
def receipts(tmp_path, monkeypatch):
    from app.infrastructure.mods import trusted_keys
    from app.infrastructure.mods.package_signing import sign_members

    # Synthetic signing root limited to this test process. No production trust changes.
    key = Ed25519PrivateKey.generate()
    path = tmp_path / "fixture.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    monkeypatch.setattr(
        trusted_keys,
        "TRUSTED_MOD_PUBLIC_KEYS_PEM",
        (
            key.public_key()
            .public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
            .decode(),
        ),
    )
    monkeypatch.setenv("MODSTORE_DB_PATH", str(tmp_path / "receipt.sqlite"))
    monkeypatch.setenv("MODSTORE_PYTEST_USE_SQLITE", "1")
    monkeypatch.setenv("MODSTORE_JWT_SECRET", "synthetic-test-only-market-jwt-secret-abcdef")
    from modstore_server.db import db_base
    from modstore_server import models

    monkeypatch.setattr(db_base, "_engine", None)
    monkeypatch.setattr(db_base, "_SessionFactory", None)
    monkeypatch.setattr(models, "_engine", None)
    monkeypatch.setattr(models, "_SessionFactory", None)
    init_db()
    with get_session_factory()() as db:
        db.add_all(
            [
                User(id=1001, username="synthetic_admin", password_hash="fixture", is_admin=True),
                User(
                    id=1002, username="synthetic_owner", password_hash="fixture", is_enterprise=True
                ),
                User(
                    id=1003, username="synthetic_other", password_hash="fixture", is_enterprise=True
                ),
            ]
        )
        db.commit()
    owner = {
        "market_user_id": 1002,
        "customer_account": "synthetic_owner",
        "legacy_mod_id": "synthetic-private-employee",
        "delivery_mode": "private_mod",
        "tracks": {"employees": [{"id": "synthetic-private-employee"}]},
    }
    monkeypatch.setattr(api, "_ownership_rows", lambda: [owner])
    manifest = {
        "id": owner["legacy_mod_id"],
        "version": "1.0.1",
        "artifact": "employee_pack",
        "employee": {"id": owner["legacy_mod_id"]},
        "public_listing": False,
    }

    def package(*, updates=None, signed=True):
        m = {**manifest, **(updates or {})}
        rows = [("manifest.json", json.dumps(m).encode())]
        out = BytesIO()
        with ZipFile(out, "w") as z:
            for name, content in rows:
                z.writestr(name, content)
            if signed:
                z.writestr("META-INF/signature.json", sign_members(rows, m, path))
        return out.getvalue()

    app = FastAPI()
    app.include_router(api.router, prefix="/api/customer-service")
    client = TestClient(app)

    def hdr(uid):
        uname = {1001: "synthetic_admin", 1002: "synthetic_owner", 1003: "synthetic_other"}[uid]
        return {
            "Authorization": "Bearer " + create_access_token(uid, uname, is_admin=(uid == 1001))
        }

    return client, hdr, package, owner


def test_real_route_private_install_receipt(receipts):
    client, hdr, package, owner = receipts
    url = "/api/customer-service/employee-install-receipts"
    raw = package()
    body = {
        "receipt_id": str(uuid4()),
        "artifact_id": owner["legacy_mod_id"],
        "installed_version": "1.0.1",
        "package_sha256": sha256(raw).hexdigest(),
        "stage": "installed",
        "observed_at": "2026-01-01T12:00:00Z",
    }
    assert client.post(url, json=body, headers=hdr(1002)).status_code == 403
    auth = url + "/authorize/1002"

    def grant(path=auth, actor=1001, raw=raw):
        return client.post(path, files={"package": ("fixture.xcemp", raw)}, headers=hdr(actor))

    assert grant(actor=1002).status_code == 403
    assert grant(path=url + "/authorize/1003").status_code == 403
    assert grant(raw=package(signed=False)).status_code == 409
    assert grant(raw=package(updates={"public_listing": True})).status_code == 409
    assert grant().status_code == 200
    assert grant().status_code == 200
    assert grant(raw=package(updates={"name": "different content"})).status_code == 409
    assert (
        client.get(url + "/authorized", headers=hdr(1002)).json()["data"]["artifacts"][0][
            "package_sha256"
        ]
        == body["package_sha256"]
    )
    assert client.get(url + "/authorized", headers=hdr(1003)).json()["data"]["artifacts"] == []
    assert client.post(url, json=body, headers=hdr(1003)).status_code == 403
    assert (
        client.post(url, json={**body, "market_user_id": 1002}, headers=hdr(1002)).status_code
        == 422
    )
    assert (
        client.post(url, json={**body, "package_sha256": "0" * 64}, headers=hdr(1002)).status_code
        == 403
    )
    result = client.post(url, json=body, headers=hdr(1002))
    assert result.status_code == 200, result.text
    assert result.json()["data"] == {
        "receipt_id": body["receipt_id"],
        "replayed": False,
        "verification_status": "pending_verification",
    }
    assert client.post(url, json=body, headers=hdr(1002)).json()["data"]["replayed"] is True
    assert (
        client.post(url, json={**body, "stage": "uninstalled"}, headers=hdr(1002)).status_code
        == 409
    )
    assert (
        client.post(
            url,
            json={**body, "stage": "uninstalled", "receipt_id": str(uuid4())},
            headers=hdr(1002),
        ).status_code
        == 200
    )
    assert client.get(url + "/1002", headers=hdr(1002)).status_code == 403
    rows = client.get(url + "/1002", headers=hdr(1001)).json()["data"]["receipts"]
    assert [r["stage"] for r in rows] == ["installed", "uninstalled"]
    assert all(r["verification_status"] == "pending_verification" for r in rows)
    assert client.get(url + "/1003", headers=hdr(1001)).json()["data"]["receipts"] == []
    owner["market_user_id"] = 1003
    assert client.get(url + "/authorized", headers=hdr(1002)).json()["data"]["artifacts"] == []
    assert client.post(url, json=body, headers=hdr(1002)).status_code == 403


def test_no_receipt_authority_from_duplicate_or_stale_private_owner(receipts, monkeypatch):
    client, hdr, package, owner = receipts
    url = "/api/customer-service/employee-install-receipts"
    raw = package()
    grant_url = url + "/authorize/1002"
    upload = {"package": ("fixture.xcemp", raw)}
    monkeypatch.setattr(api, "_ownership_rows", lambda: [owner, {**owner}])
    assert client.post(grant_url, files=upload, headers=hdr(1001)).status_code == 403
    monkeypatch.setattr(api, "_ownership_rows", lambda: [{**owner, "customer_account": "wrong"}])
    assert client.post(grant_url, files=upload, headers=hdr(1001)).status_code == 403
    monkeypatch.setattr(api, "_ownership_rows", lambda: [owner])
    wrong_owner = package(updates={"delivery_owner_user_id": 1003})
    assert (
        client.post(
            grant_url, files={"package": ("fixture.xcemp", wrong_owner)}, headers=hdr(1001)
        ).status_code
        == 409
    )


def test_receipt_schema_and_pagination(receipts):
    client, hdr, package, owner = receipts
    url = "/api/customer-service/employee-install-receipts"
    raw = package()
    assert (
        client.post(
            url + "/authorize/1002", files={"package": ("fixture.xcemp", raw)}, headers=hdr(1001)
        ).status_code
        == 200
    )
    body = {
        "receipt_id": str(uuid4()),
        "artifact_id": owner["legacy_mod_id"],
        "installed_version": "1.0.1",
        "package_sha256": sha256(raw).hexdigest(),
        "stage": "install_failed",
        "observed_at": "2026-01-01T12:00:00Z",
    }
    assert client.post(url, json=body).status_code == 401
    assert (
        client.post(url, json={**body, "device_id": "fixture"}, headers=hdr(1002)).status_code
        == 422
    )
    assert (
        client.post(
            url, json={**body, "observed_at": "2026-01-01T12:00:00"}, headers=hdr(1002)
        ).status_code
        == 422
    )
    for _ in range(101):
        result = client.post(url, json={**body, "receipt_id": str(uuid4())}, headers=hdr(1002))
        assert result.status_code == 200
    first = client.get(url + "/1002", headers=hdr(1001)).json()["data"]
    assert len(first["receipts"]) == 100
    second = client.get(
        url + "/1002", params={"after": first["next_after"]}, headers=hdr(1001)
    ).json()["data"]
    assert len(second["receipts"]) == 1 and second["next_after"] is None
    assert all(
        r["verification_status"] == "pending_verification"
        for r in first["receipts"] + second["receipts"]
    )


def test_encoded_admin_authorize_identical_policy(receipts):
    import base64

    client, hdr, package, owner = receipts
    url = "/api/customer-service/employee-install-receipts/authorize/1002/encoded"
    raw = package()
    body = {"package_base64": base64.b64encode(raw).decode()}
    assert client.post(url, json=body, headers=hdr(1002)).status_code == 403
    assert (
        client.post(url, json={"package_base64": "invalid !!"}, headers=hdr(1001)).status_code
        == 422
    )
    assert (
        client.post(url, json={**body, "market_user_id": 1003}, headers=hdr(1001)).status_code
        == 422
    )
    result = client.post(url, json=body, headers=hdr(1001))
    assert result.status_code == 200
    assert result.json()["data"]["package_sha256"] == sha256(raw).hexdigest()
    assert client.post(url.replace("1002", "1003"), json=body, headers=hdr(1001)).status_code == 403

@pytest.mark.parametrize("state", ["deleted", "disabled", "suspended", "blocked"])
def test_inactive_existing_jwt_cannot_grant_or_report(receipts, state):
    client, hdr, package, owner = receipts
    url = "/api/customer-service/employee-install-receipts"
    raw = package()
    admin, customer = hdr(1001), hdr(1002)
    files = {"package": ("fixture.xcemp", raw)}
    assert client.post(url + "/authorize/1002", files=files, headers=admin).status_code == 200
    body = {"receipt_id": str(uuid4()), "artifact_id": owner["legacy_mod_id"],
            "installed_version": "1.0.1", "package_sha256": sha256(raw).hexdigest(),
            "stage": "installed", "observed_at": "2026-01-01T12:00:00Z"}
    with get_session_factory()() as db:
        db.query(User).filter_by(id=1002).update({"account_state": state})
        db.commit()
    assert client.get(url + "/authorized", headers=customer).status_code == 403
    assert client.post(url, headers=customer, json=body).status_code == 403
    assert client.post(url + "/authorize/1002", files=files, headers=admin).status_code == 403
    with get_session_factory()() as db:
        db.query(User).filter_by(id=1001).update({"account_state": state})
        db.commit()
    assert client.get(url + "/1002", headers=admin).status_code == 403
    assert client.post(url + "/authorize/1002", files=files, headers=admin).status_code == 403
