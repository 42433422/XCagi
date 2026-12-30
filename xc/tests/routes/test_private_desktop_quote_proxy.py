import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.application import market_account, private_delivery_sync
from app.fastapi_routes import private_mod_delivery_routes as route
from app.infrastructure.auth import dependencies


def test_quote_relay_exact_user_version_and_receipt(monkeypatch):
    requests = []
    state = {
        "owner": 4,
        "authorized": True,
        "returned_owner": 4,
        "returned_revision": 2,
        "returned_decision": "accept",
    }
    digest = "a" * 64
    body = {"revision": 2, "terms_sha256": digest, "action": "accept"}

    def identity(request):
        if state["owner"] == 99:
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
        import json

        requests.append(req)
        assert req.headers["Authorization"] == "Bearer fixture-owner-only"
        assert (
            req.method == "POST"
            and req.url.path == "/api/customer-service/custom-deliveries/7/quote-decision"
        )
        assert json.loads(req.content) == body
        return httpx.Response(
            200,
            json={
                "id": 7,
                "user_id": state["returned_owner"],
                "custom_delivery": {
                    "crm": {
                        "quote": {
                            "revision": state["returned_revision"],
                            "terms_sha256": digest,
                            "customer_decision": state["returned_decision"],
                        }
                    }
                },
            },
        )

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real(**kwargs, transport=httpx.MockTransport(transport)),
    )
    app = FastAPI()
    app.include_router(route.router)
    client = TestClient(app)
    path = "/private-delivery/requests/7/quote-decision"
    response = client.post(path, json=body)
    assert response.status_code == 200, response.text
    assert response.json()["success"] is True
    n = len(requests)
    assert client.post(path, json={**body, "user_id": 5}).status_code == 422 and len(requests) == n
    assert (
        client.post(path, json={**body, "revision": True}).status_code == 422 and len(requests) == n
    )
    state["authorized"] = False
    assert client.post(path, json=body).status_code == 401 and len(requests) == n
    state["authorized"] = True
    state["owner"] = 99
    assert client.post(path, json=body).status_code == 403 and len(requests) == n
    state["owner"] = 4
    state["returned_owner"] = 5
    assert client.post(path, json=body).status_code == 409
    state["returned_owner"] = 4
    state["returned_revision"] = 1
    assert client.post(path, json=body).status_code == 409
    state["returned_revision"] = 2
    state["returned_decision"] = "counter"
    assert client.post(path, json=body).status_code == 409
