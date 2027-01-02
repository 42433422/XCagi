from jsonschema import Draft202012Validator

from app.application import capability_catalog
from app.application.agent_orchestrator import tool_spec
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
from app.application.capability_catalog import capability_search_score
from app.infrastructure.xiaox.binding import XiaoxBinding
from app.infrastructure.xiaox.tool_schemas import (
    mcp_tool_definitions,
    project_task_tool_definitions,
)
from app.infrastructure.xiaox.tools import XiaoxToolBridge


def test_natural_chinese_market_and_delivery_queries_rank_real_domains():
    query = "帮我查市场商品数量和客户交付中心统计"
    market = capability_search_score(query, "market.overview", "市场总览、商品总数、在架、待审核")
    delivery = capability_search_score(query, "delivery.overview", "客户交付中心、企业客户数量、交付统计")
    unrelated = capability_search_score(query, "inventory.query", "仓库物料库存查询")
    assert market > unrelated
    assert delivery > unrelated
    assert capability_search_score("market.overview", "market.overview", "市场总览") == 1000


def test_platform_overviews_use_dynamic_read_without_fixed_shortcuts():
    specs = [get_tool_action_spec("market", "overview"), get_tool_action_spec("delivery", "overview")]
    tools = {tool.name: tool for tool in project_task_tool_definitions(mcp_tool_definitions(), specs)}
    assert not {"execute_market_overview", "execute_delivery_overview"} & tools.keys()
    schema = tools["execute_read"].input_schema
    validator = Draft202012Validator(schema)
    for spec in specs:
        assert validator.is_valid({"tool_id": spec.tool_id, "action": spec.action, "params": {}})
    assert "call_id" not in schema["required"] and "schema_digest" not in schema["required"]


def test_task_projection_exposes_only_exact_authorized_pairs_and_keeps_search_fallback():
    spec = get_tool_action_spec("market", "overview")
    definitions = mcp_tool_definitions()
    projected = {tool.name: tool for tool in project_task_tool_definitions(definitions, [spec])}
    read = projected["execute_read"].input_schema
    Draft202012Validator.check_schema(read)
    validator = Draft202012Validator(read)
    valid = {"tool_id": "market", "action": "overview", "params": {}}
    assert validator.is_valid(valid)
    assert not validator.is_valid({**valid, "action": "catalog_query"})
    assert not validator.is_valid({**valid, "params": {"tenant_id": "other"}})
    assert "call_id" not in read["required"] and "schema_digest" not in read["required"]
    assert "enum" not in projected["execute_action"].input_schema["properties"]["tool_id"]
    assert "schema_digest" not in projected["execute_action"].input_schema["required"]
    assert "execute_read" not in {
        tool.name for tool in project_task_tool_definitions(definitions, [])
    }
    assert not next(tool for tool in definitions if tool.name == "execute_read").input_schema.get("oneOf")


def test_projected_actions_and_publication_share_one_bounded_snapshot():
    from dataclasses import replace

    spec = get_tool_action_spec("market", "overview")
    huge = {"properties": {"id": {"const": 10**90}}}
    visible = [replace(spec, tool_id=f"tool_{i}", input_schema=huge) for i in range(9)]
    deferred = [replace(spec, input_schema=s) for s in ({"$ref": "#"}, {"title": "界" * 3000})]
    published = []
    templates = mcp_tool_definitions()
    tools = project_task_tool_definitions(templates, deferred + visible, publish=published.extend)
    assert published == [(row, row.schema_digest) for row in visible[:8]]
    assert tools[0].name == "execute_read"
    reads = tools[0].input_schema["oneOf"]
    actions = next(t.input_schema["allOf"] for t in tools if t.name == "execute_action")
    for read, action, (row, digest) in zip(reads, actions, published, strict=True):
        assert read["properties"]["tool_id"] == {"const": row.tool_id}
        assert action["if"]["properties"]["tool_id"] == {"const": row.tool_id}
        assert action["then"]["properties"]["schema_digest"]["description"].endswith(digest)
        read["properties"]["params"].clear()
        assert action["then"]["properties"]["params"] == huge
    assert huge["properties"]["id"]["const"] == 10**90
    assert templates == mcp_tool_definitions()


