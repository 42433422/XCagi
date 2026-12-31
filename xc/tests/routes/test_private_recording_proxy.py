import hashlib

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.application import market_account, private_delivery_sync
from app.fastapi_routes import private_mod_delivery_routes as route
from app.infrastructure.auth import dependencies


def test_original_desktop_proxy_preserves_owner_and_ticket(monkeypatch):
    origins = []
    state = {"owner": 4, "authorized": True, "impersonating": False}
    raw = b"SYNTHETIC VIDEO BYTES FROM MARKET FIXTURE"
    record = {
        "owner_id": 4,
        "ticket_id": 7,
        "asset_id": 8,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "size_bytes": len(raw),
        "integrity_ok": True,
    }

    def identity(request):
        if state["impersonating"]:
            raise HTTPException(403, "no impersonation")
        return "local-owner", state["owner"]

    async def resolve(sid, *, allow_latest=True):
        assert sid == "fixture-session" and allow_latest is False
        return "fixture-owner-only" if state["authorized"] else ""

    monkeypatch.setattr(private_delivery_sync, "_identity", identity)
    monkeypatch.setattr(market_account, "resolve_valid_market_access_token", resolve)
    monkeypatch.setattr(dependencies, "session_id_from_request", lambda req: "fixture-session")
    monkeypatch.setattr(market_account, "_market_api_base_url", lambda: "https://market.invalid")

    def transport(req):
        assert req.headers["Authorization"] == "Bearer fixture-owner-only"
        origins.append((req.method, req.url.path))
        if req.url.path.endswith("/8/analyze"):
            assert req.method == "POST" and record["sha256"].encode() in req.content
            return httpx.Response(200, json={**record, "brief": {"steps": ["test"]}})
        if req.method == "POST":
            assert (
                b"owner_confirmed" in req.content
                and b"segment_index" in req.content
                and b"source_start_ms" in req.content
            )
            assert b"video/mp4" in req.content and b"clip bytes" in req.content
            return httpx.Response(200, json=record)
        if req.url.path.endswith("/recordings"):
            return httpx.Response(200, json={"ticket_id": 7, "recordings": [record]})
        return httpx.Response(200, content=raw)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real(**kwargs, transport=httpx.MockTransport(transport)),
    )
    app = FastAPI()
    app.include_router(route.router)
    client = TestClient(app)
    path = "/private-delivery/requests/7/recordings"
    analyze = path + "/8/analyze"
    consent = {"sha256": record["sha256"], "owner_reviewed": "true"}
    assert client.post(analyze, data={"sha256": record["sha256"]}).status_code == 400
    assert not origins
    assert client.post(analyze, data=consent).json()["brief"]["steps"] == ["test"]
    assert client.post(analyze, data={**consent, "sha256": "bad"}).status_code == 422
    assert client.get(path).status_code == 200
    assert client.get(path + "/9/file").status_code == 404
    assert not any(p.endswith("/9/file") for _, p in origins)
    assert client.get(path + "/8/file").content == raw
    opts = {"owner_confirmed": "true", "segment_index": "1", "source_start_ms": "1000"}
    assert (
        client.post(
            path, data=opts, files={"file": ("clip.mp4", b"clip bytes", "video/mp4")}
        ).status_code
        == 200
    )
    n = len(origins)
    assert (
        client.post(
            path,
            data={**opts, "owner_confirmed": "false"},
            files={"file": ("clip.mp4", b"clip bytes", "video/mp4")},
        ).status_code
        == 400
        and len(origins) == n
    )
    state["authorized"] = False
    assert client.get(path).status_code == 401 and len(origins) == n
    state["authorized"] = True
    state["impersonating"] = True
    assert client.get(path).status_code == 403 and len(origins) == n
    state["impersonating"] = False
    state["owner"] = 99
    assert client.get(path).status_code == 409
