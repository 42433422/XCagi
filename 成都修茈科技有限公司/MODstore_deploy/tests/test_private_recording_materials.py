import hashlib
import json
import uuid

import av
from PIL import Image

from tests.conftest import auth_headers as auth_headers
from tests.conftest import client as client
from tests.conftest import isolated_modstore as isolated_modstore


def new_user(client):
    email = f"video_{uuid.uuid4().hex[:10]}@pytest.local"
    username = "video_" + uuid.uuid4().hex[:12]
    assert client.post("/api/auth/send-register-code", json={"email": email}).status_code == 202
    r = client.post(
        "/api/auth/register",
        json={
            "username": username,
            "password": "pytest-pass-12",
            "email": email,
            "verification_code": "999999",
        },
    )
    assert r.status_code == 200, r.text
    return username, {"Authorization": "Bearer " + r.json()["access_token"]}


def test_private_recording_same_owner_original_http(client, auth_headers, tmp_path, monkeypatch):
    from modstore_server.customer_service_delivery_models import custom_delivery_evidence
    from modstore_server.models import User, get_session_factory
    from modstore_server.models_cs import CustomerServiceSession, CustomerServiceTicket

    monkeypatch.setenv("MODSTORE_DATA_DIR", str(tmp_path / "private-assets"))
    n1, h1 = new_user(client)
    n2, h2 = new_user(client)
    with get_session_factory()() as db:
        u1 = db.query(User).filter_by(username=n1).one()
        u2 = db.query(User).filter_by(username=n2).one()
        oid = int(u1.id)
        oid2 = int(u2.id)
        ids = []
        for owner in (oid, oid2):
            s = CustomerServiceSession(user_id=owner, channel="web", status="open")
            db.add(s)
            db.flush()
            t = CustomerServiceTicket(
                session_id=s.id,
                user_id=owner,
                ticket_no=uuid.uuid4().hex,
                intent="custom_delivery",
                status="processing",
                evidence_json='{"kind":"employee"}',
                lock_version=0,
            )
            db.add(t)
            db.flush()
            ids.append(int(t.id))
        quote = {
            "status": "sent",
            "revision": 2,
            "terms_sha256": "a" * 64,
            "amount": 999,
            "currency": "CNY",
        }
        original = db.get(CustomerServiceTicket, ids[0])
        original.evidence_json = json.dumps({"kind": "employee", "crm": {"quote": quote}})
        db.commit()
    source = tmp_path / "synthetic.mp4"
    with av.open(str(source), "w") as out:
        stream = out.add_stream("mpeg4", rate=4)
        stream.width = 320
        stream.height = 240
        stream.pix_fmt = "yuv420p"
        for i in range(12):
            for packet in stream.encode(
                av.VideoFrame.from_image(
                    Image.new("RGB", (320, 240), ("red", "green", "blue")[i // 4])
                )
            ):
                out.mux(packet)
        for packet in stream.encode():
            out.mux(packet)
    data = source.read_bytes()
    url = f"/api/workbench/studio-assets/custom-delivery/{ids[0]}/recordings"

    def post(headers, **overrides):
        opts = {
            "owner_confirmed": "true",
            "segment_index": "1",
            "source_start_ms": "1000",
            **overrides,
        }
        return client.post(
            url, headers=headers, data=opts, files={"file": ("synthetic.mp4", data, "video/mp4")}
        )

    assert post(h2).status_code == 404
    assert post(h1, owner_confirmed="false").status_code == 400
    invalid = client.post(
        url,
        headers=h1,
        data={"owner_confirmed": "true", "segment_index": "1", "source_start_ms": "1000"},
        files={"file": ("synthetic.mp4", b"not a video", "video/mp4")},
    )
    assert invalid.status_code == 400
    ok = post(h1)
    assert ok.status_code == 200, ok.text
    v = ok.json()
    assert (
        v["owner_id"] == oid
        and v["ticket_id"] == ids[0]
        and v["sha256"] == hashlib.sha256(data).hexdigest()
    )
    assert v["duration_ms"] == 3000 and not v["privacy_reviewed"]
    from modstore_server import llm_api_merged

    calls = []

    async def vision(request, body, db, user):
        assert body.model == "auto" and not body.allow_failover
        parts = body.messages[-1].content
        assert len(parts) == 6 and parts[1]["image_url"]["url"].startswith(
            "data:image/jpeg;base64,"
        )
        calls.append(body.client_request_id)
        return {
            "ok": True,
            "content": json.dumps(
                dict(
                    steps=["1000 ms 红色"],
                    requirements=["切换颜色"],
                    issues=[],
                    acceptance=["确认蓝色"],
                    questions=[],
                )
            ),
            "request_id": "reviewed",
        }

    monkeypatch.setattr(llm_api_merged, "llm_chat", vision)
    analysis = f"{url}/{v['asset_id']}/analyze"
    review = {"owner_reviewed": "true", "sha256": v["sha256"]}
    assert (
        client.post(analysis, headers=h1, data={"sha256": v["sha256"]}).status_code
        == 400
    )
    assert client.post(analysis, headers=h2, data=review).status_code == 404
    assert (
        client.post(
            analysis, headers=h1, data={**review, "sha256": "wrong"}
        ).status_code
        == 404
    )
    assert not calls
    for _ in range(2):
        got = client.post(analysis, headers=h1, data=review)
        assert got.status_code == 200, got.text
        assert got.json()["brief"]["acceptance"] == ["确认蓝色"]
    assert len(calls) == 1
    assert (
        client.get(url, headers=h1).json()["recordings"][0]["brief"]
        == got.json()["brief"]
    )
    assert post(h1).status_code == 409
    assert post(h1, segment_index="2", source_start_ms="3000").status_code == 409
    ok2 = post(h1, segment_index="2", source_start_ms="4000")
    assert ok2.status_code == 200, ok2.text
    assert client.get(url, headers=h2).status_code == 404
    records = client.get(url, headers=h1).json()["recordings"]
    assert len(records) == 2 and all(x["integrity_ok"] for x in records)
    fil = f"/api/workbench/studio-assets/{v['asset_id']}/file"
    denied = client.get(fil, headers=h2)
    assert denied.status_code == 404 and denied.content != data
    allowed = client.get(fil, headers=h1)
    assert allowed.status_code == 200 and allowed.content == data
    assert allowed.headers.get("Cache-Control") == "private, no-store"
    with get_session_factory()() as db:
        original = db.get(CustomerServiceTicket, ids[0])
        other = db.get(CustomerServiceTicket, ids[1])
        assert (
            original.status == "processing"
            and len(custom_delivery_evidence(original)["recording_materials"]) == 2
            and "recording_materials" not in custom_delivery_evidence(other)
        )
        assert custom_delivery_evidence(original)["crm"]["quote"] == quote

    assert (
        client.patch(
            f'/api/workbench/studio-assets/{v["asset_id"]}',
            headers=h1,
            json={"metadata": {"recording_ticket_id": ids[1]}},
        ).status_code
        == 409
    )
    from modstore_server.models import UserStudioAsset

    with get_session_factory()() as db:
        row = db.get(UserStudioAsset, v["asset_id"])
        path = tmp_path / "private-assets" / row.storage_relpath
    path.write_bytes(b"x" * len(data))
    assert client.get(fil, headers=h1).status_code == 409
    assert client.get(url, headers=h1).json()["recordings"][0]["integrity_ok"] is False
