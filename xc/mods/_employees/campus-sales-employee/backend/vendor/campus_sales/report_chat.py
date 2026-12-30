"""Scoped campus management chat, delegated to original business helpers."""
from __future__ import annotations

from typing import Any

async def chat_reply(user_id: int, message: str, llm: brain.LlmFn, *, parent_receipt: bool = False) -> dict[str, Any]:
    """工作台/管理端同步对话：直接返回给提问者回复文本，并可执行文件生成或投递动作。"""
    from . import brain, store

    st = store.load(user_id)
    client = st["config"]["client_contact"]
    boss = st["config"]["boss_contact"]
    brief = brain._state_brief(user_id)
    sys_prompt = brain.pack_system_prompt()
    prompt = (
        "【场景】老板（或管理员同事）正在管理端/员工工作台直接和你「校园业务员」对话，你的回答会直接显示在对话窗口里（不是发微信给提问者本人）。\n"
        f"【实时业务状态】\n{brief}\n\n【最近与客户 {client} 的记录】\n{brain._format_history(user_id, client, [])}\n\n"
        f"【提问内容】{message}\n\n"
        "请只输出 JSON：{\"reply\": \"给提问者的口语化中文回答（简洁、有事实数字）\", "
        "\"file_keys_to_boss\": [\"交小X回报老板的文件 key（老板要看文件时才填，不直接微信发送），没有就 []\"], "
        "\"run_deliverables\": false（对方明确要求现在生成/重出资料才 true）, "
        "\"deliver_client\": false（对方明确要求做完发给客户变树才 true）, "
        "\"send_client_text\": \"老板明确要求你微信发给变树的话，没有就空字符串\", "
        "\"send_client_files\": []}\n"
        "注意：老板微信由小X统一回报，文件保留待小X处理不等于发出。回答里如实说明文件是否已生成、客户是否实际外发，不要虚构。"
    )
    try:
        raw = await llm(sys_prompt, prompt)
        data = brain.extract_json(raw)
    except Exception as exc:  # noqa: BLE001 - 同步对话模型异常直接反馈调用方
        return {"ok": False, "reply": f"我这轮调用模型没成功：{str(exc)[:100]}", "files": []}

    reply = str(data.get("reply") or "").strip() or "收到。"
    files_for_boss = store.resolve_file_keys(user_id, data.get("file_keys_to_boss") if isinstance(data.get("file_keys_to_boss"), list) else [])
    if files_for_boss and not parent_receipt:
        store.enqueue_outbox(user_id, boss, f"【校园业务员】按老板要求发送文件：{reply[:80]}", files_for_boss, source="chat_files_boss")
    if parent_receipt and str(client).strip() == str(boss).strip() and str(data.get("send_client_text") or "").strip():
        return {"ok": False, "reply": "客户与老板联系人冲突，未外发。", "files": [], "boss_notified": False}
    client_queue = None
    if str(data.get("send_client_text") or "").strip():
        st_client_files = store.resolve_file_keys(user_id, data.get("send_client_files") if isinstance(data.get("send_client_files"), list) else [])
        client_queue = store.enqueue_outbox(user_id, client, str(data.get("send_client_text")).strip(), st_client_files, source="chat_instruct_client", require_client=True)
        if not client_queue.get("ok"):
            return {"ok": False, "reply": "客户目标已变化或入队被拒绝，未外发。", "files": files_for_boss, "client_queue": client_queue, "boss_notified": False}
    if parent_receipt:
        result = brain.generate_parent_receipt(user_id, to_client=bool(data.get("deliver_client"))) if data.get("run_deliverables") is True else None
        return {"ok": result is None or bool(result["ok"]), "reply": reply, "files": files_for_boss, "generation_receipt": result, "client_queue": client_queue, "boss_notified": False}
    if data.get("run_deliverables") is True:
        brain.kick_generate(user_id, to_client=bool(data.get("deliver_client")), to_boss=True, background=True)
        reply = reply.rstrip("。") + "（已在后台开始生成，完成后把回报与文件留待小X处理，未直接微信发送。）"
    return {"ok": True, "reply": reply, "files": files_for_boss}
