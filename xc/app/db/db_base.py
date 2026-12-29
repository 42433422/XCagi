"""SQLAlchemy declarative base."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sqlalchemy import String, func, literal_column
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.sql.functions import FunctionElement


class Base(DeclarativeBase):
    pass


class TrimIndexValue(FunctionElement[str]):
    """Render space trimming in the form reflected by each database."""

    type = String()
    inherit_cache = True


@compiles(TrimIndexValue)
def _trim_index_value(element, compiler, **kwargs):
    return compiler.process(func.trim(*element.clauses), **kwargs)


@compiles(TrimIndexValue, "postgresql")
def _pg_trim_index_value(element, compiler, **kwargs):
    (value,) = element.clauses
    return compiler.process(func.trim(literal_column("BOTH").op("FROM")(value)), **kwargs)


def public_record(
    names: str, /, *, dates="", numbers="", objects="", arrays="", children="", **getters
) -> Callable[[Any], dict[str, Any]]:
    """Expose the declared public fields without reflecting private ORM attributes."""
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
        record: dict[str, Any] = dump(self)
        return record

    return to_dict
