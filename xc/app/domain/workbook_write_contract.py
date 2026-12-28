"""Typed input for the existing deterministic template-writing employee.

The plan describes cells and formulas chosen by the caller; it infers no business
rules. Formula text is preserved, never reported as a recalculated value.
"""

from __future__ import annotations

import json

from xcagi_core import WORKBOOK_EMPLOYEE_JSON, WORKBOOK_WRITE_JSON
from xcagi_core import WORKBOOK_READER as WORKBOOK_READER
from xcagi_core import WORKBOOK_WRITER as WORKBOOK_WRITER

WORKBOOK_QC = "excel-qc-employee"
WORKBOOK_WRITE_REVIEW = "_workbook_write_review"
WORKBOOK_BANDED_TABLE_STYLE = "TableStyleMedium2"
WORKBOOK_CONTROL_PHASES = frozenset({"conditional_format", "data_validation", "print_layout"})
WORKBOOK_NATIVE_PHASES = WORKBOOK_CONTROL_PHASES | {"create_table", "create_combo_chart"}
WORKBOOK_STRUCTURAL_PHASES = frozenset(
    {
        "create_sheet",
        "insert_rows",
        "merge_cells",
        "set_row_height",
        "set_column_width",
        "freeze_panes",
    }
)


WORKBOOK_WRITE_INPUT = json.loads(WORKBOOK_WRITE_JSON)


def workbook_employee_conditions():
    """Fresh conditions share the same write schema as the authorized worker."""
    conditions = json.loads(WORKBOOK_EMPLOYEE_JSON)
    conditions[0]["then"]["properties"]["input"] = WORKBOOK_WRITE_INPUT
    return conditions
