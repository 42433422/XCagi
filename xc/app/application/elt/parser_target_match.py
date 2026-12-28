"""Target-aware header hints and required-field coverage checks."""

from __future__ import annotations

from app.application.elt.errors import EltError
from app.application.elt.parser_structure import assign_header_pairs
from app.application.elt.parser_types import ParsedDataset


def target_header_hints(target_type: str) -> list[str]:
    try:
        from app.application.elt.targets import get_adapter

        adapter = get_adapter(target_type)
    except EltError:
        return []
    return [
        value
        for field in adapter.fields
        for value in (field.key, field.label, *field.aliases)
        if value
    ]


def covers_required_target_fields(
    dataset: ParsedDataset, target_type: str, *, minimum_score: float = 0.75
) -> bool:
    from app.application.elt.targets import get_adapter

    required_fields = [field for field in get_adapter(target_type).fields if field.required]
    if not required_fields:
        return True
    pairs = assign_header_pairs(
        dataset.headers,
        [(field.key, field.label, *field.aliases) for field in required_fields],
        minimum=minimum_score,
        reverse_ties=True,
        required_ranks=[0] * len(required_fields),
    )
    return len(pairs) == len(required_fields)


def row_target_field_coverage(dataset: ParsedDataset, target_type: str) -> tuple[int, int]:
    """Count explicit row schemas, never treat a cross-sheet header union as one schema."""
    schemas: dict[tuple[str, ...], bool] = {}
    complete = incomplete = 0
    for row in dataset.rows:
        columns = row.provenance.get("columns")
        headers = tuple(columns) if isinstance(columns, dict) else ()
        if headers not in schemas:
            if len(schemas) >= 128:
                schemas.clear()
            schemas[headers] = bool(headers) and covers_required_target_fields(
                ParsedDataset(list(headers), [], {}), target_type, minimum_score=0.9
            )
        if schemas[headers]:
            complete += 1
        else:
            incomplete += 1
    return complete, incomplete
