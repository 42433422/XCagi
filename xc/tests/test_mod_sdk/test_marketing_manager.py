"""Actual worker entry with reviewed public-source and draft-only contracts."""
import importlib.util
import json
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[2] / "mods_admin/_employees/site-content-editor"
MODULE = PACK / "backend/employees/site_content_editor.py"
spec = importlib.util.spec_from_file_location("marketing_manager", MODULE)
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


def payload(**kwargs):
    return {"action": "prepare_daily_marketing", "content_change": {"date": "2020-01-02", **kwargs}}


@pytest.fixture(autouse=True)
def synthetic_public_source(tmp_path, monkeypatch):
    root = tmp_path / "xc"
    (root / "config").mkdir(parents=True)
    (root / "docs/changelog").mkdir(parents=True)
    (root / "config/download_release.json").write_text(json.dumps({"release_history": [
        {"version": "1.0.0.1", "date": "2020-01-02", "publication_state": "candidate"}
    ]}))
    (root / "docs/changelog/2020-01-01.md").write_text(
        "# XCAGI 每日更新日志 · 2020-01-01\n## 对外候选说明\n- 优化：合成流程展示。\n"
    )
    monkeypatch.setattr(worker, "_public_project_root", lambda: root)


def test_reviewed_release_and_channel_drafts():
    result = worker.run(payload(), {})
    assert result["ok"] is True and result["status"] == "draft_needs_review"
    assert result["release_notes"]["notes"]
    rows = result["release_notes"]["catalog_rows"]
    assert {"version": "1.0.0.1", "publication_state": "candidate"} in rows
    assert result["release_notes"]["availability"] == "unverified"
    assert all("候选" in draft for draft in result["drafts"].values())
    assert result["metrics"]["counts"] == dict.fromkeys(("impressions", "inquiries", "qualified_leads", "conversions"))
    assert result["asset_tasks"] == []
    assert result["requested_extras"] == {"video": False, "poster": False}
    assert set(result["drafts"]) == {"website"}
    assert len(result["wechat_moments"]["images"]) == 2
    assert "douyin" not in result["creative_task"]["deliverable_schema"]
    assert result["handoff"]["status"] == "not_dispatched"
    assert result["side_effects"] == [] and result["read_only"] is True


def test_supplied_funnel_exact_and_unknown():
    result = worker.run(payload(metrics={"source": "website", "same_cohort": True,
                     "impressions": 300, "inquiries": 10, "qualified_leads": 3, "conversions": 0}), {})
    metrics = result["metrics"]
    assert metrics["status"] == "supplied_unverified"
    assert metrics["ratios"] == {"inquiries_per_impressions_pct": "3.33",
                                 "qualified_leads_per_inquiries_pct": "30.00",
                                 "conversions_per_qualified_leads_pct": "0.00"}
    missing = worker.run(payload(metrics={"source": "crm", "same_cohort": True,
                           "impressions": 0, "inquiries": 0}), {})["metrics"]
    assert missing["ratios"]["inquiries_per_impressions_pct"] is None
    assert missing["counts"]["qualified_leads"] is None
    assert missing["counts"]["impressions"] == 0


@pytest.mark.parametrize("metrics", [
    {"source": "website", "inquiries": -1},
    {"source": "website", "impressions": True},
    {"source": "website", "impressions": 1.5},
    {"source": "website", "same_cohort": True, "impressions": 10, "inquiries": 11},
    {"source": "website", "customer_name": "Synthetic"},
    {"source": "https://example.invalid"},
])
def test_invalid_or_identifying_metrics_refused(metrics):
    assert worker.run(payload(metrics=metrics), {})["error_code"] == "invalid_marketing_metrics"


def test_no_unverified_attribution():
    result = worker.run(payload(metrics={"source": "website", "impressions": 10, "inquiries": 3}), {})
    assert result["metrics"]["ratios"] == {}
    assert any(x["code"] == "attribution_unconfirmed" for x in result["issues"])