def test_natural_market_question_ignores_conversational_wrappers():
    for question in ("请问市场有多少商品", "麻烦帮我查一下市场有几个商品"):
        market = capability_search_score(question, "market.overview", "市场总览、商品总数、在架")
        unrelated = capability_search_score(question, "customers.query", "查询客户档案")
        assert market > unrelated


def test_exact_identity_retains_priority():
    assert capability_search_score("MARKET.OVERVIEW", "market.overview", "市场总览") == 1000


def test_registered_domain_and_business_synonyms_are_searchable():
    def monthly_report(tool, domain):
        return capability_search_score("查询存货", tool, "月度明细", domain=domain)

    assert monthly_report("industry_warehouse.report", "库存") > monthly_report("customer.report", "客户")
    assert capability_search_score("采购单", "purchase.query", "采购订单")


def test_plural_entity_ids_expose_write_actions_for_chinese_domain_queries():
    assert capability_search_score("客户", "customers.create", "购买单位管理") > 0
    assert capability_search_score("新增客户", "customers.create", "购买单位管理") > 0
    assert capability_search_score("创建产品", "products.create", "商品管理") > 0
    assert capability_search_score(
        "写入物料", "business_db.write", "受控业务数据库读写工具。允许访问 customers、products、materials"
    ) > 0


def test_business_write_and_finance_queries_rank_entity_action_first():
    score = capability_search_score
    market = ("market.overview", "市场总览")
    assert score("记录一笔收入", "finance.create_transaction", "登记收入、支出等财务交易") > score("记录一笔收入", *market)
    assert score("入库", "inventory.stock_in", "库存仓库、库位、入库、出库与调拨管理") > score("入库", *market)
    order = "给晨光电子下订单，产品C300，数量5"
    assert score(order, "sales.create_order", "销售订单与销售到收款闭环管理") > score(order, "mrp.create_order", "物料订单")


def _binding(message="", **metadata):
    return XiaoxBinding(AgentRun("fixture", message, metadata={"xiaox_runtime": {}, **metadata}))


def _catalog(monkeypatch, rows, allowed=None):
    specs = {
        (tool, action): tool_spec.ToolActionSpecV2(
            tool_id=tool, action=action, description=description, input_schema={"type": "object", "properties": {}},
        )
        for tool, action, description in rows
    }

    def authorized(context, *, specs, **kwargs):
        return {k: v for k, v in specs.items() if allowed is None or k in allowed}

    monkeypatch.setattr(tool_spec, "build_tool_specs_v2", lambda **kwargs: specs)
    monkeypatch.setattr(capability_catalog, "authorized_tool_specs", authorized)
    monkeypatch.setattr(XiaoxToolBridge, "_allowed", classmethod(lambda cls, *a, **kw: True))


def _pairs(binding, query, **kwargs):
    return [(s.tool_id, s.action) for s in XiaoxToolBridge.visible_actions(binding, [query], **kwargs)]


def test_denied_candidates_do_not_consume_projection_budget(monkeypatch):
    permitted = ("fixture_29", "query")
    _catalog(monkeypatch, ((f"fixture_{i:02d}", "query", "库存查询") for i in range(30)), {permitted})
    assert _pairs(_binding(), "库存查询", candidate_limit=8, inline_only=True) == [permitted]


def test_projection_rechecks_each_page_and_keeps_only_ranked_grants(monkeypatch):
    _catalog(monkeypatch, ((f"tool{i}", "query", "库存查询") for i in range(6)))
    checked, revoked = [], set()

    def authorize(context, *, specs, **kwargs):
        checked.append(list(specs))
        # An unrelated grant must never replace a denied ranked entry.
        extra = {("other", "query"): object()}
        return extra | {k: v for k, v in reversed(specs.items()) if k not in revoked}

    monkeypatch.setattr(capability_catalog, "authorized_tool_specs", authorize)
    revoked.add(("tool0", "query"))
    stream = XiaoxToolBridge.visible_actions(_binding(), ["库存查询"], candidate_limit=2)
    assert next(stream).tool_id == "tool1"
    assert len(checked) == 1
    revoked.update({("tool2", "query"), ("tool3", "query")})
    assert [spec.tool_id for spec in stream] == ["tool4"]
    assert checked == [[(f"tool{i}", "query"), (f"tool{i+1}", "query")] for i in (0, 2, 4)]
    assert not _pairs(_binding(), "库存查询", candidate_limit=0)
    assert len(checked) == 3


