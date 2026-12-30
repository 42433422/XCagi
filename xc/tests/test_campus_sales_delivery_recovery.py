"""校园业务员交付卡死根因回归测试：持久构建目录、超时回收/去重绕过、客户修改触发与修订补发。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture()
def mod(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("XCAGI_CAMPUS_SALES_OUT_DIR", str(tmp_path / "out"))
    import importlib.util

    pack = Path(__file__).resolve().parents[1] / "mods" / "_employees" / "campus-sales-employee"
    emp_file = pack / "backend" / "employees" / "campus_sales_employee.py"
    spec = importlib.util.spec_from_file_location(f"_test_campus_rec_{tmp_path.name}", emp_file)
    assert spec and spec.loader
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    yield m


def test_ensure_builder_dir_never_overwrites_persistent_from_tmp(mod, tmp_path: Path):
    st_mod = mod.store
    src = tmp_path / "volatile_tmp_src"
    src.mkdir()
    (src / "run_all.py").write_text('print("ORIGINAL")', encoding="utf-8")
    (src / "templates").mkdir()
    (src / "templates" / "03.docx").write_bytes(b"tpl")

    st_mod.update(7, lambda st: st["config"].update(builder_dir=str(src)))
    bdir = st_mod.ensure_builder_dir(7)
    assert (bdir / "run_all.py").read_text(encoding="utf-8") == 'print("ORIGINAL")'
    assert (bdir / "templates" / "03.docx").is_file()

    # 模拟之后 /tmp 源文件被改动或删除：持久目录绝不被反向覆盖
    (src / "run_all.py").write_text('print("OVERWRITTEN_BY_TMP")', encoding="utf-8")
    (bdir / "local_patch.py").write_text("# persistent customization", encoding="utf-8")
    bdir2 = st_mod.ensure_builder_dir(7)
    assert bdir2 == bdir
    assert (bdir / "run_all.py").read_text(encoding="utf-8") == 'print("ORIGINAL")'
    assert (bdir / "local_patch.py").is_file()


def test_retry_failed_bypasses_dedupe_and_stale_sending_recovers(mod):
    st_mod = mod.store
    r = mod.queue_message(7, "变树", "收到，马上给你改分工表")
    assert r["ok"]
    iid = r["id"]

    claimed = mod.outbox_claim(7)
    assert claimed and claimed["id"] == iid and claimed["status"] == "sending"

    # 手动显式 retry_failed：不能再被 enqueue_outbox 的 dedupe 吞回 sending 状态
    st_mod.update(7, lambda st: st["outbox"][0].update(updated_at=time.time() - 400))
    rr = st_mod.retry_failed(7)
    assert len(rr["queued_ids"]) == 1 and rr["queued_ids"][0] == iid
    after = [it for it in st_mod.load(7)["outbox"] if it["id"] == iid][0]
    assert after["status"] == "pending"
    claimed2 = mod.outbox_claim(7)
    assert claimed2 and claimed2["id"] == iid

    # 已证实「未发出」（文字还在输入框）的失败：冷却过后由常驻泵自动恢复重发，且受次数上限约束
    mod.outbox_ack(7, iid, False, "", "点击发送后文字仍停留在输入框，未发出")
    st_mod.update(7, lambda st: st["outbox"][0].update(updated_at=time.time() - 60, next_try=0.0))
    auto = mod.outbox_claim(7)
    assert auto and auto["id"] == iid
    mod.outbox_ack(7, iid, False, "", "点击发送后文字仍停留在输入框，未发出")
    st_mod.update(7, lambda st: st["outbox"][0].update(attempts=3, updated_at=time.time() - 60, next_try=0.0))
    assert mod.outbox_claim(7) is None  # attempts 达上限不再无限重试

    # 超过 1 小时的历史 sending 僵尸项：标记 failed 停止悬挂，绝不自动重发陈旧消息
    old_r = mod.queue_message(7, "变树", "三小时前的旧消息")
    old_id = old_r["id"]

    def _age(st):
        for it in st["outbox"]:
            if it["id"] == old_id:
                it.update(status="sending", created_at=time.time() - 9000, updated_at=time.time() - 400)

    st_mod.update(7, _age)
    mod.outbox_claim(7)
    old_it = [it for it in st_mod.load(7)["outbox"] if it["id"] == old_id][0]
    assert old_it["status"] == "failed" and "已停自动重发" in old_it["error"]


def test_parse_role_members_formats():
    from importlib.util import module_from_spec, spec_from_file_location

    p = Path(__file__).resolve().parents[1] / "mods" / "_employees" / "campus-sales-employee" / "backend" / "vendor" / "campus_sales" / "roles.py"
    spec = spec_from_file_location("_campus_roles_test", p)
    assert spec and spec.loader
    m = module_from_spec(spec)
    spec.loader.exec_module(m)
    expected = {"A": "白鹤", "B": "曹仟玄", "C": "高德宝", "D": "任奕诚", "E": "崔佳豪"}
    assert m.parse_role_members("组长：白鹤；成员：曹仟玄、高德宝、任奕诚、崔佳豪") == expected
    assert m.parse_role_members("组长白鹤，其他成员曹仟玄、高德宝、任奕诚、崔佳豪") == expected
    assert m.parse_role_members("白鹤、曹仟玄、高德宝、任奕诚、崔佳豪") == expected
    assert m.parse_role_members("") == {}

    assert m.is_client_revision_request("把这几个人替换成岗位ABCDE，另外做一个清单表格给我")
    assert not m.is_client_revision_request("PDF版再发我一下")
    assert not m.is_client_revision_request("重发一下压缩包")


def test_client_revision_triggers_generation_even_with_missing_cover(mod, monkeypatch):
    calls = []
    monkeypatch.setattr(mod.brain, "kick_generate", lambda uid, **kw: calls.append((uid, kw)) or {"ok": True, "started": True})

    async def fake_llm(sys_prompt, user_prompt):
        return json.dumps({"reply": "收到，马上按ABCDE和分工清单给你改", "remember": [], "send_files": []}, ensure_ascii=False)

    msg = "组长白鹤：其他成员，曹仟玄，高德宝，任奕诚，崔佳豪，把这几个人，替换成你给我的方案中的岗位中的ABCDE，另外，做一个类似的文件表格给我"
    res = asyncio.run(mod.brain.handle_wechat_turn(7, "变树", "client", msg, [], fake_llm))
    assert res["queued"] is True
    assert len(calls) == 1
    uid, kw = calls[0]
    assert uid == 7 and kw.get("revision") is True and kw.get("to_client") is True


def test_generate_passes_members_json_and_deliver_revision_dedupes(mod, monkeypatch, tmp_path: Path):
    out_dir = tmp_path / "deliveries"
    sup = out_dir / "支撑资料"
    sup.mkdir(parents=True)
    st_mod = mod.store
    st_mod.update(7, lambda st: (
        st["config"].update(deliverables_dir=str(out_dir)),
        st["cover"].update(group="组长：白鹤；成员：曹仟玄、高德宝、任奕诚、崔佳豪"),
    ))

    bdir = tmp_path / "builder"
    bdir.mkdir()
    (bdir / "run_all.py").write_text("# dummy", encoding="utf-8")
    monkeypatch.setattr(st_mod, "ensure_builder_dir", lambda uid: bdir)

    seen_cmd = []

    def fake_run(cmd, **kwargs):
        seen_cmd.append(cmd)
        (out_dir / "实习报告-样例.zip").write_bytes(b"PK\x05\x06" + b"\x00" * 18 + b"content-v1")
        (sup / "小组分工与原始资料清单.xlsx").write_bytes(b"xlsx")
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(mod.brain.subprocess, "run", fake_run)
    res = mod.brain.generate_deliverables_sync(7)
    assert res["ok"] is True
    assert "--members-json" in seen_cmd[0]
    mj = json.loads(seen_cmd[0][seen_cmd[0].index("--members-json") + 1])
    assert mj == {"A": "白鹤", "B": "曹仟玄", "C": "高德宝", "D": "任奕诚", "E": "崔佳豪"}

    cat = st_mod.file_catalog(7)
    assert "zip" in cat and "division_xlsx" in cat

    # 模拟初稿此前已交付过：_initial_delivery 返回 None，_run_bg_deliver 走 _deliver_revision 补发客户新包+清单表
    st_mod.mark_notified(7, f"delivered:{mod.brain._cover_key(st_mod.load(7)['cover'])}", True)
    assert mod.brain._initial_delivery(7) is None

    before = len(st_mod.load(7)["outbox"])
    r1 = mod.brain._deliver_revision(7, to_client=True, to_boss=True)
    assert r1 is not None
    ob = st_mod.load(7)["outbox"][before:]
    to_client = [it for it in ob if it["target"] == "变树"]
    assert len(to_client) == 1 and to_client[0]["source"] == "revision_delivery_client"
    assert len(to_client[0]["files"]) == 2  # zip + division_xlsx 两份文件都附上
    assert all(Path(f).is_file() for f in to_client[0]["files"])
    assert any(it["target"] == "泷" and it["source"] == "revision_delivery_boss" and it["status"] == "awaiting_xiaox" for it in ob)

    # 相同内容哈希再次触发：不重复给客户发同一份文件
    r2 = mod.brain._deliver_revision(7, to_client=True, to_boss=True)
    assert r2 is None


def test_run_bg_deliver_success_routes_revision(mod, monkeypatch):
    called = []
    monkeypatch.setattr(mod.brain, "generate_deliverables_sync", lambda uid: {"ok": True, "elapsed_sec": 9, "file_count": 9})
    monkeypatch.setattr(mod.brain, "_deliver_revision", lambda uid, to_client=True, to_boss=True: called.append((uid, to_client, to_boss)) or {"ok": True})
    mod.brain._run_bg_deliver(7, True, True, False, revision=True)
    assert called == [(7, True, True)]
