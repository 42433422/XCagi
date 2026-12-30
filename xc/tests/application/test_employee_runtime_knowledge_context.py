from __future__ import annotations

from app.application.employee_runtime import knowledge_context as kc
from app.application.employee_runtime import loader


def test_knowledge_settings_parse_manifest():
    manifest = {
        "employee_config_v2": {
            "memory": {
                "knowledge_datasets": ["c", "a", "c", ""],
                "knowledge_pack_dir": "knowledge",
                "knowledge_top_k": 99,
            }
        }
    }
    assert kc.knowledge_settings(manifest) == {
        "datasets": ["c", "a"],
        "pack_dir": "knowledge",
        "top_k": 10,
    }


def test_pack_fallback_injects_matching_section(monkeypatch, tmp_path):
    pack = tmp_path / "emp"
    (pack / "knowledge").mkdir(parents=True)
    (pack / "knowledge" / "rule.md").write_text(
        "# 准则\n\n## 存货\n\n存货期末按成本与可变现净值孰低计量。\n\n"
        "## 借款费用\n\n非正常中断且连续超过 3 个月的，暂停资本化。\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(loader, "resolve_pack_dir", lambda employee_id: pack)
    manifest = {"employee_config_v2": {"memory": {"knowledge_pack_dir": "knowledge"}}}
    context = kc.employee_knowledge_context("e", manifest, "借款费用暂停资本化的条件", {})
    assert "【知识库参考】" in context
    assert "非正常中断" in context
    assert "存货期末按成本" not in context


def test_pack_dir_traversal_is_ignored(monkeypatch, tmp_path):
    pack = tmp_path / "emp"
    pack.mkdir()
    monkeypatch.setattr(loader, "resolve_pack_dir", lambda employee_id: pack)
    manifest = {"employee_config_v2": {"memory": {"knowledge_pack_dir": "../emp"}}}
    assert kc._pack_sections("e", manifest["employee_config_v2"]["memory"]["knowledge_pack_dir"]) == []


def test_bound_dataset_keeps_actor_and_stops_after_six_sources(monkeypatch):
    from app.application.agent_runtime import pipeline

    scope = {"user_id": "owner", "tenant_id": "t", "mod_id": "sales"}
    calls = []

    def fetch(*, dataset_id, runtime_context, **options):
        assert runtime_context is scope
        calls.append(dataset_id)
        chunks = [{"metadata": {"source": f"source{i}"}, "text": f"text{i}"} for i in range(7)]
        return {"status": "completed", "chunks": chunks}

    monkeypatch.setattr(pipeline, "recall_knowledge_context", fetch)
    manifest = {"employee_config_v2": {"memory": {"knowledge_datasets": ["first", "next"]}}}
    context = kc.employee_knowledge_context("e", manifest, "存货", scope)
    assert calls == ["first"]
    assert "source5" in context and "text5" in context and "text6" not in context
