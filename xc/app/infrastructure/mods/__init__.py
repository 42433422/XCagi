"""Infrastructure for Mod (extension) management and isolation."""


def installed_inventory(mods):
    from .install_receipts import visible_install_version

    return list(
        dict.fromkeys(
            m.id.strip()
            for m in mods
            if getattr(m, "id", None)
            and m.id.strip()
            and (not getattr(m, "signed_install_required", False) or visible_install_version(m.id))
        )
    )


def installed_mod_ids() -> list[str]:
    """Read local inventory, preserving disk order followed by loaded-only IDs."""
    from app.utils.operational_errors import RECOVERABLE_ERRORS

    try:
        from .mod_manager import get_mod_manager

        manager = get_mod_manager()
        return installed_inventory([*manager.scan_mods(), *(manager.list_loaded_mods() or [])])
    except RECOVERABLE_ERRORS:
        return []