def test_employee_history_breaks_only_relevance_ties():
    from app.application.capability_catalog import rank_available_employees

    def employee(identity, label, completed, failed, status="observed"):
        return {
            "employee_id": identity,
            "label": label,
            "execution_facts": {"history": {
                "status": status, "verified_completed": completed, "failed": failed,
            }},
        }

    rows = [
        employee("a", "库存", 1, 4),
        employee("b", "库存", 8, 1),
        employee("c", "库存", 1000, 0, status="unknown"),
        employee("unrelated", "客服", 100, 0),
    ]
    assert [row["employee_id"] for row in rank_available_employees("库存", rows)] == [
        "b", "c", "a",
    ]


def test_semantic_domain_matches_bilingual_paraphrases():
    query = "仓里还有多少货"
    inventory = capability_search_score(query, "inventory.balance", "stock on hand")
    assert inventory > capability_search_score(query, "payroll.count", "salary total")
    assert capability_search_score("迟到记录", "attendance.list", "timekeeping entries") > 0
    assert capability_search_score("看看", "inventory.read", "stock on hand") == 0


def test_hybrid_search_recovers_semantic_only_paraphrase(monkeypatch):
    rows = [
        ("fixture.alpha", "处理周转异常", ""),
        ("fixture.beta", "登记新员工", ""),
    ]
    monkeypatch.setattr(capability_catalog, "_semantic_scores", lambda query, rows: {"fixture.alpha": 0.92})
    assert capability_catalog.capability_search_score("解决积压", "fixture.alpha", "处理周转异常") == 0
    scores = capability_catalog.capability_search_scores("解决积压", rows)
    assert scores["fixture.alpha"] > 0
    assert scores["fixture.beta"] == 0
    assert capability_catalog.capability_search_scores("fixture.beta", rows)["fixture.beta"] == 1000


def test_hybrid_search_unavailable_preserves_lexical_results(monkeypatch):
    monkeypatch.setattr(capability_catalog, "_semantic_scores", lambda query, rows: {})
    rows = [("inventory.balance", "库存明细", ""), ("payroll.list", "薪资明细", "")]
    assert capability_catalog.capability_search_scores("存货", rows) == {
        identity: capability_catalog.capability_search_score("存货", identity, description, domain=domain)
        for identity, description, domain in rows
    }


def test_cached_local_embedding_never_uses_remote_or_unloaded_models(monkeypatch):
    from app.infrastructure.llm.embedding_service import EmbeddingService

    def forbidden(*args):
        raise AssertionError("must not load weights or invoke unrestricted embedding")

    for mode in ("remote", "hash", "disabled", "fastembed", "local"):
        service = EmbeddingService(mode=mode)
        monkeypatch.setattr(service, "embed", forbidden)
        monkeypatch.setattr(service, "_get_local_model", forbidden)
        monkeypatch.setattr(service, "_get_fastembed_model", forbidden)
        assert service.embed_cached_local(["内部任务"]) == []


def test_dense_recall_does_not_bypass_live_scope(monkeypatch):
    _catalog(monkeypatch, [("fixture_alpha", "query", "处理周转异常")], set())
    monkeypatch.setattr(capability_catalog, "_semantic_scores", lambda *_: {"fixture_alpha.query": 0.95})
    assert _pairs(_binding(), "解决积压") == []


def test_business_history_breaks_only_relevance_ties(monkeypatch):
    _catalog(monkeypatch, ((name, "query", "库存查询") for name in ("fixture_a", "fixture_b", "fixture_c")))
    monkeypatch.setattr(capability_catalog, "_semantic_scores", lambda *_: {})
    rates = {"fixture_a.query": 0.2, "fixture_b.query": 0.9}
    monkeypatch.setattr(capability_catalog, "capability_history_rates", lambda context, identities: rates)
    assert [tool for tool, _ in _pairs(_binding(), "库存")] == ["fixture_b", "fixture_c", "fixture_a"]


