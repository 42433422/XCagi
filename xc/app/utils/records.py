"""Declare an ordered public view without reflecting private ORM or dataclass fields."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


def public_record(
    names: str, /, *, dates="", numbers="", objects="", arrays="", children="", **getters
) -> Callable[[Any], dict[str, Any]]:
    fields = names.split()
    formats = dict.fromkeys(getters, "computed")
    for rule, group in (
        ("date", dates),
        ("number", numbers),
        ("object", objects),
        ("array", arrays),
        ("children", children),
    ):
        for name in group.split():
            if name in formats:
                raise TypeError(f"duplicate projection rule for {name}")
            formats[name] = rule
    if not fields or len(set(fields)) != len(fields) or formats.keys() - set(fields):
        raise TypeError(f"invalid public field list: {names}")

    # Schema tools import the ORM before the native extension is loaded.
    dump = None

    def to_dict(self) -> dict[str, Any]:
        nonlocal dump
        if dump is None:
            from xcagi_core import RecordLayout

            dump = RecordLayout.public(
                [(name, formats.get(name, ""), getters.get(name)) for name in fields]
            ).dump
        return dump(self)

    return to_dict
