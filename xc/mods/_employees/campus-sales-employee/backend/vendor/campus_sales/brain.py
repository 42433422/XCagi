"""校园业务员对话决策、交付物生成与主动跟进（薄编排层，复用宿主模型通道与本地文档脚本）。"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from . import store
from .roles import is_client_revision_request as _is_client_revision_request, parse_role_members

logger = logging.getLogger(__name__)

LlmFn = Callable[[str, str], Awaitable[str]]

_PACK_DIR = Path(__file__).resolve().parents[3]
_SYS_PROMPT_CACHE = ""
_GEN_LOCK = threading.Lock()


def pack_system_prompt() -> str:
    global _SYS_PROMPT_CACHE
    if _SYS_PROMPT_CACHE:
        return _SYS_PROMPT_CACHE
    try:
        m = json.loads((_PACK_DIR / "manifest.json").read_text(encoding="utf-8"))
        _SYS_PROMPT_CACHE = str(m["employee_config_v2"]["cognition"]["agent"]["system_prompt"])
    except (OSError, ValueError, KeyError, TypeError):
        _SYS_PROMPT_CACHE = "你是「校园业务员」，负责对接客户订单、整理交付资料、主动询问缺失信息并向老板汇报。微信口语简洁，不说废话，不编造未知信息。"
    return _SYS_PROMPT_CACHE


def extract_json(text: str) -> dict[str, Any]:
    raw = str(text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.S).strip()
    start = raw.find("{")
    if start < 0:
        raise ValueError("模型回复不含 JSON 对象")
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(raw)):
        ch = raw[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                block = raw[start : i + 1]
                try:
                    return json.loads(block)
                except json.JSONDecodeError:
                    cleaned = re.sub(r",\s*([}\]])", r"\1", block)
                    return json.loads(cleaned)
    raise ValueError("JSON 未闭合")


def _cover_key(cover: dict[str, Any]) -> str:
    return "|".join(str(cover.get(k) or "").strip() for k in ("name", "student_id", "class_name", "group", "advisor"))


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", str(s or ""))


def _format_history(user_id: int, contact: str, screen_history: list[dict[str, Any]] | None) -> str:
    lines: list[str] = []
    for h in (screen_history or [])[-10:]:
        if isinstance(h, str):
            if h.strip():
                lines.append(h.strip())
            continue
        t = str(h.get("text") or "").strip()
        if not t:
            continue
        t = store.clean_outbound_text(t)
        if not t:
            continue
        who = "我（我方已发）" if h.get("self") else "对方"
        lines.append(f"{who}：{t}")
    st = store.load(user_id)
    extra: list[str] = []
    screen_norm = {
        _norm(h if isinstance(h, str) else h.get("text"))
        for h in (screen_history or [])
    }
    for it in (st.get("outbox") or []):
        if it.get("target") == contact and it.get("status") == "sent":
            t = store.clean_outbound_text(it.get("text"))
            fnames = [Path(f).name for f in (it.get("files") or [])]
            key = _norm(t)
            if (t and key not in screen_norm) or fnames:
                fpart = f" [附文件：{'、'.join(fnames)}]" if fnames else ""
                extra.append(f"我方已确认发出：{t}{fpart}")
    for r in (st.get("receipts") or []):
        if r.get("target") == contact and not r.get("ok"):
            extra.append(f"我方发送失败记录：{(r.get('text') or '')[:40]} -> {r.get('error') or r.get('detail')}")
    tail = lines[-10:]
    ctx = "屏幕可见对话（按时间从上到下）：\n" + ("\n".join(tail) if tail else "（暂不可见）")
    if extra[-12:]:
        ctx += "\n\n我方外发账本中已确认/失败的真实记录（避免重复发送或误以为已交付）：\n" + "\n".join(extra[-12:])
    return ctx


def _state_brief(user_id: int) -> str:
    st = store.load(user_id)
    cat = store.file_catalog(user_id)
    miss = store.missing_cover_fields(user_id)
    cov = st["cover"]
    cov_desc = "，".join(f"{store.COVER_LABELS[k]}={'未提供' if not str(cov.get(k) or '').strip() else cov[k]}" for k in ("name", "student_id", "class_name", "group", "advisor"))
    if cat:
        files_desc = "、".join(f"{v['label']}[key={k}]" for k, v in cat.items())
    else:
        files_desc = "（当前目录尚未生成可交付文件）"
    ob = st.get("outbox") or []
    pend = sum(1 for it in ob if it.get("status") == "pending")
    fail = sum(1 for it in ob if it.get("status") == "failed")
    facts = "；".join(st.get("facts", [])[-10:]) or "无"
    reqs = "\n".join(f"- {r}" for r in st.get("requirements", [])[:8])
    d = st.get("deliverables") or {}
    gen_info = "正在生成中" if d.get("running") else (f"最近生成于 {time.strftime('%m-%d %H:%M', time.localtime(d['generated_at']))}" if d.get("generated_at") else "尚未跑过生成")
    if d.get("last_error"):
        gen_info += f"（上次错误：{str(d['last_error'])[:120]}）"
    return (
        f"当前选题：{st['config'].get('topic')}题《{st['config'].get('topic_title')}》（当前生成脚本按01题完整编制）。\n"
        f"封面信息：{cov_desc}。核心待补字段：{'、'.join(miss) if miss else '已齐'}。\n"
        f"资料生成状态：{gen_info}（文件由系统按 key 统一打包发送，你无需也无法访问任何本地文件路径）。\n"
        f"当前真实可发送文件 key：{files_desc}。\n"
        f"外发队列：待发送 {pend} 条，失败 {fail} 条。\n"
        f"业务要求备忘：\n{reqs}\n已记住的补充事实：{facts}"
    )


def generate_deliverables_sync(user_id: int, note: str = "") -> dict[str, Any]:
    """运行参数化生成脚本重新产出 Word/PDF/底稿/压缩包，带封面字段，结果落账。"""
    if not _GEN_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "文档生成任务正在运行中，请稍候"}

    def _mark(running: bool, err: str = "", summary: str = "") -> None:
        def _u(st: dict[str, Any]) -> None:
            st["deliverables"]["running"] = running
            if err is not None:
                st["deliverables"]["last_error"] = err
            if summary:
                st["deliverables"]["builder_summary"] = summary[:1500]
        store.update(user_id, _u)

    try:
        _mark(True, "", "")
        bdir = store.ensure_builder_dir(user_id)
        script = bdir / "run_all.py"
        if not script.is_file():
            raise FileNotFoundError(f"生成脚本不存在：{script}（请确认交付构建脚本已就位）")
        st = store.load(user_id)
        cov = st["cover"]
        out_dir = st["config"]["deliverables_dir"]
        cmd = [sys.executable, str(script), "--out", out_dir]
        for flag, key in (("--name", "name"), ("--student-id", "student_id"), ("--class-name", "class_name"), ("--group", "group"), ("--advisor", "advisor")):
            val = str(cov.get(key) or "").strip()
            if val:
                cmd += [flag, val]
        rm = parse_role_members(cov.get("group") or "")
        if rm:
            cmd += ["--members-json", json.dumps(rm, ensure_ascii=False)]
        t0 = time.time()
        proc = subprocess.run(cmd, cwd=str(bdir), capture_output=True, text=True, timeout=900)
        elapsed = round(time.time() - t0, 1)
        tail = (proc.stdout or "")[-900:] + ("\n[stderr] " + (proc.stderr or "")[-400:] if proc.returncode != 0 else "")
        cat = store.file_catalog(user_id)
        ck = _cover_key(cov)

        def _ok_update(st: dict[str, Any]) -> None:
            st["deliverables"]["running"] = False
            st["deliverables"]["cover_key"] = ck
            if proc.returncode == 0 and cat:
                st["deliverables"]["generated_at"] = time.time()
                st["deliverables"]["last_error"] = ""
                st["deliverables"]["builder_summary"] = tail[-1200:]
            else:
                st["deliverables"]["last_error"] = f"exit={proc.returncode}: {tail[-400:]}"
        store.update(user_id, _ok_update)
        ok = proc.returncode == 0 and bool(cat)
        return {"ok": ok, "elapsed_sec": elapsed, "file_count": len(cat), "keys": sorted(cat.keys()), "log_tail": tail[-600:], "cover_key": ck, "note": note}
    except Exception as exc:
        _mark(False, str(exc)[:400], "")
        logger.exception("campus-sales generate failed")
        return {"ok": False, "error": str(exc)[:400]}
    finally:
        _GEN_LOCK.release()


def _redeliver_after_cover(user_id: int, gen_res: dict[str, Any], to_client: bool = True, to_boss: bool = True) -> None:
    st = store.load(user_id)
    client = st["config"]["client_contact"]
    boss = st["config"]["boss_contact"]
    cov = st["cover"]
    if gen_res.get("ok"):
        zip_files = store.resolve_file_keys(user_id, ["zip"])
        preview = store.resolve_file_keys(user_id, ["report_pdf"])
        files_c = zip_files or store.resolve_file_keys(user_id, ["report_pdf", "diary_pdf", "grade_docx"])
        ck = gen_res.get("cover_key") or ""
        if to_client and store.get_notified(user_id, f"delivered:{ck}") != True:
            txt = (
                f"封面信息已给你补齐（{cov.get('name') or ''} {cov.get('student_id') or ''} {cov.get('class_name') or ''}），"
                f"报告、15篇日志和成绩评定表已重新生成，压缩包按 学号-姓名-班级 命名发你。"
            )
            store.enqueue_outbox(user_id, client, txt, files_c, source="cover_redeliver_client")
            store.mark_notified(user_id, f"delivered:{ck}", True)
        if to_boss:
            bfiles = store.resolve_file_keys(user_id, ["zip"]) or preview
            btxt = f"老板，封面信息已补齐（{cov.get('name') or ''} / {cov.get('student_id') or ''} / {cov.get('class_name') or ''}）并重出了全套文件，已发变树（如客户此前已收初稿也会补发新包）。给您也发一份存档。"
            store.enqueue_outbox(user_id, boss, btxt, bfiles, source="cover_redeliver_boss")
    else:
        err = gen_res.get("error") or gen_res.get("log_tail") or "生成失败"
        store.enqueue_outbox(user_id, boss, f"老板，按新封面信息重新生成实习资料时失败了：{str(err)[:120]}。文件暂未重发，我正在排查原因。", [], source="gen_fail_boss")


def _initial_delivery(user_id: int) -> dict[str, Any] | None:
    """首次把已生成的完整初稿交付给客户，并向老板汇报；返回是否触发了交付。"""
    st = store.load(user_id)
    ck = _cover_key(st["cover"])
    if store.get_notified(user_id, f"delivered:{ck}") == True:
        return None
    cat = store.file_catalog(user_id)
    if not cat:
        return None
    client = st["config"]["client_contact"]
    boss = st["config"]["boss_contact"]
    zip_files = store.resolve_file_keys(user_id, ["zip"])
    client_files = zip_files or store.resolve_file_keys(user_id, ["report_pdf", "report_docx", "diary_pdf", "grade_docx"])
    preview = store.resolve_file_keys(user_id, ["report_pdf"])
    all_c = list(dict.fromkeys(client_files + (preview if zip_files else [])))[:4]
    miss = store.missing_cover_fields(user_id)
    ask = ""
    if miss:
        ask = f"封面还差的{'、'.join(miss)}我先空着没乱填，你把{'、'.join(miss)}发我（小组成员、指导教师有也一起发），我补进去直接按「学号-姓名-班级」重新命名压缩包再发你一版。"
    txt = (
        f"初稿给你做好了，选题按附录A的01题《{st['config']['topic_title']}》（跟指导书和模板示范同一题，好对照）。"
        "任务书要交的报告Word+PDF、成绩评定表Word、第18到20周共15篇日志PDF这些核心件都在压缩包里（另附了日志Word、底稿和5张图方便你改），我发你压缩包再附一份报告PDF方便手机先翻。"
        "任务书规定上传课程网站的压缩包名叫「学号-姓名-班级.rar」，我先打通用zip（手机电脑都能直接解压），你正式上传前转成rar即可。"
        "规范和政策文号都真实可查；现场调研明细先按自洽口径填了完整示例并在附录注明，可按实测替换；现场照片没伪造，包里附了拍摄点位清单，按机位实地补拍至少3张放进去就行。"
        + (f" {ask}" if ask else "封面信息也已按你给的填好了，要改哪部分直接跟我说。")
    )
    store.enqueue_outbox(user_id, client, txt, all_c, source="initial_delivery_client")
    bfiles = preview or zip_files
    btxt = (
        f"老板，变树的《交通综合实习》初稿已做好并主动发给变树了（选题01：{st['config']['topic_title']}，含报告Word/PDF、15篇日志、成绩评定表和计算底稿打包）。"
        + ("封面姓名/学号/班级已问变树要，收到后我会自动补封面重打包发他。" if miss else "封面信息已填齐。")
        + "报告PDF也发您一份方便直接查看，有要调整的地方您直接跟我说。"
    )
    store.enqueue_outbox(user_id, boss, btxt, bfiles, source="initial_delivery_boss")
    store.mark_notified(user_id, f"delivered:{ck}", True)
    return {"client_files": len(all_c), "boss_preview": bool(bfiles)}


def _deliver_revision(user_id: int, to_client: bool = True, to_boss: bool = True) -> dict[str, Any] | None:
    """把修订包与分工清单表交付客户并汇报老板，按压缩包内容哈希去重。"""
    st = store.load(user_id)
    cat = store.file_catalog(user_id)
    zp = (cat.get("zip") or {}).get("path")
    if not zp or not Path(zp).is_file():
        return None
    nkey = "rev_delivered:" + hashlib.sha1(Path(zp).read_bytes()).hexdigest()[:14]
    if store.get_notified(user_id, nkey) == True:
        return None
    client, boss = st["config"]["client_contact"], st["config"]["boss_contact"]
    m = parse_role_members(st["cover"].get("group") or "")
    who = f"（{'、'.join(m.values())}）" if len(m) == 5 else ""
    miss = store.missing_cover_fields(user_id)
    if to_client:
        txt = (
            f"按你们要求改好新版了：报告表1和附录A分工表已把岗位A到E对应到人{who}并写明各阶段分工，另做了《小组分工与原始资料清单.xlsx》，2张CAD图（.dxf）、计算底稿和复算脚本也都放进压缩包了。清单表格单独发你一份。"
            + (f"封面还差{'、'.join(miss)}，我先留空，发来再补。" if miss else "")
        )
        store.enqueue_outbox(user_id, client, txt, store.resolve_file_keys(user_id, ["zip", "division_xlsx"]), source="revision_delivery_client")
    if to_boss:
        btxt = "老板，变树要的ABCDE分工、各阶段任务和原始资料清单表（含CAD图）已重出好" + ("并已发给变树，新包和清单表给您存档。" if to_client else "，文件已就绪。")
        store.enqueue_outbox(user_id, boss, btxt, store.resolve_file_keys(user_id, ["zip", "division_xlsx"]), source="revision_delivery_boss")
    store.mark_notified(user_id, nkey, True)
    return {"delivered": bool(to_client), "boss_notified": bool(to_boss)}


def _run_bg_deliver(user_id: int, to_client: bool, to_boss: bool, redeliver_cover: bool, revision: bool = False) -> None:
    res = generate_deliverables_sync(user_id)
    if redeliver_cover and not revision:
        _redeliver_after_cover(user_id, res, to_client=to_client, to_boss=to_boss)
        return
    boss = store.load(user_id)["config"]["boss_contact"]
    if res.get("ok"):
        if revision:
            _deliver_revision(user_id, to_client=to_client, to_boss=to_boss)
            return
        delivered = _initial_delivery(user_id) if to_client else None
        if delivered:
            return
        if to_client:
            _deliver_revision(user_id, to_client=True, to_boss=True)
            return
        bfiles = store.resolve_file_keys(user_id, ["report_pdf"]) or store.resolve_file_keys(user_id, ["zip"])
        store.enqueue_outbox(user_id, boss, f"老板，实习资料生成完成（耗时 {res.get('elapsed_sec')}s，共 {res.get('file_count')} 类文件）。报告PDF发您一份备查，需要压缩包或调整哪部分直接跟我说。", bfiles, source="gen_done_boss")
    else:
        err = res.get("error") or res.get("log_tail") or "生成失败"
        store.enqueue_outbox(user_id, boss, f"老板，实习资料生成未成功：{str(err)[:140]}。我没有向客户发不存在的文件，正在排查。", [], source="gen_fail_boss")


def kick_generate(user_id: int, to_client: bool = True, to_boss: bool = True, redeliver_cover: bool = False, background: bool = True, revision: bool = False) -> dict[str, Any]:
    if (store.load(user_id).get("deliverables") or {}).get("running"):
        return {"ok": True, "already_running": True}
    if not background:
        res = generate_deliverables_sync(user_id)
        if revision:
            _deliver_revision(user_id, to_client=to_client, to_boss=to_boss)
        elif redeliver_cover:
            _redeliver_after_cover(user_id, res, to_client=to_client, to_boss=to_boss)
        return res
    th = threading.Thread(target=_run_bg_deliver, args=(int(user_id), to_client, to_boss, redeliver_cover, revision), daemon=True, name="campus-sales-gen")
    th.start()
    return {"ok": True, "started": True, "background": True}


async def handle_wechat_turn(
    user_id: int,
    contact: str,
    role: str,
    message: str,
    screen_history: list[dict[str, Any]] | None,
    llm: LlmFn,
    is_group: bool = False,
) -> dict[str, Any]:
    if role not in ("client", "boss"):
        return {"queued": False, "reason": "非校园业务员对接联系人"}
    if is_group:
        return {"queued": False, "reason": "群聊不启用校园业务员私聊业务逻辑"}
    if not store.is_new_incoming(user_id, contact, message):
        return {"queued": False, "reason": "重复消息（15分钟内已受理）", "duplicate": True}

    # 封面字段确定性提取 + 模型提取合并
    regex_cov = store.extract_cover_regex(message)
    if regex_cov:
        store.apply_cover_updates(user_id, regex_cov)  # 校验落盘

    st0 = store.load(user_id)
    client_target = str(st0["config"]["client_contact"])
    boss_target = str(st0["config"]["boss_contact"])
    brief = _state_brief(user_id)
    hist_txt = _format_history(user_id, contact, screen_history)
    sys_prompt = pack_system_prompt()
    me = store.parse_money_event(message, role=role)
    money_block = store.money_prompt_block(me, contact) if me else ""

    if role == "client":
        task_prompt = (
            f"【身份与关系】你是「校园业务员」，现在在微信里对接你的业务客户「{contact}」（外部派单方，不是老板）。老板是泷，不要把客户当老板，也不要把老板的私事发给客户。\n"
            f"【业务状态】\n{brief}\n\n【对话上下文】\n{hist_txt}\n\n"
            f"【对方刚发来的新消息】\n{contact}：{message}\n\n"
            "【请决策并只输出一个 JSON 对象】字段：\n"
            '- reply: string，你回给客户的微信消息（1到4句口语，专业自然）。若对方只是简单确认或闲聊但交付/跟进还没做完，别只回「好的」，要推进正事。\n'
            '- send_files: string[]，本次要随消息发给客户发文件 key 列表（只能从上文“当前真实可发送文件 key”里选，如 ["zip"] 或 ["report_pdf"]；不需要发文件就给 []，绝不要虚构 key 或在文字里谎称已发不在列表里的文件）。\n'
            '- cover_updates: object，若对方这条消息给出了实习封面的姓名 name / 学号 student_id / 班级 class_name / 小组成员 group / 指导教师 advisor 才填对应字段，否则 {}。\n'
            '- remember: string[]，需要记住的新业务事实（0到3条，没有就 []）。\n'
            '- boss_report: string，需要向老板泷同步的重要进展/报价/风险/拍板请求（没有就空字符串 ""，日常寒暄不要报给老板）。\n'
            "注意：若系统已经把初稿发出去了（见外发账本记录），客户再回复时不要重复发同一套文件，除非客户要求重发、重发PDF/文件或补了封面信息需要重发新版；若客户补了完整封面信息（姓名学号班级齐了），可以在 reply 里告诉他马上重打包发他，系统会自动重出并补发。\n"
            '例如客户只回“PDF”，可回 reply="PDF版发你，上面也有整套压缩包" 且 send_files=["report_pdf"]；客户回“压缩包”或“重发”则 send_files=["zip"]。\n'
            '若本轮 send_files 非空（本轮会随消息一起发出文件），reply 里说“发你/发过去了”，不要矛盾地说“之前已经发过了”。\n'
            "只输出纯 JSON 对象，不要加 ```json 代码块围栏，也不要输出任何 JSON 以外的说明文字。"
        )
    else:
        recent_client = st0.get("history", {}).get(client_target, [])[-8:]
        rc_txt = "\n".join(f"{h.get('who')}：{h.get('text')}" for h in recent_client)
        task_prompt = (
            f"【身份与关系】对方「{contact}」是你的老板/管理员（泷，与抖音「大狗不叫」是同一人）。你是他手下的「校园业务员」，对老板说话尊重、简洁、汇报事实和结果（叫“老板”或直接说话都行，不要叫客户）。\n"
            f"【当前业务状态】\n{brief}\n\n最近与客户 {client_target} 的互动：\n{rc_txt or '（暂无）'}\n\n"
            f"【你与老板的对话上下文】\n{hist_txt}\n\n"
            f"【老板刚发来的新消息】\n{contact}：{message}\n\n"
            "【请决策并只输出一个 JSON 对象】字段：\n"
            '- reply: string，回给老板的话（简洁清楚，汇报真实状态；不确定就直说）。\n'
            '- send_files_to_boss: string[]，老板想看文件/成果时发给老板的文件 key 列表（从“当前真实可发送文件 key”里选，如 ["zip","report_pdf"]，不要就给 []）。\n'
            '- send_client: object|null，老板明确要求你转告/发送给客户时才填 {"text":"要发给客户的话","send_files":["zip"]}，否则 null。\n'
            '- cover_updates: object，老板明确给出客户这单实习报告的封面信息时才填（name/student_id/class_name/group/advisor），老板本人的私人信息不要填进实习封面。\n'
            '- run_deliverables: boolean，老板要求重新生成/重新做一套/按新封面重出时 true。\n'
            '- deliver_client_after_gen: boolean，重新生成后是否直接发给客户（老板要求发给客户时 true）。\n'
            '- post_moment: object|null，老板明确要求发朋友圈时才填 {"text":"朋友圈文案","file_keys":[],"visibility":"public"}'
            '（老板没明说公开/私密时默认 public，老板说仅自己可见/测试用 private；file_keys 只放图片类交付文件 key），不发圈填 null。\n'
            '- remember: string[]，需要记住的老板指示（0到3条）。\n'
            "注意：如果老板只是普通聊天或问进展，如实简短回答即可；老板说「你先别发」「暂停」这类指令时记住并停止主动外发建议（系统仍受老板控制）。\n"
            '若本轮 send_files_to_boss 非空（本轮会随消息一起发文件给老板），reply 里说“发您了/给您发过去”，不要矛盾地说“已经发过了”。\n'
            "只输出纯 JSON 对象，不要加 ```json 代码块围栏，也不要输出任何 JSON 以外的说明文字。"
        )
    if money_block:
        task_prompt += "\n\n" + money_block

    def _clean_reply_candidate(raw: Any) -> dict[str, Any] | None:
        s = str(raw or "").strip()
        if not s:
            return None
        try:
            d = extract_json(s)
        except Exception:  # noqa: BLE001 - 非 JSON 时按纯文本回复候选处理（仍需过安全护栏）
            cleaned = store.clean_outbound_text(s)
            return {"reply": cleaned} if store.is_safe_outbound_text(cleaned) else None
        if not isinstance(d, dict):
            return None
        reply_clean = store.clean_outbound_text(d.get("reply") or "")
        if reply_clean and not store.is_safe_outbound_text(reply_clean):
            return None
        d["reply"] = reply_clean
        return d

    data: dict[str, Any] | None = None
    last_err = ""
    strict_extra = ""
    for attempt in range(2):
        try:
            raw = await llm(sys_prompt, task_prompt + strict_extra)
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)[:120]
            strict_extra = "\n\n【强制要求】严禁调用工具或输出任何 <tool_call> 标签，只输出纯 JSON 对象。"
            continue
        data = _clean_reply_candidate(raw)
        if data is not None:
            break
        last_err = "模型输出含工具标签或无法解析"
        strict_extra = '\n\n【强制纠偏】严禁输出 <tool_call>、<function> 等标签或本机文件路径。你只通过 JSON 字段发消息和发文件：只输出一个纯 JSON，如 {"reply":"PDF版发你","send_files":["report_pdf"]}。'

    if data is None or (not str(data.get("reply") or "").strip() and not data.get("send_files") and not data.get("send_files_to_boss")):
        store.record_note(user_id, contact, f"AI处理异常（已拦截不外发标签内容）：{last_err or '返回为空'}")
        return {"queued": False, "reason": f"校园业务员模型处理未完成：{last_err[:80]}", "llm_error": True}

    data, money_report = store.guard_money_decision(data, me, contact, role, message)
    store.record_incoming(user_id, contact, message)

    if data.get("remember"):
        store.add_facts(user_id, data.get("remember") if isinstance(data.get("remember"), list) else [])
    cover_updates = {}
    if isinstance(data.get("cover_updates"), dict):
        cover_updates.update(store.apply_cover_updates(user_id, data["cover_updates"]))
    cover_updates.update(regex_cov)
    prev_ck = _cover_key(store.load(user_id)["cover"])
    if cover_updates:
        store.apply_cover_updates(user_id, cover_updates)

    queued: list[str] = []
    moment_ids: list[str] = []
    if role == "client":
        sfiles = data.get("send_files")
        if sfiles is True:
            sfiles = ["zip"]
        if not isinstance(sfiles, list):
            sfiles = []
        paths = store.resolve_file_keys(user_id, [str(k) for k in sfiles])
        reply_text = str(data.get("reply") or "").strip()
        if reply_text or paths:
            r = store.enqueue_outbox(user_id, client_target, reply_text, paths, source="wechat_reply_client")
            if r.get("id"):
                queued.append(r["id"])
        b_report = str(data.get("boss_report") or "").strip()
        if money_report:
            mkey = "money_boss_report:" + hashlib.sha1(money_report.encode("utf-8")).hexdigest()[:16]
            if not store.get_notified(user_id, mkey, 3600):
                rb = store.enqueue_outbox(user_id, boss_target, f"【校园业务员资金核对】{money_report}", [], source="wechat_money_boss_report")
                if rb.get("ok") and not rb.get("deduped"):
                    store.mark_notified(user_id, mkey, time.time())
        elif b_report and len(b_report) >= 6 and not store.get_notified(user_id, "last_client_boss_report", 600):
            rb = store.enqueue_outbox(user_id, boss_target, f"【校园业务员汇报】客户{client_target}进展：{b_report}", [], source="wechat_boss_report")
            if rb.get("ok") and not rb.get("deduped"):
                store.mark_notified(user_id, "last_client_boss_report", time.time())
        new_ck = _cover_key(store.load(user_id)["cover"])
        is_rev = _is_client_revision_request(message) or data.get("run_deliverables") is True
        if is_rev:
            kick_generate(user_id, to_client=True, to_boss=True, revision=True, background=True)
        elif new_ck != prev_ck and not store.missing_cover_fields(user_id):
            stn = store.load(user_id)
            if new_ck != stn["deliverables"].get("cover_key"):
                kick_generate(user_id, to_client=True, to_boss=True, redeliver_cover=True, background=True)
    else:
        bfiles = data.get("send_files_to_boss")
        if not isinstance(bfiles, list):
            bfiles = []
        bpaths = store.resolve_file_keys(user_id, [str(k) for k in bfiles])
        reply_text = str(data.get("reply") or "").strip()
        if reply_text or bpaths:
            r = store.enqueue_outbox(user_id, boss_target, reply_text, bpaths, source="wechat_reply_boss")
            if r.get("id"):
                queued.append(r["id"])
        sc = data.get("send_client")
        if isinstance(sc, dict):
            stext = str(sc.get("text") or "").strip()
            skeys = sc.get("send_files") if isinstance(sc.get("send_files"), list) else []
            spaths = store.resolve_file_keys(user_id, [str(k) for k in skeys])
            if stext or spaths:
                r = store.enqueue_outbox(user_id, client_target, stext, spaths, source="boss_instruct_client")
                if r.get("id"):
                    queued.append(r["id"])
        if data.get("run_deliverables") is True:
            kick_generate(
                user_id,
                to_client=bool(data.get("deliver_client_after_gen")),
                to_boss=True,
                redeliver_cover=bool(cover_updates),
                background=True,
            )
        pm = data.get("post_moment")
        if isinstance(pm, dict):
            pm_vis = str(pm.get("visibility") or "public")
            rm = store.enqueue_moment(
                user_id, str(pm.get("text") or ""), None, pm_vis,
                [str(k) for k in pm["file_keys"]] if isinstance(pm.get("file_keys"), list) else None,
            )
            if rm.get("ok") and rm.get("id"):
                moment_ids.append(rm["id"])

    return {"queued": True, "reply": data.get("reply") or "", "queued_ids": queued, "role": role, "moment_ids": moment_ids}


async def chat_reply(user_id: int, message: str, llm: LlmFn) -> dict[str, Any]:
    """工作台/管理端同步对话：直接返回给提问者回复文本，并可执行文件生成或投递动作。"""
    st = store.load(user_id)
    client = st["config"]["client_contact"]
    boss = st["config"]["boss_contact"]
    brief = _state_brief(user_id)
    sys_prompt = pack_system_prompt()
    prompt = (
        "【场景】老板（或管理员同事）正在管理端/员工工作台直接和你「校园业务员」对话，你的回答会直接显示在对话窗口里（不是发微信给提问者本人）。\n"
        f"【实时业务状态】\n{brief}\n\n【最近与客户 {client} 的记录】\n{_format_history(user_id, client, [])}\n\n"
        f"【提问内容】{message}\n\n"
        "请只输出 JSON：{\"reply\": \"给提问者的口语化中文回答（简洁、有事实数字）\", "
        "\"file_keys_to_boss\": [\"需要微信发给老板泷的文件 key（老板要看文件且本人在微信另一头时才填），没有就 []\"], "
        "\"run_deliverables\": false（对方明确要求现在生成/重出资料才 true）, "
        "\"deliver_client\": false（对方明确要求做完发给客户变树才 true）, "
        "\"send_client_text\": \"老板明确要求你微信发给变树的话，没有就空字符串\", "
        "\"send_client_files\": []}\n"
        "注意：回答里如实说明文件是否已生成/已发微信（看实时文件清单和外发账本），不要虚构。"
    )
    try:
        raw = await llm(sys_prompt, prompt)
        data = extract_json(raw)
    except Exception as exc:  # noqa: BLE001 - 同步对话模型异常直接反馈调用方
        return {"ok": False, "reply": f"我这轮调用模型没成功：{str(exc)[:100]}", "files": []}

    reply = str(data.get("reply") or "").strip() or "收到。"
    files_for_boss = store.resolve_file_keys(user_id, data.get("file_keys_to_boss") if isinstance(data.get("file_keys_to_boss"), list) else [])
    if files_for_boss:
        store.enqueue_outbox(user_id, boss, f"【校园业务员】按老板要求发送文件：{reply[:80]}", files_for_boss, source="chat_files_boss")
    if str(data.get("send_client_text") or "").strip():
        st_client_files = store.resolve_file_keys(user_id, data.get("send_client_files") if isinstance(data.get("send_client_files"), list) else [])
        store.enqueue_outbox(user_id, client, str(data.get("send_client_text")).strip(), st_client_files, source="chat_instruct_client")
    if data.get("run_deliverables") is True:
        kick_generate(user_id, to_client=bool(data.get("deliver_client")), to_boss=True, background=True)
        reply = reply.rstrip("。") + "（已在后台开始生成，完成后我会把结果和文件发给你。）"
    return {"ok": True, "reply": reply, "files": files_for_boss}


async def proactive_tick(user_id: int, llm: LlmFn, force: bool = False) -> dict[str, Any]:
    """允许主动发的落地：交付已完成初稿、主动追问缺失封面信息、或按进度汇报。严格去重限频。"""
    st = store.load(user_id)
    if not st["config"].get("proactive_enabled") and not force:
        return {"ok": True, "action": "disabled"}
    if not force and store.get_notified(user_id, "last_proactive_tick", 60):
        return {"ok": True, "action": "throttled"}

    store.mark_notified(user_id, "last_proactive_tick", time.time())

    # 1. 已有完整交付物且尚未通知客户当前封面版本 -> 直接主动交付 + 向老板汇报（确定性规则，省 token 且零遗漏）
    cat = store.file_catalog(user_id)
    ck = _cover_key(st["cover"])
    if cat and store.get_notified(user_id, f"delivered:{ck}") != True:
        r = _initial_delivery(user_id)
        return {"ok": True, "action": "initial_delivery", "result": r}

    # 2. 模型决策是否还需要主动跟进（如客户一直没回封面信息追问一次、或老板需要知道新状况）
    hour = time.localtime().tm_hour
    if not force and (hour >= 23 or hour < 8):
        return {"ok": True, "action": "quiet_hours"}

    client = st["config"]["client_contact"]
    boss = st["config"]["boss_contact"]
    hist_client = _format_history(user_id, client, [])
    brief = _state_brief(user_id)
    sys_prompt = pack_system_prompt()
    prompt = (
        f"【主动跟进决策】你是「校园业务员」，现在评估要不要主动发微信（老板已明确允许你主动发消息和文件、不知道就直接问）。\n"
        f"【业务状态】\n{brief}\n\n【与客户 {client} 的近期记录】\n{hist_client}\n\n"
        "规则：\n"
        "- 同一问题不要在短时间内反复问；如果我方最后一条消息已经问了缺失信息且客户还没回复，默认再等等（除非老板要求催办）。\n"
        "- 如果还没有主动向客户确认过已接单并在按01题推进、且已有实质性进展或需要客户确认的信息，可以发一条简短的推进消息。\n"
        "- 只输出 JSON：{\"send_client\": {\"text\": \"...\", \"send_files\": []} 或 null, \"send_boss\": {\"text\": \"...\"} 或 null, \"reason\": \"一句话说明\"}。\n"
        "- 没事可做就都给 null（不要没话找话刷屏，不要给老板发无意义的‘一切正常’）。"
    )
    try:
        raw = await llm(sys_prompt, prompt)
        data = extract_json(raw)
    except Exception as exc:  # noqa: BLE001 - 主动跟进模型失败静默记录，不刷屏
        return {"ok": False, "error": str(exc)[:200]}

    sent = []
    sc = data.get("send_client")
    if isinstance(sc, dict):
        t = str(sc.get("text") or "").strip()
        keys = sc.get("send_files") if isinstance(sc.get("send_files"), list) else []
        paths = store.resolve_file_keys(user_id, [str(k) for k in keys])
        if t or paths:
            r = store.enqueue_outbox(user_id, client, t, paths, source="proactive_client")
            if r.get("ok") and not r.get("deduped"):
                sent.append(r["id"])
    sb = data.get("send_boss")
    if isinstance(sb, dict):
        t = str(sb.get("text") or "").strip()
        if t and not store.get_notified(user_id, "last_proactive_boss", 1800):
            r = store.enqueue_outbox(user_id, boss, t, [], source="proactive_boss")
            if r.get("ok") and not r.get("deduped"):
                store.mark_notified(user_id, "last_proactive_boss", time.time())
                sent.append(r["id"])
    return {"ok": True, "action": "llm_decision", "queued_ids": sent, "reason": data.get("reason")}
