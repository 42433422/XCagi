"""Standard installers may contain only explicitly staged, non-private Mods."""

import json
from pathlib import Path


def validated_staged_mods(raw_path: str) -> Path:
    if not raw_path or not Path(raw_path).is_dir():
        raise ValueError("XCAGI_STAGED_MODS_DIR is required; do not bundle the marketplace tree")
    root = Path(raw_path).resolve()
    for manifest_path in root.rglob("manifest.json"):
        if manifest_path.is_symlink():
            raise ValueError("bundled manifest must not be a symlink")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError(f"invalid bundled manifest: {manifest_path}")
        if manifest.get("scope") in {"account", "private", "customer"}:
            raise ValueError(
                f"private Mod cannot be bundled in the standard host: {manifest.get('id')}"
            )
    return root


def native_service_modules() -> list[str]:
    """Collect the services reached through package __getattr__ in frozen workers."""
    from xcagi_core import package_exports

    catalog = Path(__file__).resolve().parents[2] / "packages/xcagi_core/src/package_exports.json"
    modules = set()
    for package, groups in json.loads(catalog.read_text(encoding="utf-8")).items():
        expected = {name: module for module, names in groups for name in names}
        if list(package_exports(package).items()) != list(expected.items()):
            raise ValueError(f"stale native service catalog for {package}")
        modules.update(f"{package}.{module}" for module in expected.values())
    return sorted(modules)
