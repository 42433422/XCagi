"""Failed signed Mod updates roll back to verified previous code with honest receipts."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.infrastructure.mods import install_receipts, mod_manager, trusted_keys
from app.infrastructure.mods.hooks import get_hook_manager
from app.infrastructure.mods.package import ModPackage

XC_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def signed_env(tmp_path, monkeypatch):
    mid = f"rollback-probe-{uuid.uuid4().hex[:8]}"
    key = Ed25519PrivateKey.generate()
    secret = tmp_path / "signing.pem"
    secret.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    public_pem = tmp_path / "trusted-public.pem"
    public_pem.write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    monkeypatch.setattr(trusted_keys, "load_trusted_public_keys", lambda: [key.public_key()])
    mods_root = tmp_path / "mods"
    mods_root.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    manager = mod_manager.ModManager(mods_root=str(mods_root))
    built = 0

    def sign_and_pack(source: Path) -> str:
        return ModPackage(str(source)).create_package(
            str(tmp_path / f"packages-{uuid.uuid4().hex[:6]}"),
            include_signature=True,
            private_key=str(secret),
        )

    def build(version: str, init_body: str, marker: str) -> str:
        nonlocal built
        built += 1
        source = tmp_path / f"source-{built}"
        (source / "backend").mkdir(parents=True)
        manifest = {
            "id": mid,
            "name": "Rollback Probe",
            "version": version,
            "artifact": "mod",
            "scope": "global",
            "public_listing": True,
            "backend": {"entry": "main", "init": "init_mod"},
        }
        (source / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        (source / "backend/main.py").write_text(
            f"MARKER = {marker!r}\nVERSION = {version!r}\ndef init_mod(mod_id=None):\n    {init_body}\n",
            encoding="utf-8",
        )
        return sign_and_pack(source)

    try:
        yield {
            "mid": mid,
            "root": mods_root,
            "manager": manager,
            "build": build,
            "public_pem": public_pem,
            "tmp_path": tmp_path,
            "env": {
                **os.environ,
                "HOME": str(home),
                "WORKSPACE_ROOT": str(tmp_path / "workspace"),
                "XCAGI_MOD_PUBLIC_KEY": str(public_pem),
                "XCAGI_REQUIRE_SIGNED_MODS": "1",
                "PYTHONPATH": os.pathsep.join(
                    filter(None, [str(XC_ROOT), os.environ.get("PYTHONPATH", "")])
                ),
            },
        }
    finally:
        manager.unload_mod(mid)
        mod_manager.get_mod_registry().unregister_mod(mid)
        get_hook_manager().unsubscribe_mod(mid)


def _sha(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _restart_load(signed_env, mid: str) -> dict:
    code = (
        "import json, sys\n"
        "from app.infrastructure.mods.mod_manager import ModManager\n"
        "from app.infrastructure.mods.install_receipts import read_verified_install\n"
        "m = ModManager(mods_root=sys.argv[1])\n"
        "ok = m.load_mod(sys.argv[2])\n"
        "mod = m.get_mod(sys.argv[2])\n"
        "r = read_verified_install(sys.argv[2], mods_root=sys.argv[1])\n"
        "print('RESULT=' + json.dumps({'ok': ok, 'loaded_version': getattr(mod, 'version', None), "
        "'marker': m._backend_entry_modules.get(sys.argv[2]) and getattr(m._backend_entry_modules[sys.argv[2]], 'MARKER', None), "
        "'receipt': r, 'failures': m.get_recent_load_failures()}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code, str(signed_env["root"]), mid],
        env=signed_env["env"],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=XC_ROOT,
    )
    lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT=")]
    payload = json.loads(lines[-1][len("RESULT=") :]) if lines else None
    return {"rc": proc.returncode, "payload": payload, "stderr": proc.stderr[-1500:]}


def _install_previous(signed_env, version: str = "1.0.0") -> str:
    pkg = signed_env["build"](version, "return None", "old-code")
    ok, msg, _ = signed_env["manager"].install_mod_package(
        pkg, verify_signature=True, activate=True, owner_scope="tenant:1"
    )
    assert ok, msg
    return _sha(pkg)


@pytest.mark.parametrize("exc_name", ["RuntimeError", "ValueError"])
def test_staged_update_init_failure_auto_rolls_back_and_restores_old_runtime(signed_env, exc_name):
    mid = signed_env["mid"]
    root = signed_env["root"]
    old_sha = _install_previous(signed_env)
    bad_pkg = signed_env["build"](
        "1.0.2", f"raise {exc_name}('health check rejected update')", "bad-new"
    )

    ok, msg, _ = signed_env["manager"].install_mod_package(
        bad_pkg, verify_signature=True, activate=True, owner_scope="tenant:1"
    )
    assert ok and "重启后生效" in msg
    staged = install_receipts.read_verified_install(mid, mods_root=str(root))
    assert staged["requires_restart"] is True
    assert staged["package_version"] == "1.0.2"

    first = _restart_load(signed_env, mid)
    assert first["rc"] == 0, first["stderr"]
    assert first["payload"]["ok"] is True, first["stderr"]
    assert first["payload"]["loaded_version"] == "1.0.0"
    assert first["payload"]["marker"] == "old-code"
    receipt = first["payload"]["receipt"]
    assert receipt["package_version"] == "1.0.0"
    assert receipt["package_sha256"] == old_sha
    assert receipt["requires_restart"] is False
    failure = receipt.get("last_update_failure") or {}
    assert failure.get("status") == "rolled_back"
    assert failure.get("target_sha256") == _sha(bad_pkg)
    assert failure.get("restored_sha256") == old_sha
    assert "health check rejected update" in failure.get("error", "")

    second = _restart_load(signed_env, mid)
    assert second["rc"] == 0, second["stderr"]
    assert second["payload"]["loaded_version"] == "1.0.0"
    assert not list((root / ".install-receipts" / mid).glob("pending-*"))


def test_non_restart_install_init_failure_rolls_back_in_process(signed_env):
    mid = signed_env["mid"]
    manager = signed_env["manager"]
    root = signed_env["root"]
    old_sha = _install_previous(signed_env)
    manager.unload_mod(mid)
    bad_pkg = signed_env["build"]("1.0.2", "raise RuntimeError('non-restart init boom')", "bad-new")

    ok, msg, _ = manager.install_mod_package(
        bad_pkg, verify_signature=True, activate=True, owner_scope="tenant:1"
    )
    assert ok is False
    assert "回滚" in msg and "1.0.0" in msg
    assert manager.load_mod(mid) is True
    assert manager.get_mod(mid).version == "1.0.0"
    receipt = install_receipts.read_verified_install(mid, mods_root=str(root))
    assert receipt["package_version"] == "1.0.0"
    assert receipt["package_sha256"] == old_sha
    assert receipt["requires_restart"] is False
    assert (receipt.get("last_update_failure") or {}).get("target_sha256") == _sha(bad_pkg)


def test_runtime_error_in_mod_init_does_not_abort_other_mods(signed_env, monkeypatch):
    other_id = f"healthy-{uuid.uuid4().hex[:8]}"
    manager = signed_env["manager"]
    bad_pkg = signed_env["build"]("1.0.0", "raise RuntimeError('plugin runtime crash')", "bad")
    assert manager.install_mod_package(
        bad_pkg, verify_signature=True, activate=False, owner_scope="tenant:1"
    )[0]

    key = Ed25519PrivateKey.generate()
    secret = signed_env["tmp_path"] / "second-signing.pem"
    secret.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    source = signed_env["tmp_path"] / f"healthy-src-{other_id}"
    (source / "backend").mkdir(parents=True)
    (source / "manifest.json").write_text(
        json.dumps(
            {"id": other_id, "name": "Healthy", "version": "1.0.0", "backend": {"entry": "main"}}
        )
    )
    (source / "backend/main.py").write_text("VALUE = 'ok'\n")
    good_pkg = ModPackage(str(source)).create_package(
        str(signed_env["tmp_path"] / "pkgs2"), include_signature=True, private_key=str(secret)
    )
    monkeypatch.setattr(
        trusted_keys,
        "load_trusted_public_keys",
        lambda: [
            serialization.load_pem_public_key(Path(signed_env["public_pem"]).read_bytes()),
            key.public_key(),
        ],
    )
    assert manager.install_mod_package(
        good_pkg, verify_signature=True, activate=False, owner_scope="tenant:1"
    )[0]

    try:
        loaded = manager.load_all_mods()
    finally:
        manager.unload_mod(other_id)
        mod_manager.get_mod_registry().unregister_mod(other_id)
        get_hook_manager().unsubscribe_mod(other_id)
    assert signed_env["mid"] not in loaded
    assert other_id in loaded


def test_non_restart_http_mount_exception_rolls_back(signed_env, monkeypatch):
    mid = signed_env["mid"]
    manager = signed_env["manager"]
    root = signed_env["root"]
    old_sha = _install_previous(signed_env)
    manager.unload_mod(mid)
    bad_pkg = signed_env["build"]("1.0.2", "return None", "bad-routes")

    def fail_once(pkg_mod_id: str) -> bool:
        raise RuntimeError("http route mount failed")

    monkeypatch.setattr(manager, "register_installed_mod_http_routes", fail_once)
    ok, msg, _ = manager.install_mod_package(
        bad_pkg, verify_signature=True, activate=True, owner_scope="tenant:1"
    )
    assert ok is False and "回滚" in msg and "1.0.0" in msg
    receipt = install_receipts.read_verified_install(mid, mods_root=str(root))
    assert receipt["package_version"] == "1.0.0" and receipt["package_sha256"] == old_sha
    assert (receipt.get("last_update_failure") or {}).get("stage") == "http_routes"


def test_rollback_refuses_tampered_previous_archive_without_crashing_host(signed_env):
    mid = signed_env["mid"]
    root = signed_env["root"]
    old_sha = _install_previous(signed_env)
    bad_pkg = signed_env["build"]("1.0.2", "raise ValueError('init failed')", "bad-new")
    assert signed_env["manager"].install_mod_package(
        bad_pkg, verify_signature=True, activate=True, owner_scope="tenant:1"
    )[0]

    archive = root / ".install-receipts" / mid / (old_sha + ".zip")
    archive.write_bytes(b"tampered archive")
    result = install_receipts.rollback_failed_install(
        mid, mods_root=str(root), stage="update_activate", error="init failed"
    )
    assert result[0] is False
    assert "old-code" in (root / mid / "backend/main.py").read_text()

    restart = _restart_load(signed_env, mid)
    assert restart["rc"] == 0, restart["stderr"]
    assert restart["payload"]["ok"] is False
    assert "old-code" not in (root / mid / "backend/main.py").read_text()
    assert any(f.get("stage") == "rollback" for f in restart["payload"]["failures"])
