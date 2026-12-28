"""Workbook comparison shared by the authorized workbook read adapter."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from app.application.tools.workflow_tools.contracts import ExcelIO, Payload


def _native_key_index(index: pd.Index) -> bool:
    """The unique non-null scalar-key domain has exact positional indexers."""
    if isinstance(index, pd.MultiIndex) or not index.is_unique or index.hasnans:
        return False
    dtype = index.dtype
    return (
        isinstance(dtype, pd.StringDtype)
        or (isinstance(dtype, np.dtype) and dtype.kind in "biuf")
        or (dtype == np.dtype(object) and all(type(value) is str for value in index))
    )


def _primitive_column(values: np.ndarray) -> bool:
    return values.dtype.kind in "biuf" or (
        values.dtype == np.dtype(object)
        and all(
            value is None or type(value) in (str, int, float, bool)
            or isinstance(value, (np.integer, np.floating, np.bool_))
            for value in values
        )
    )


def _native_row_dtype(dtype) -> np.dtype | None:
    if isinstance(dtype, np.dtype) and dtype.kind in "biufO":
        return dtype
    if isinstance(dtype, pd.StringDtype):
        return np.dtype(object)
    return None


def _i64_bytes(values: np.ndarray) -> bytes:
    return np.asarray(values, dtype="<i8").tobytes(order="C")


def _native_compare(a: pd.DataFrame, b: pd.DataFrame) -> tuple[int, int, int] | None:
    """Normalize exact scalar equality with Pandas, then compare whole rows natively.

    Duplicate/null keys, multi-index and non-primitive row values retain their
    distinct Pandas group/extension semantics. Never coerce these to unique keys.
    """
    if (
        not _native_key_index(a.index)
        or not _native_key_index(b.index)
        or a.index.dtype != b.index.dtype
    ):
        return None

    from xcagi_core import ExcelExactDiff

    # Indexers point into their own index; one entry per opposing source row.
    left_mapping = b.index.get_indexer(a.index)
    comparable = bool(
        len(a) and len(b) and a.columns.equals(b.columns)
        and a.iloc[0].dtype == b.iloc[0].dtype
    )
    if not comparable:
        return ExcelExactDiff(
            _i64_bytes(left_mapping), len(b), 0, False
        ).finish()

    # Each original row Series has the same homogeneous dtype. Convert each
    # column to that dtype so mixed numeric rows retain Pandas' same coercion.
    dtype = _native_row_dtype(a.iloc[0].dtype)
    if dtype is None:
        return None
    comparison = ExcelExactDiff(
        _i64_bytes(left_mapping), len(b), len(a.columns), True
    )
    # Factorize only bounded aligned chunks. Codes are compared within the
    # same chunk, so there is no need to retain a workbook-wide vocabulary.
    batch_size = 1024
    for position in range(len(a.columns)):
        left_column, right_column = a.iloc[:, position], b.iloc[:, position]
        for start in range(0, len(a), batch_size):
            end = min(start + batch_size, len(a))
            left = left_column.iloc[start:end].to_numpy(dtype=dtype, copy=False)
            # Missing right rows use -1 only as a placeholder. Native matching
            # already records them as unmatched; their values are never compared.
            right = right_column.take(left_mapping[start:end]).to_numpy(dtype=dtype, copy=False)
            if not _primitive_column(left) or not _primitive_column(right):
                return None
            codes, _ = pd.factorize(np.concatenate((left, right)), sort=False)
            comparison.feed(_i64_bytes(codes[:len(left)]), _i64_bytes(codes[len(left):]))
    return comparison.finish()


def compare_frames(left: pd.DataFrame, right: pd.DataFrame, keys: list[str]) -> Payload:
    if not keys:
        return {"action": "diff", "row_count": len(left)}
    a, b = left.set_index(keys), right.set_index(keys)
    counts = _native_compare(a, b) if len(keys) == 1 else None
    if counts is None:
        # Preserve the original DataFrame/Series equality for grouped rows,
        # missing or composite keys, and non-primitive extension values.
        only_left = [index for index in a.index if index not in b.index]
        only_right = [index for index in b.index if index not in a.index]
        common = [index for index in a.index if index in b.index]
        changed = sum(not a.loc[index].equals(b.loc[index]) for index in common)
        counts = (len(only_left), len(only_right), changed)
    only_left_count, only_right_count, changed = counts
    return {
        "action": "diff",
        "only_in_left": {"count": only_left_count},
        "only_in_right": {"count": only_right_count},
        "rows_with_value_changes": {"count": changed},
    }


@dataclass(frozen=True)
class WorkbookOperations:
    io: ExcelIO
    read_plain: Callable[[Path], pd.DataFrame]

    def join_compare(self, args: Payload, workspace_root: str | None) -> Payload:
        action = str(args.get("action") or "join")
        if action == "join":
            left, right = (args.get("file_paths") or [None, None])[:2]
            path_args = (str(left), str(right))
        elif action == "diff":
            left, right = args.get("file_path_a"), args.get("file_path_b")
            path_args = (str(left or ""), str(right or ""))
        else:
            return {"success": False, "error": f"unknown action: {action}"}
        root = workspace_root or str(Path.cwd())
        first, second = (self.io.resolve(root, value) for value in path_args)
        if not first.exists():
            return {"success": False, "error": f"file not found: {left}"}
        if not second.exists():
            return {"success": False, "error": f"file not found: {right}"}
        a, b = self.read_plain(first), self.read_plain(second)
        key_arg = "join_keys" if action == "join" else "key_columns"
        keys = [str(value) for value in args.get(key_arg) or [] if str(value)]
        if action == "diff":
            return compare_frames(a, b, keys)
        result = a.merge(b, on=keys, how=str(args.get("how") or "inner")) if keys else a
        return {
            "action": "join",
            "row_count": len(result),
            "columns": list(result.columns.astype(str)),
        }