def test_public_source_missing_or_raw_pr_not_invented(tmp_path, monkeypatch):
    root = tmp_path / "missing-xc"
    (root / "config").mkdir(parents=True)
    (root / "docs/changelog").mkdir(parents=True)
    monkeypatch.setattr(worker, "_public_project_root", lambda: root)
    (root / "config/download_release.json").write_text(json.dumps({"release_history": []}))
    assert worker.run(payload(), {})["error_code"] == "public_source_unavailable"
    report = root / "docs/changelog/2020-01-01.md"
    report.write_text("# XCAGI 每日更新日志 · 2020-01-01\n## 对外候选说明\n- 修复：内部隐私 https://example.invalid\n")
    assert worker.run(payload(), {})["error_code"] == "public_notes_unavailable"
    report.write_text("# XCAGI 每日更新日志 · 2020-01-01\n## 对外候选说明\n- 优化：合成工作流展示。\n")
    out = worker.run(payload(), {})
    assert out["ok"] is True and out["release_notes"]["notes"] == ["优化：合成工作流展示。"]


def test_original_audit_and_identity():
    manifest = json.loads((PACK / "manifest.json").read_text())
    direct = manifest["employee_config_v2"]["actions"]["direct_python"]
    assert manifest["id"] == "site-content-editor"
    assert manifest["name"] == "市场营销经理"
    assert direct["input_schema"]["required"] == ["content_change"]
    assert direct["action"] == "audit_content_change"
    assert worker.run(direct["burn_in_fixture"], {})["status"] == "approved"
    assert worker.run({"content_change": {"files": ["/etc/nginx.conf"]}}, {})["status"] == "rejected"
    assert worker.run(payload(workspace_root="/tmp/elsewhere"), {})["error_code"] == "invalid_marketing_input"


def test_scenario_editorial_retains_sources_and_no_unearned_publication():
    notes = [
        "优化：聊天任务进度更简洁，支持查看实际员工任务详情及相关交付文件。",
        "修复：改善多员工协作的计划、真实执行回执和附件交付。",
        "修复：明确禁止修改数据的只读任务不再被误判为要求写入。",
        "新增：已授权的自有模型额度管理模块可展示已核实的额度信息，未知或过期数据明确提示。",
    ]
    caveat = "候选说明，正式发布以验收为准。"
    drafts, assets, editorial = worker._channel_content(notes, "2020-01-01", caveat, include_video=True, include_poster=True)
    assert all(drafts["website"].count(note) == 1 for note in notes)
    assert "唯一 video_brief" in drafts["douyin"]
    assert editorial["social_source_note_numbers"] == [1, 2, 3]
    assert all(caveat in draft for draft in drafts.values())
    assert all("。。" not in draft for draft in drafts.values())
    assert "。。" not in assets[0]["params"]["prompt"]
    assert assets[1]["duration_seconds"] == 25 and len(assets[1]["storyboard"]) == 5
    assert all(shot["voiceover"] for shot in assets[1]["storyboard"])
    assert editorial["publication"] == "draft_only"
    # Unmatched source may not invent the employee workflow, quote savings or
    # claim rendered assets. The generic fallback still carries original facts.
    unrelated, assets, editorial = worker._channel_content(
        ["优化：合成流程展示。"], "2020-01-01", caveat,
        include_video=True, include_poster=True
    )
    assert "员工详情" not in unrelated["douyin"]
    assert any("合成流程展示" in shot["voiceover"] for shot in assets[1]["storyboard"])
    assert assets[0]["status"] == "awaiting_authorized_generation"
    assert assets[1]["status"] == "brief_only"
    assert editorial["social_source_note_numbers"] == [1]


def test_creative_assignment_is_real_worker_output_but_not_model_generation():
    # No hidden model calls, even when the existing direct host injects a callable.
    def reject_llm(*args, **kwargs):
        pytest.fail("deterministic read-only action must not silently charge a model")

    result = worker.run(payload(include_poster=True, include_video=True), {"call_llm": reject_llm})
    task = result["creative_task"]
    assert task["status"] == "awaiting_authorized_model"
    assert task["generation"]["performed"] is False
    assert task["generation"]["provider"] is None
    assert "不使用编程专用订阅" in task["generation"]["required"]
    assert [f["text"] for f in task["source"]["facts"]] == result["release_notes"]["notes"]
    assert task["side_effects"] == []
    timeline = result["asset_tasks"][1]["storyboard"]
    assert "voiceover" not in result["asset_tasks"][1] and "shots" not in result["asset_tasks"][1]
    assert all(shot["subtitle"] == shot["voiceover"] for shot in timeline)
    assert result["asset_tasks"][1]["status"] == "brief_only"


