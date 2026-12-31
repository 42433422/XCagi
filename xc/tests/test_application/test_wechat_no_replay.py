import asyncio
import json
from app.application import wechat_reception as reception


def test_original_api_no_replay_and_late_report(tmp_path, monkeypatch):
    monkeypatch.setattr(reception, "_wechat_data_dir", lambda: tmp_path)
    (tmp_path / "wechat-allowlist.json").write_text(json.dumps(["Synthetic group"]))
    t = [1000]
    monkeypatch.setattr(reception.time, "time", lambda: t[0])
    accepted = reception.enqueue_wechat_active("Synthetic group", "sample", source="wechat_tool")
    assert accepted["ok"]
    assert reception.claim_wechat_active()["id"] == accepted["id"]
    t[0] += 181
    assert reception.claim_wechat_active() is None
    assert reception._load_active_outbox()[0]["status"] == "uncertain"
    report = asyncio.run(reception.campus_outbox_ack({"user_id":1}, {"id":accepted["id"], "ok":True}))
    assert report["ok"] and report["recipient_confirmed"] is False
    assert reception.claim_wechat_active() is None
    assert not asyncio.run(reception.campus_outbox_ack({"user_id":1}, {"id":accepted["id"], "ok":True}))["ok"]


def test_historical_unresolved_not_silently_pruned(tmp_path, monkeypatch):
    monkeypatch.setattr(reception, "_wechat_data_dir", lambda: tmp_path)
    (tmp_path / "wechat-allowlist.json").write_text(json.dumps(["Synthetic group"]))
    old = [{"id":f"wxactive-{i}", "status":"uncertain", "updated_at":1} for i in range(220)]
    reception._save_active_outbox(old)
    assert reception.enqueue_wechat_active("Synthetic group", "sample")["ok"]
    current = reception._load_active_outbox()
    assert len(current) == 221 and current[:220] == old
