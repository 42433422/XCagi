"""Signed package identity and restart-aware Mod installation state.

Receipts live outside Mod directories. A package cannot declare itself verified;
the retained archive must pass the host's trusted-key verification on every read.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
import time
import uuid
import zipfile
from contextvars import ContextVar
from pathlib import Path
from threading import RLock
from typing import Any

from app.infrastructure.mods.publication_state import (
    JOURNAL,
    recover_mod_state,
)
from app.infrastructure.mods.publication_state import (
    publish_tree as _publish_tree,
)
from app.infrastructure.mods.publication_state import (
    read_receipt as _read,
)
from app.infrastructure.mods.publication_state import (
    write_receipt as _write,
)
from app.infrastructure.mods.state_lock import state_lock

PROCESS_ID = uuid.uuid4().hex
_LOCK = RLock()
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")


def _root(mods_root: str | None) -> Path:
    if mods_root is None:
        from app.infrastructure.mods.mod_manager import get_mod_manager

        mods_root = get_mod_manager().mods_root
    return Path(mods_root).resolve()


def _state_dir(root: Path, mod_id: str) -> Path:
    if not _ID.fullmatch(mod_id) or mod_id in {".", ".."}:
        raise ValueError("Invalid Mod package identity")
    path = root / ".install-receipts" / mod_id
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("Invalid Mod receipt directory")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def no_installation_state(mods_root: str, mod_id: str) -> bool:
    """Read-only discovery hint. Any installation evidence still requires full verification."""
    if not _ID.fullmatch(mod_id):
        return False
    state = Path(mods_root) / ".install-receipts" / mod_id
    try:
        if state.parent.is_symlink() or state.is_symlink():
            return False
        return all(
            item.name == ".state.lock" and not item.is_symlink() and item.is_file()
            for item in state.iterdir()
        )
    except FileNotFoundError:
        return True
    except OSError:
        return False


def recover_before_discovery(mods_root: str) -> None:
    """Recover Mods temporarily missing from the filesystem scan after a writer died."""
    receipts = _root(mods_root) / ".install-receipts"
    if not receipts.is_dir() or receipts.is_symlink():
        return
    for state in receipts.iterdir():
        if state.is_symlink() or not state.is_dir() or not _ID.fullmatch(state.name):
            continue
        if any(
            os.path.lexists(state / name) for name in (JOURNAL, ".uninstalling", ".uninstalled")
        ):
            try:
                with _LOCK, state_lock(state):
                    recover_mod_state(state)
            except OSError:
                # A live writer or an inconsistent journal cannot authorize a load;
                # activate_pending_install checks again under the same lock.
                continue


def _signed_files(package: Path) -> tuple[dict[str, Any], dict[str, str]] | None:
    from app.infrastructure.mods.package_signing import verify_signed_package_bytes

    with zipfile.ZipFile(package) as archive:
        if "META-INF/signature.json" not in archive.namelist():
            return None
    verified = verify_signed_package_bytes(package.read_bytes())
    return verified["manifest"], verified["files_sha256"]


def _files_match(directory: Path, files: dict[str, str]) -> bool:
    if directory.is_symlink() or not directory.is_dir():
        return False
    for relative, checksum in files.items():
        path = directory / relative
        if not path.resolve().is_relative_to(directory.resolve()) or path.is_symlink():
            return False
        if hashlib.sha256(path.read_bytes()).hexdigest() != checksum:
            return False
    for path in directory.rglob("*"):
        if path.is_symlink():
            return False
        if path.is_file() and "__pycache__" not in path.relative_to(directory).parts:
            relative = path.relative_to(directory).as_posix()
            if relative not in files and relative != "META-INF/signature.json":
                return False
    return True


class DependencyConflict(ValueError):
    """An install or removal would leave a signed tool without its dependency."""


def check_tool_dependencies(state: Path, candidate=None, owner=""):
    from packaging.specifiers import SpecifierSet

    from app.mod_sdk.erp_domain_compat import ERP_DOMAIN_BRIDGE_MOD_ID

    from .manifest import _normalize_dependencies, is_host_dependency

    def needs(manifest):
        return (
            _normalize_dependencies(manifest.get("dependencies"))
            if manifest.get("ai_tools")
            else {}
        )

    def matches(version, spec):
        return spec in ("", "*") or version in SpecifierSet(spec)

    if candidate:
        for dep, spec in needs(candidate).items():
            if is_host_dependency(dep) or dep == ERP_DOMAIN_BRIDGE_MOD_ID:
                continue
            if dep == state.name or not _ID.fullmatch(dep):
                raise DependencyConflict("模块依赖标识无效")
            active = read_verified_active_install(dep, mods_root=str(state.parent.parent))
            latest = read_verified_install(dep, mods_root=str(state.parent.parent))
            if any(
                not row
                or row.get("owner_scope") not in ("", owner)
                or not matches(row["package_version"], spec)
                for row in (active, latest)
            ):
                raise DependencyConflict(f"请先安装或更新依赖模块 {dep} {spec}")
    if candidate and not (state / "receipt.json").exists():
        return
    blocked = set()
    for other in state.parent.iterdir():
        if (
            other == state
            or other.is_symlink()
            or not other.is_dir()
            or not _ID.fullmatch(other.name)
        ):
            continue
        current = _read(other / "receipt.json")
        if not current:
            continue
        for row in (
            current,
            _previous_active(current) if current.get("requires_restart") else None,
        ):
            signed = _verified_archive(other, other.name, row)
            if not signed:
                continue
            manifest = signed[0]
            spec = needs(manifest).get(state.name)
            if spec is not None and (not candidate or not matches(candidate["version"], spec)):
                blocked.add(other.name if manifest.get("public_listing") else "私有扩展")
    if blocked:
        raise DependencyConflict("请先卸载依赖当前模块的扩展 " + "、".join(sorted(blocked)))


def install_extracted(
    *,
    mods_root: str,
    extracted_root: str,
    manifest: dict[str, Any],
    package_path: str,
    verify_signature: bool,
    was_loaded: bool,
    owner_scope: str = "",
) -> bool:
    """Atomically install, retaining previous code and staging active updates.

    Return True if a new process is required. The active code directory is never
    replaced beneath a running backend (including its templates and lazy imports).
    """
    root = _root(mods_root)
    mid = str(manifest.get("id") or "")
    state = _state_dir(root, mid)
    with _LOCK, state_lock(state), state_lock(state.parent):
        recover_mod_state(state)
        target = root / mid
        if target.is_symlink():
            raise ValueError("Mod destination must not be a symlink")
        package = Path(package_path)
        signed = _signed_files(package) if verify_signature else None
        if signed and signed[0] != manifest:
            raise ValueError("Signed manifest does not match installed manifest")
        if signed and not _files_match(Path(extracted_root), signed[1]):
            raise ValueError("Extracted files differ from the signed package")
        digest = hashlib.sha256(package.read_bytes()).hexdigest()
        current = _read(state / "receipt.json")
        if current and current.get("owner_scope") != owner_scope:
            raise ValueError("Mod installation belongs to another owner")
        if (
            manifest.get("scope") == "account" or manifest.get("entitlement_mod_id")
        ) and not owner_scope:
            raise ValueError("Account Mod installation requires an owner")
        if signed and (current or manifest.get("ai_tools")):
            check_tool_dependencies(state, manifest, owner_scope)
        identical = bool(current and current.get("package_sha256") == digest)
        if (
            identical
            and current
            and Path(current["installed_root"]).is_dir()
            and (not signed or _files_match(Path(current["installed_root"]), signed[1]))
        ):
            return bool(current.get("requires_restart"))
        if not identical and current:
            if current.get("package_version") == str(manifest.get("version") or ""):
                raise ValueError("Mod version already exists with different package bytes")
            if signed and current.get("signature_verified") and manifest.get("public_listing"):
                from .manifest import release_version

                new = release_version(manifest.get("version"))
                old = release_version(current["package_version"])
                if not new or not old or new <= old:
                    raise ValueError("市场安装不能降级或覆盖同版本，请使用版本回滚")
        destination = state / ("pending-" + digest) if was_loaded else target
        archive = state / (digest + ".zip")
        if not archive.exists() or hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
            fd, temporary = tempfile.mkstemp(prefix=".archive-", dir=state)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(package.read_bytes())
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, archive)
            finally:
                Path(temporary).unlink(missing_ok=True)
        row = {
            "mod_id": mid,
            "package_version": str(manifest.get("version") or ""),
            "package_sha256": digest,
            "signature_verified": signed is not None,
            "installed_root": str(destination),
            "owner_scope": owner_scope,
            "requires_restart": was_loaded,
            "install_process_id": PROCESS_ID,
            "runtime_process_id": "",
            "runtime_status": "restart_required" if was_loaded else "installed",
        }
        if signed and current and current.get("signature_verified"):
            active = read_verified_active_install(mid, mods_root=mods_root)
            if active and active["package_sha256"] != digest:
                row["previous_active"] = _receipt_snapshot(active, keep_previous=was_loaded)
        with tempfile.TemporaryDirectory(prefix=".mod-install-", dir=root) as staging:
            staged = Path(staging) / mid
            shutil.copytree(extracted_root, staged)
            _publish_tree(staged, destination, state, row)
        return was_loaded


# Spawned query workers consume one host revision and never publish runtime state.
query_revision: ContextVar[tuple[tuple[str, str, str], ...]] = ContextVar(
    "query_revision", default=()
)


def activate_pending_install(mod_id: str, *, mods_root: str) -> bool:
    """Apply a staged package only in a different process, before loading it."""
    root = _root(mods_root)
    state = _state_dir(root, mod_id)
    with _LOCK, state_lock(state):
        recover_mod_state(state)
        row = _read(state / "receipt.json")
        if not row or not row.get("requires_restart"):
            return True
        if query_revision.get():
            active = read_verified_active_install(mod_id, mods_root=mods_root)
            return bool(
                active
                and (mod_id, active["package_sha256"], active["runtime_process_id"])
                in query_revision.get()
            )
        if row.get("install_process_id") == PROCESS_ID:
            return False
        pending = state / ("pending-" + str(row.get("package_sha256") or ""))
        if str(pending) != row.get("installed_root") or not pending.is_dir():
            raise ValueError("Pending Mod package is unavailable")
        if (
            row.get("signature_verified")
            and read_verified_install(mod_id, mods_root=mods_root) is None
        ):
            raise ValueError("Pending Mod signature or content changed")
        target = root / mod_id
        row.update(installed_root=str(target), requires_restart=False, runtime_status="installed")
        _publish_tree(pending, target, state, row)
        return True


def rollback_failed_install(
    mod_id: str,
    *,
    mods_root: str,
    stage: str,
    error: str,
    expected_failed_sha: str = "",
) -> tuple[bool, str]:
    """Atomically restore the previous verified active package and record the failed update."""
    if not _ID.fullmatch(mod_id):
        return False, "无效的 Mod 标识"
    from app.infrastructure.mods.package import (
        ModPackage,
        ModPackageError,
        ModSignatureError,
    )

    root = _root(mods_root)
    state = _state_dir(root, mod_id)
    try:
        with _LOCK, state_lock(state):
            recover_mod_state(state)
            current = _read(state / "receipt.json")
            if not current or current.get("mod_id") != mod_id:
                return False, "当前安装回执不存在，拒绝自动回滚"
            if expected_failed_sha and current.get("package_sha256") != expected_failed_sha:
                return False, "当前安装状态已变化，拒绝过期自动回滚"
            previous = _previous_active(current)
            if not previous or not previous.get("signature_verified"):
                return False, "没有可自动恢复的同所有者旧版本"
            verified = _verified_archive(state, mod_id, previous)
            if not verified:
                return False, "旧版本签名归档校验失败，拒绝自动回滚"
            manifest, expected_files = verified
            target = root / mod_id
            row = {
                "mod_id": mod_id,
                "package_version": str(manifest.get("version") or ""),
                "package_sha256": str(previous["package_sha256"]),
                "signature_verified": True,
                "installed_root": str(target),
                "owner_scope": current.get("owner_scope") or "",
                "requires_restart": False,
                "install_process_id": PROCESS_ID,
                "runtime_process_id": "",
                "runtime_status": "installed",
                "last_update_failure": {
                    "status": "rolled_back",
                    "stage": str(stage)[:64],
                    "from_version": str(current.get("package_version") or ""),
                    "to_version": str(manifest.get("version") or ""),
                    "target_sha256": str(current.get("package_sha256") or ""),
                    "restored_sha256": str(previous["package_sha256"]),
                    "error": str(error or "")[:480],
                    "recorded_at": time.time(),
                },
            }
            with tempfile.TemporaryDirectory(prefix=".mod-rollback-", dir=root) as tmp:
                extracted_path, _ = ModPackage.extract_package(
                    str(state / (str(previous["package_sha256"]) + ".zip")), tmp, verify_signature=True
                )
                if not _files_match(Path(extracted_path), expected_files):
                    return False, "旧版本归档解包内容与签名摘要不一致"
                staged = Path(tmp) / "restored" / mod_id
                shutil.copytree(extracted_path, staged)
                _publish_tree(staged, target, state, row)
    except (OSError, ValueError, zipfile.BadZipFile, ModPackageError, ModSignatureError) as e:
        return False, f"旧版本恢复失败：{str(e)[:300]}"
    return True, f"已自动回滚到 {row['package_version']}"


def visible_install_version(mod_id: str) -> str:
    """Project the signed package for this account without creating market lookup state."""
    from fastapi import HTTPException

    from app.domain.context.current_request import get_current_request
    from app.enterprise.mod_entitlements import is_mod_visible_for_enterprise
    from app.mod_sdk.runtime_frontend import authorized_install

    if not _ID.fullmatch(mod_id) or not is_mod_visible_for_enterprise(mod_id):
        return ""
    root = _root(None)
    state = root / ".install-receipts" / mod_id
    if state.parent.is_symlink() or state.is_symlink() or not (state / "receipt.json").is_file():
        return ""
    request = get_current_request()
    if request is not None:
        try:
            row, _, _ = authorized_install(request, mod_id, inventory=True)
        except HTTPException:
            return ""
    else:
        row = read_verified_install(mod_id)
        if not row or row.get("owner_scope"):
            return ""
    return row["package_version"]


def read_verified_install(mod_id: str, *, mods_root: str | None = None) -> dict[str, Any] | None:
    root = _root(mods_root)
    state = _state_dir(root, mod_id)
    return _verified_tree(root, mod_id, state, _read(state / "receipt.json"))


def _receipt_snapshot(row: dict[str, Any], *, keep_previous: bool = False) -> dict[str, Any]:
    snapshot = {
        k: v for k, v in row.items() if k not in {"file_sha256", "previous_active", "last_update_failure"}
    }
    if keep_previous and (previous := _previous_active(row)):
        snapshot["previous_active"] = _receipt_snapshot(previous)
    return snapshot


def _previous_active(row: dict[str, Any]) -> dict[str, Any] | None:
    previous = row.get("previous_active")
    if (
        isinstance(previous, dict)
        and previous.get("owner_scope") == row.get("owner_scope")
        and previous.get("mod_id") == row.get("mod_id")
        and previous.get("requires_restart") is False
        and previous.get("package_sha256") != row.get("package_sha256")
    ):
        return previous
    return None


def read_verified_active_install(mod_id: str, *, mods_root: str) -> dict[str, Any] | None:
    """Verify the live directory independently from a pending signed update."""
    root = _root(mods_root)
    state = _state_dir(root, mod_id)
    row = read_verified_install(mod_id, mods_root=mods_root)
    if not row or not row.get("requires_restart"):
        return row
    return _verified_tree(root, mod_id, state, _previous_active(row))


def _verified_archive(
    state: Path, mod_id: str, row: dict[str, Any] | None
) -> tuple[dict[str, Any], dict[str, str]] | None:
    from app.infrastructure.mods.package import ModSignatureError

    if not row or not row.get("signature_verified"):
        return None
    digest = str(row.get("package_sha256") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        return None
    package = state / (digest + ".zip")
    try:
        if hashlib.sha256(package.read_bytes()).hexdigest() != digest:
            return None
        signed = _signed_files(package)
        if signed is None:
            return None
        manifest, files = signed
        if manifest.get("id") != mod_id or str(manifest.get("version") or "") != row.get(
            "package_version"
        ):
            return None
        return manifest, files
    except (OSError, ValueError, zipfile.BadZipFile, ModSignatureError):
        return None


def _verified_tree(
    root: Path, mod_id: str, state: Path, row: dict[str, Any] | None
) -> dict[str, Any] | None:
    if not row or row.get("mod_id") != mod_id:
        return None
    signed = _verified_archive(state, mod_id, row)
    if not signed:
        return None
    _, files = signed
    digest = row["package_sha256"]
    try:
        expected_root = (
            state / ("pending-" + digest) if row.get("requires_restart") else root / mod_id
        )
        if str(expected_root) != row.get("installed_root") or expected_root.is_symlink():
            return None
        if not _files_match(expected_root, files):
            return None
    except (OSError, ValueError):
        return None
    result = dict(row, file_sha256=files)
    revision = (mod_id, digest, result.get("runtime_process_id"))
    if (
        result.get("runtime_process_id") != PROCESS_ID
        and revision not in query_revision.get()
        and not result.get("requires_restart")
    ):
        result["runtime_status"] = "installed"
    return result


def mark_runtime_loaded(mod_id: str, *, mods_root: str, api_registered: bool = False) -> None:
    if query_revision.get():
        return
    state = _state_dir(_root(mods_root), mod_id)
    with _LOCK, state_lock(state):
        recover_mod_state(state)
        row = read_verified_install(mod_id, mods_root=mods_root)
        if not row or row.get("requires_restart"):
            return
        row.pop("file_sha256", None)
        row.update(
            runtime_process_id=PROCESS_ID,
            runtime_status="running" if api_registered else "backend_loaded",
        )
        _write(_state_dir(_root(mods_root), mod_id) / "receipt.json", row)
