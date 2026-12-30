"""Verify real generated signatures for the four existing market SKUs."""
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.infrastructure.mods.package import ModPackage


@pytest.mark.parametrize("mod_id", ["xcagi-super-codex", "xcagi-super-cursor", "xcagi-super-claude", "xcagi-super-trae"])
def test_existing_four_skus_roundtrip_real_test_signature(tmp_path, monkeypatch, mod_id):
    from app.infrastructure.mods import trusted_keys

    source = Path(__file__).resolve().parents[1] / "mods" / "tools" / mod_id
    key = Ed25519PrivateKey.generate()
    pem = tmp_path / "synthetic-signing-key.pem"
    pem.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    monkeypatch.setattr(trusted_keys, "load_trusted_public_keys", lambda: [key.public_key()])
    monkeypatch.setenv("XCAGI_REQUIRE_SIGNED_MODS", "1")
    built = ModPackage(str(source)).create_package(str(tmp_path / "packages"), True, str(pem))
    path, manifest = ModPackage.extract_package(built, str(tmp_path / "verified"), verify_signature=True)
    assert manifest["id"] == mod_id and manifest["version"] == "1.0.0"
    assert manifest["artifact"] == "mod" and manifest["primary"] is False
    assert manifest["public_listing"] is True
    assert manifest["required_entitlement_mod_ids"] == [mod_id]
    assert manifest["dependencies"]["host:super-employee"] == "==1"
    assert Path(path, "frontend/runtime/index.js").is_file()
