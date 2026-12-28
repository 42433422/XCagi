"""Parse explicit confirmation separately from candidate resolution."""

from app.domain.context.workflow_control_words import CANCEL_WORDS, CONFIRM_WORDS

_PLAN_CONFIRM_PREFIXES = ("确认", "确定", "同意", "可以", "好的", "执行", "继续", "是", "对")
_PLAN_CANCEL_PREFIXES = ("取消", "不要", "不用", "别", "停止", "算了", "否")


def plan_confirmation_decision(text: str) -> bool | None:
    """解析计划级确认答复；返回 None 表示既不是确认也不是取消。"""
    normalized = str(text or "").strip().lower().rstrip("。.!！,，")
    if not normalized:
        return None
    if normalized in CANCEL_WORDS or normalized.startswith(_PLAN_CANCEL_PREFIXES):
        return False
    if normalized in CONFIRM_WORDS or all(
        part.strip() in _PLAN_CONFIRM_PREFIXES for part in normalized.replace("，", ",").split(",")
    ):
        return True
    return None