def test_single_storyboard_continuous_and_product_reference_truthful():
    notes = ["优化：聊天任务进度更简洁，支持查看实际员工任务详情及相关交付文件。",
             "修复：改善多员工协作的计划、真实执行回执和附件交付。"]
    _, assets, _ = worker._channel_content(notes, "2020-01-01", "候选未发布。", include_video=True, include_poster=True)
    image, video = assets
    rows = video["storyboard"]
    assert rows[0]["start_seconds"] == 0 and rows[-1]["end_seconds"] == 25
    assert all(a["end_seconds"] == b["start_seconds"] for a, b in zip(rows, rows[1:]))
    assert set(video).isdisjoint({"voiceover", "shots", "timeline"})
    for shot in rows:
        assert shot["end_seconds"] > shot["start_seconds"]
        assert shot["voiceover"] == shot["subtitle"]
        assert all(shot[key] for key in (
            "first_frame", "visual", "camera_motion", "first_frame_prompt",
            "image_to_video_prompt", "accuracy_check", "reference",
        ))
        assert shot["reference"]["status"] == "awaiting_authorized_reference"
    assert image["reference_requirements"]["status"] == "awaiting_authorized_product_reference"
    assert "空白浮动卡" in image["params"]["prompt"]
    assert "禁止生成模型重画界面" in image["params"]["prompt"]
    assert all(shot["source_note_ids"] == [1, 2] for shot in rows[1:-1])


def test_moments_single_integrated_caption_and_real_reference():
    notes = ["优化：聊天任务进度更简洁，支持查看实际员工任务详情及相关交付文件。",
             "修复：改善多员工协作的计划、真实执行回执和附件交付。"]
    _, _, editorial = worker._channel_content(notes, "2020-01-01", "候选未发布。")
    package = worker._moments_package(notes, editorial, [{"version": "1.0.2.6", "publication_state": "candidate"}])
    assert package["image_count"] == len(package["images"]) == 2
    assert package["caption"] is None and package["status"] == "no_verified_public_milestone"
    assert all(image["kind"] == "real_product_screenshot" and not image["generated"]
               for image in package["images"])
    assert package["images"][0]["proposed_source_note_ids"] == [1] and package["source_note_ids"] == []
    assert package["images"][0]["status"] == "awaiting_authorized_reference"
    assert package["caption_status"] == "withheld_no_completed_fact"
    assert package["publication"] == "not_published" and package["side_effects"] == []


def test_daily_default_never_constructs_video_or_poster(monkeypatch):
    monkeypatch.setattr(worker, "_storyboard", lambda *args: pytest.fail("no daily storyboard"))
    default = worker.run(payload(), {})
    assert default["asset_tasks"] == []
    assert "视频" in default["creative_task"]["assignment"]  # explicit no-video instruction
    assert "douyin" not in default["creative_task"]["deliverable_schema"]
    assert len(default["wechat_moments"]["images"]) == 2
    assert worker.run(payload(include_video="yes"), {})["error_code"] == "invalid_marketing_input"
    poster = worker.run(payload(include_poster=True), {})
    assert [x["kind"] for x in poster["asset_tasks"]] == ["image"]


def test_daily_capture_handoff_never_guesses_identity_or_calls_arbitrary_screenshot():
    result = worker.run(payload(), {})
    handoff = result["wechat_moments"]["capture_handoff"]
    assert handoff["suggested_host_tool"] == {"tool_id": "aiopen", "action": "ui_screenshot"}
    assert handoff["status"] == "internal_evidence_needed_not_dispatched"
    assert handoff["recipient_label"] == "小X"
    assert "tool_id" not in handoff and "action" not in handoff
    assert handoff["session_id"] is None and handoff["receipt"] is None
    assert handoff["dispatched"] is False
    assert all(not image["generated"] for image in result["wechat_moments"]["images"])
    assert result["asset_tasks"] == [] and result["side_effects"] == []
    assert worker.run(payload(session_id="fake"), {})["error_code"] == "invalid_marketing_input"


def test_published_catalog_only_claims_actual_record_not_candidate_features():
    notes = ["优化：聊天任务进度更简洁，支持查看实际员工任务详情及相关交付文件。"]
    _, _, editorial = worker._channel_content(notes, "2020-01-01", "候选未发布。")
    package = worker._moments_package(notes, editorial, [{"version": "1.0.2.6", "publication_state": "published"}])
    assert package["caption"] == "朋友们，今天官网发布记录更新了 🙂 XCAGI 1.0.2.6 标为已发布。"
    assert "任务进度" not in package["caption"]
    assert package["status"] == "awaiting_authorized_assets"
    assert package["capture_handoff"]["dispatched"] is False


