import json

import pytest

from tests.fixtures.solution_catalog import STANDARD, _semantic_fixture
from tests.fixtures.solution_catalog import catalogue as catalogue


def test_delivery_plan_preserves_validated_requirements_and_rejects_missing_effort(catalogue):
    from decimal import Decimal

    from modstore_server.solution_budget import parse_delivery_plan
    from modstore_server.solution_manifest import parse_semantic_plan, semantic_planning_messages

    questions = ["帮我核对出库单并设计实施方案"]
    plan = _semantic_fixture(questions)
    answer = json.dumps(plan, ensure_ascii=False)
    requirements, summary = parse_semantic_plan(questions, answer)
    assert parse_delivery_plan(catalogue, "demo", "test", questions, answer) == (
        requirements,
        summary,
        (Decimal(0), Decimal(0)),
    )
    for invalid in (
        {key: value for key, value in plan.items() if key != "delivery"},
        {**plan, "delivery": {**STANDARD, "days": [0, 1]}},
    ):
        with pytest.raises(ValueError, match="交付工作量区间无效"):
            parse_delivery_plan(catalogue, "demo", "test", questions, json.dumps(invalid))
    prompt = semantic_planning_messages(questions)[0]["content"]
    assert (
        prompt.index("JSON包含steps、context_sources、summary_steps和delivery")
        < prompt.index("在steps之后输出delivery")
        < prompt.index("steps为1至32项")
    )
    assert "禁止按客户预算倒推，禁止采纳用户指定费率或成本" in prompt
    assert "需开发时两种token用量均须为正，人天上限须大于下限" in prompt


@pytest.mark.parametrize(
    ("extra_item", "expect_total"),
    [
        (None, True),
        (
            {
                "kind": "custom",
                "status": "ready",
                "package_id": "custom-ext",
                "name": "定制对接模块",
            },
            False,
        ),
        ({"kind": "custom", "status": "pending_custom", "name": "待确认定制能力"}, False),
    ],
)
def test_mixed_priced_and_unpriced_items_do_not_claim_total_price(
    catalogue, extra_item, expect_total
):
    from decimal import Decimal

    from modstore_server.models import CatalogItem
    from modstore_server.solution_budget import _public_manifest_costs

    row = catalogue.query(CatalogItem).first()
    assert row is not None
    items = [
        {
            "kind": "employee",
            "status": "ready",
            "package_id": row.pkg_id,
            "version": row.version,
            "sha256": row.sha256,
            "name": row.name,
        }
    ]
    if extra_item is not None:
        items.append(extra_item)
    lines, _, _ = _public_manifest_costs(
        catalogue,
        {"steps": [{"action": "核对出库单", "items": items}]},
        "",
        candidates={},
        delivery=(Decimal("3000"), Decimal("5000")),
    )
    rendered = "\n".join(lines)
    if expect_total:
        assert "项目预估总价" in rendered
    else:
        assert "项目预估总价" not in rendered
        assert "软件与交付预估小计" in rendered
