"""模块安装后即时挂载 HTTP 路由的回归测试。"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from app.infrastructure.mods.manifest import ModMetadata
from app.infrastructure.mods.mod_manager import ModManager


def _signed_manager_fixture(tmp_path, monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from app.infrastructure.mods import trusted_keys
    from app.infrastructure.mods.package import ModPackage

    key = Ed25519PrivateKey.generate()
    secret = tmp_path / "synthetic-signing.pem"
    secret.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    public = (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    monkeypatch.setattr(trusted_keys, "TRUSTED_MOD_PUBLIC_KEYS_PEM", (public,))
    monkeypatch.delenv("XCAGI_MOD_PUBLIC_KEY", raising=False)
    monkeypatch.setenv("XCAGI_REQUIRE_SIGNED_MODS", "1")
    mods = tmp_path / "installed-mods"
    mods.mkdir()
    manager = ModManager(mods_root=str(mods))
    registry = MagicMock()
    registry.get_mod_metadata.return_value = None
    monkeypatch.setattr("app.infrastructure.mods.mod_manager.get_mod_registry", lambda: registry)

    def package(version="2.0.0", content="new", *, signed=True, manifest_extra=None):
        source = tmp_path / ("source-" + version)
        source.mkdir(exist_ok=True)
        manifest = {"id": "fixture-mod", "name": "Fixture", "version": version}
        manifest.update(manifest_extra or {})
        (source / "manifest.json").write_text(json.dumps(manifest))
        (source / "logic.py").write_text(content)
        return ModPackage(str(source)).create_package(
            str(tmp_path / "packages"),
            include_signature=signed,
            private_key=str(secret) if signed else None,
        )

    return manager, package, registry


def test_activate_registers_http_routes_for_backend_mod(tmp_path, monkeypatch):
    mm, package, _ = _signed_manager_fixture(tmp_path, monkeypatch)
    with (
        patch.object(mm, "load_mod", return_value=True),
        patch.object(mm, "register_installed_mod_http_routes", return_value=True) as mount,
    ):
        ok, msg, _ = mm.install_mod_package(
            package(manifest_extra={"backend": {"entry": "main"}}), activate=True
        )
    assert ok is True
    assert "安装成功" in msg
    mount.assert_called_once_with("fixture-mod")


def test_activate_skips_http_routes_without_backend_entry(tmp_path, monkeypatch):
    mm, package, _ = _signed_manager_fixture(tmp_path, monkeypatch)
    with (
        patch.object(mm, "load_mod", return_value=True),
        patch.object(mm, "register_installed_mod_http_routes") as mount,
    ):
        ok, _, _ = mm.install_mod_package(package(), activate=True)
    assert ok is True
    mount.assert_not_called()


def test_live_app_route_mount_keeps_spa_fallback_last(tmp_path, monkeypatch):
    from fastapi import FastAPI

    from app.infrastructure.mods import mod_manager as module

    mm = ModManager(mods_root=str(tmp_path))
    app = FastAPI()
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr("app.fastapi_app.factory.current_fastapi_app", lambda: app)
    monkeypatch.setattr(
        module,
        "_register_single_mod_http_routes",
        lambda target, manager, mod_id: calls.append((target, manager, mod_id)) or True,
    )
    monkeypatch.setattr(
        "app.fastapi_routes.spa_fallback.ensure_spa_fallback_last",
        lambda target: calls.append(("spa", target)),
    )
    assert mm.register_installed_mod_http_routes("fixture-mod") is True
    assert calls == [(app, mm, "fixture-mod"), ("spa", app)]


def test_live_app_route_mount_without_host_app_is_noop(tmp_path, monkeypatch):
    mm = ModManager(mods_root=str(tmp_path))
    monkeypatch.setattr("app.fastapi_app.factory.current_fastapi_app", lambda: None)
    assert mm.register_installed_mod_http_routes("fixture-mod") is False
