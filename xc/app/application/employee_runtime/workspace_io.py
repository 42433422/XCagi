"""No-follow, descriptor-relative access below an explicitly selected workspace."""

from __future__ import annotations

import errno
import os
import stat
from contextlib import contextmanager, suppress
from pathlib import Path

from xcagi_core import workspace_name_valid

_WINDOWS = os.name == "nt"


def _require_secure_handles():
    if (
        not all(getattr(os, flag, 0) for flag in ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC"))
        or not {os.open, os.mkdir}.issubset(getattr(os, "supports_dir_fd", set()))
        or os.listdir not in getattr(os, "supports_fd", set())
    ):
        raise OSError(errno.ENOTSUP, "secure workspace handles are unavailable")


def component(value: str) -> str:
    if not workspace_name_valid(str.encode(value, errors="surrogatepass"), False):
        raise ValueError("workspace filename must be one component")
    return value


@contextmanager
def workspace_directory(workspace: str | Path, directory: str | Path, *, create=False):
    # Do not resolve links: opening every component with NOFOLLOW rejects them.
    root, target = Path(os.path.abspath(workspace)), Path(os.path.abspath(directory))
    relative = target.relative_to(root)
    if _WINDOWS:
        from app.application import shipment_excel_elt_security as security

        fd = security._windows_open_anchor(root.anchor, list_directory=True)
    else:
        _require_secure_handles()
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(root.anchor, flags)
    try:
        # As in Codex exec-server/no_follow, walk only from pinned parents.
        for index, part in enumerate((*root.parts[1:], *relative.parts), 1):
            name = component(part)
            if _WINDOWS:
                next_fd = security._windows_open_relative(
                    fd, name, directory=True, create=False, list_directory=True
                )
            else:
                if create and index >= len(root.parts):
                    with suppress(FileExistsError):
                        os.mkdir(name, 0o700, dir_fd=fd)
                next_fd = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        if _WINDOWS and create:
            raise OSError(errno.ENOTSUP, "Windows workspace ledger writes are unavailable")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def workspace_file(parent_fd: int, name: str, flags: int, mode: str):
    name = component(name)
    if _WINDOWS:
        if flags != os.O_RDONLY or mode != "r":
            raise OSError(errno.ENOTSUP, "Windows workspace ledger writes are unavailable")
        from app.application.shipment_excel_elt_security import _windows_open_relative

        fd = _windows_open_relative(parent_fd, name, directory=False, create=False, for_input=True)
    else:
        _require_secure_handles()
        flags |= os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        fd = os.open(name, flags, 0o600, dir_fd=parent_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("workspace file must be a single-link regular file")
        with os.fdopen(fd, mode, encoding="utf-8", closefd=False) as stream:
            yield stream
    finally:
        os.close(fd)


def workspace_names(parent_fd: int) -> list[str]:
    if _WINDOWS:
        from app.application.shipment_elt.directory_listing import list_directory_names

        return list_directory_names(parent_fd)
    return os.listdir(parent_fd)
