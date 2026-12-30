"""The four existing market identities remain signed installable packages."""
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException

from app.infrastructure.mods.package import ModPackage
from app.mod_sdk.super_employee_market import (
    SUPER_CONTACT_TO_MOD,
    SUPER_MOD_TO_TOOL,
    market_only_enabled,
    require_super_install,
    visible_super_employee_ids,
)


def test_cutover_defaults_on_and_requires_live_authorized_runtime(monkeypatch):
    from app.mod_sdk import runtime_frontend

    monkeypatch.delenv("XCAGI_SUPER_EMPLOYEE_MARKET_ONLY", raising=False)
    assert market_only_enabled()
    authorized = set()
    calls = []

    def original_gate(request, mod_id):
        calls.append(mod_id)
        if mod_id not in authorized:
            raise HTTPException(403, "fixture no installation")

    monkeypatch.setattr(runtime_frontend, "authorized_runtime", original_gate)
    assert visible_super_employee_ids(object()) == set()
    authorized.add("xcagi-super-codex")
    assert visible_super_employee_ids(object()) == {"codex-super-employee"}
    require_super_install(object(), "codex")
    with pytest.raises(HTTPException):
        require_super_install(object(), "cursor")
    authorized.clear()
    assert visible_super_employee_ids(object()) == set()
    with pytest.raises(HTTPException):
        require_super_install(object(), "codex")
    assert set(calls) == set(SUPER_MOD_TO_TOOL)
    monkeypatch.setenv("XCAGI_SUPER_EMPLOYEE_MARKET_ONLY", "0")
    assert not market_only_enabled()
    assert visible_super_employee_ids(object()) == set(SUPER_CONTACT_TO_MOD)
    require_super_install(object(), "codex")
