"""Tests for the built-in Kellai module channel credential store and hub route."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.application import douyin_reception as reception
from app.domain.shared_services import kellai_channel_store as hub
from app.fastapi_routes import kellai_binding as routes


@pytest.fixture
def stores(tmp_path, monkeypatch):
    monkeypatch.setattr(hub, "_store_path", lambda: tmp_path / "channels.json")
    monkeypatch.setattr(reception.wallet, "_store_path", lambda: tmp_path / "binding.json")
    return tmp_path


def test_form_credentials_metadata_has_no_secret(stores):
    scope = ("t1", "u1", "o1")
    saved = hub.save_form(scope, "wecom", {"corp_id": "ww123456", "agent_id": "10001", "secret": "top-secret-value"})
    assert saved["has_credential"] is True
    raw = (hub._store_path()).read_text(encoding="utf-8")
    assert "top-secret-value" not in raw
    listed = hub.list_channels(scope)
    assert len(listed) == 1 and listed[0]["public"] == {"corp_id": "ww123456", "agent_id": "10001"}
    assert hub.list_channels(("t2", "u2", "o2")) == []
    hub.remove(scope, saved["entry_id"])
    assert hub.list_channels(scope) == []


@pytest.mark.parametrize("bad", [{"corp_id": "ww", "agent_id": "1", "secret": ""}])
def test_form_credentials_validate_required_fields(stores, bad):
    with pytest.raises(ValueError):
        hub.save_form(("t", "u", "o"), "wecom", bad)


def test_single_account_douyin_binding_and_xiaox_sync(stores):
    scope = ("t", "u", "o")
    part = "persist:douyin-" + "a" * 32
    slug = "MS4wLjABAAAA1234567890"
    saved = hub.save_douyin(
        scope, account_number="reception01", profile=slug, nickname="修茈小x", partition=part, cookie_backup=True,
    )
    assert saved["source"] == "kellai" and saved["has_credential"]
    binding = reception.wallet.browser_reception_scope(scope)
    assert reception.wallet.reception_session(scope, binding) == (part, True)
    assert reception.wallet.reception_profile(scope, binding, verified=(slug, "reception01")) == slug
    assert reception.wallet.browser_accounts(scope, ("self", "reception01"))["role"] == "接待账号"
    assert reception.wallet.browser_accounts(scope, (slug, "reception01"))["role"] == "本人账号"

    hub.record_xiaox_douyin(scope, account_number="reception01", profile=slug, owner_number="reception01", alias="修茈小x")
    listed = hub.list_channels(scope)
    assert len(listed) == 1 and listed[0]["source"] == "kellai" and listed[0]["used_by_xiaox"]

    other = ("t", "u", "o2")
    hub.record_xiaox_douyin(other, account_number="xiaox01", profile=slug, owner_number="boss01")
    xiaox_item = hub.list_channels(other)[0]
    assert xiaox_item["source"] == "xiaox" and xiaox_item["account_label"] == "xiaox01"

    hub.remove(scope, "douyin")
    with pytest.raises(PermissionError, match="客来来模块"):
        reception.wallet.browser_reception_scope(scope)


@pytest.mark.asyncio
async def test_open_returns_shared_partition_and_self_only(stores, monkeypatch):
    scope = ("t", "u", "o")
    part = "persist:douyin-" + "b" * 32
    slug = "MS4wLjABAAAA9876543210"
    hub.save_douyin(scope, account_number="reception01", profile=slug, nickname="", partition=part, cookie_backup=True)
    binding = reception.wallet.browser_reception_scope(scope)
    monkeypatch.setattr(reception, "account", lambda ctx: (scope, binding))
    monkeypatch.setattr("app.application.desktop_consent.platform_level", AsyncMock(return_value=6))
    opened = await reception.respond(None, {}, {"action": "open"})
    assert opened["partition"] == part and opened["self_only"] is True and opened["profile"] == slug


def test_hub_route_loopback_and_overview(stores):
    req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={})
    remote = SimpleNamespace(client=SimpleNamespace(host="10.1.2.3"), headers={})
    with pytest.raises(HTTPException) as err:
        routes._hub_scope(remote)
    assert err.value.status_code == 403
    scope = ("t", "u", "o")
    body = routes.ChannelHubBody(action="overview")
    from unittest.mock import patch

    with patch.object(routes, "_hub_scope", return_value=scope):
        data = routes.channel_hub(req, body)
    assert data["channels"] == [] and any(p["id"] == "douyin" for p in data["presets"])