def test_ready_hierarchy_projection_prioritizes_authorized_contracts(monkeypatch):
    from app.domain.task_lifecycle import hierarchy

    _catalog(monkeypatch, [
        ("fixture_inventory", "query", "库存查询"),
        ("fixture_delivery", "query", "客户交付记录"),
        ("fixture_denied", "query", "无关能力"),
    ], {("fixture_inventory", "query"), ("fixture_delivery", "query")})
    monkeypatch.setattr(capability_catalog, "_semantic_scores", lambda *_: {})
    monkeypatch.setattr(hierarchy, "hierarchy_snapshot", lambda *_: {
        "ready_node_ids": ["next", "denied"],
        "nodes": {
            "next": {"capability": {"tool_id": "fixture_delivery", "action": "query"}},
            "denied": {"capability": {"tool_id": "fixture_denied", "action": "query"}},
        },
    })
    binding = _binding("库存", runtime_hierarchy={"version": 1})
    assert [spec.tool_id for spec in XiaoxToolBridge._task_specs(binding)] == [
        "fixture_delivery", "fixture_inventory",
    ]


def test_public_exact_lookup_does_not_substitute_other_authorized_actions(monkeypatch):
    target = ("super_employee", "develop")
    other = ("employee", "context")
    permitted = {other}
    _catalog(monkeypatch, [(*key, "研发任务") for key in (target, other)], permitted)
    monkeypatch.setattr(capability_catalog, "capability_history_rates", lambda *args: {})
    monkeypatch.setattr(capability_catalog, "_semantic_scores", lambda *args: {})
    binding = _binding()
    assert _pairs(binding, "super_employee.develop", exact_lookup=True) == []
    assert _pairs(binding, "研发任务", exact_lookup=True) == [other]
    permitted.add(target)
    assert _pairs(binding, "super_employee.develop", exact_lookup=True) == [target]
    binding.run.metadata["xiaox_runtime"]["allowed_actions"] = ["employee.context"]
    # visible_actions no longer pre-filters candidates by allowed_actions;
    # _allowed (mocked open here) owns tool-level allowlist decisions.
    assert _pairs(binding, "super_employee.develop", exact_lookup=True) == [target]


def test_visible_actions_allowlist_exempts_mod_and_data_tools(monkeypatch):
    def mk(tool, action):
        return tool_spec.ToolActionSpecV2(
            tool_id=tool, action=action,
            input_schema={"type": "object", "properties": {}, "required": []},
        )

    specs = {
        ("mod__demo", "submit_order"): mk("mod__demo", "submit_order"),
        ("data_sql", "query"): mk("data_sql", "query"),
        ("data_query", "query"): mk("data_query", "query"),
        ("customers", "query"): mk("customers", "query"),
    }
    monkeypatch.setattr(tool_spec, "build_tool_specs_v2", lambda **kw: specs)
    binding = _binding()
    binding.run.metadata["xiaox_runtime"]["allowed_actions"] = []
    assert {
        (s.tool_id, s.action) for s in XiaoxToolBridge.visible_actions(binding, [], exact_lookup=True)
    } == {("mod__demo", "submit_order"), ("data_sql", "query"), ("data_query", "query")}
    assert all(
        XiaoxToolBridge._allowed(specs[key], binding)
        for key in (("mod__demo", "submit_order"), ("data_sql", "query"), ("data_query", "query"))
    )
    assert not XiaoxToolBridge._allowed(specs[("customers", "query")], binding)

    binding.run.metadata["xiaox_runtime"]["allowed_actions"] = ["customers.query"]
    assert {
        (s.tool_id, s.action) for s in XiaoxToolBridge.visible_actions(binding, [], exact_lookup=True)
    } == {
        ("customers", "query"), ("mod__demo", "submit_order"),
        ("data_sql", "query"), ("data_query", "query"),
    }


def test_dense_index_reuses_only_compatible_descriptors_and_requeries_each_turn(monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4

    batches = []

    def embed(texts):
        batches.append(texts)
        return [[1.0, 0.0] for _ in texts]

    service = SimpleNamespace(mode="local", embedding_fingerprint=uuid4().hex, embed_cached_local=embed)
    monkeypatch.setattr("app.infrastructure.llm.embedding_service.get_default_embedding_service", lambda: service)
    entries = {f"id-{n}": str(n) for n in range(65)}
    for term in ("first", "second"):
        assert capability_catalog._semantic_scores(term, entries) == dict.fromkeys(entries, 1.0)
    assert batches == [["first"], list(entries.values())[:64], ["64"], ["second"]]
    service.embedding_fingerprint = uuid4().hex
    assert capability_catalog._semantic_scores("third", {"only": "64"}) == {"only": 1.0}
    assert batches[-2:] == [["third"], ["64"]]