def test_reviewed_synthetic_benchmark_is_the_only_daily_performance_claim(tmp_path, monkeypatch):
    root = worker._public_project_root()
    path = root / "docs/changelog/2020-01-02.marketing-benchmark.json"
    note = {
        "date": "2020-01-02", "kind": "spreadsheet_read_comparison",
        "scope": "synthetic_classroom_test", "reviewed_for_draft": True,
        "files": 2, "rows": 24, "correct_rows": 24, "before_ms": 45398, "after_ms": 23199,
        "before_calls": 2, "after_calls": 1, "before_model_calls": 0, "after_model_calls": 0,
        "proof_sha256": "a" * 64,
    }
    path.write_text(json.dumps(note))
    result = worker.run(payload(), {})
    m = result["wechat_moments"]
    assert "45秒" in m["caption"] and "23秒" in m["caption"] and "24行全对" in m["caption"]
    assert "测试版" in m["caption"] and "样表" in m["caption"]
    assert m["reviewed_classroom_benchmark"] == note
    assert m["capture_handoff"]["dispatched"] is False
    assert worker.run(payload(benchmark=note), {})["error_code"] == "invalid_marketing_input"
    note["correct_rows"] = 23
    path.write_text(json.dumps(note))
    assert worker.run(payload(), {})["wechat_moments"]["caption"] is None


def test_editorial_self_review_really_revises_from_evidence():
    benchmark = {"before_ms": 45398, "after_ms": 23199, "rows": 24}
    initial = ("朋友们😊 今天把原来分两次读的表格合到一次了！实测从45秒变23秒，"
               "少等约49%，24行全对，两种做法都没有额外消耗AI额度。"
               "仅本次两张合成表的测试版实测，还没正式上线。")
    review = worker._review_moments_caption(initial, benchmark)
    assert review["initial_caption"] == initial
    assert review["revised_caption"] != initial
    assert len(review["questions"]) == 5 and len(review["changes"]) == 2
    assert review["revised_caption"].startswith("每天要一张张打开表格的朋友")
    assert "一次读完" in review["revised_caption"]
    assert "与我的日常有什么关系" in review["changes"][0]
    assert "45秒变23秒" in review["revised_caption"] and "24行全对" in review["revised_caption"]
    assert "测试版" in review["revised_caption"] and "样表" in review["revised_caption"]
    assert review["performed"] and not review["model_generated"] and not review["result_verification_gate"]
    assert review["customer_intent"] == "unknown"


def test_daily_fallback_to_verified_past_use_even_if_no_new_changelog():
    root = worker._public_project_root()
    record = {
        "date": "2020-01-02", "kind": "spreadsheet_read_comparison",
        "scope": "synthetic_classroom_test", "reviewed_for_draft": True,
        "files": 2, "rows": 24, "correct_rows": 24, "before_ms": 45398, "after_ms": 23199,
        "before_calls": 2, "after_calls": 1, "before_model_calls": 0, "after_model_calls": 0,
        "proof_sha256": "b" * 64,
    }
    (root / "docs/changelog/2020-01-02.marketing-benchmark.json").write_text(json.dumps(record))
    # No 2020-01-02 changelog: yesterday's old real example can still be shared
    # as knowledge, not represented as a new change on 2020-01-03.
    result = worker.run({"action": "prepare_daily_marketing", "content_change": {"date": "2020-01-03"}}, {})
    assert result["ok"] and result["release_notes"]["notes"] == []
    assert result["daily_moments"]["minimum_target"] == result["daily_moments"]["prepared"] == 1
    assert result["wechat_moments"]["content_basis"] == "past_verified_usage"
    assert "之前在测试版" in result["wechat_moments"]["caption"]
    assert "今天在测试版" not in result["wechat_moments"]["caption"]
    assert result["asset_tasks"] == []
    assert len(result["wechat_moments"]["images"]) == 2
    assert result["side_effects"] == []
    # Candidate-only source still must not claim new work.
    before = worker.run(payload(), {})
    assert before["wechat_moments"]["content_basis"] == "today_verified_test"
    assert "今天在测试版" in before["wechat_moments"]["caption"]


def test_daily_no_verified_evidence_explicitly_does_not_fake_post():
    result = worker.run(payload(), {})
    assert result["daily_moments"]["minimum_target"] == 1
    assert result["daily_moments"]["prepared"] == 0
    assert result["daily_moments"]["status"] == "blocked_missing_evidence"
    assert result["wechat_moments"]["caption"] is None
    assert result["wechat_moments"]["publication"] == "not_published"
