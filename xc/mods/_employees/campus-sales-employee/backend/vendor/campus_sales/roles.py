"""岗位 A—E 成员解析与客户修订意图判断（纯函数，无外部依赖）。"""
import re


def parse_role_members(text: str) -> dict[str, str]:
    s = str(text or "")
    seq = []
    m = re.search(r"组长\s*(?:是|为)?\s*[：:]?\s*([一-龥]{2,4})", s)
    if m:
        seq.append(m.group(1))
    tail = re.split(r"[；;]", s, 1)[1] if re.search(r"[；;]", s) else s
    tail = re.sub(r"(其他)?成员|小组|名单|组长|是|为|[：:]", " ", tail)
    for t in re.split(r"[、，,;；\s/]+", tail):
        t = t.strip()
        if re.fullmatch(r"[一-龥]{2,4}", t) and t not in seq:
            seq.append(t)
    return {c: n for c, n in zip("ABCDE", seq)}


def is_client_revision_request(msg: str) -> bool:
    t = str(msg or "")
    if any(k in t for k in ("替换", "改成", "改为", "修改", "重出", "重做", "重新生成", "另外做", "补一份", "原始资料", "CAD", "cad")):
        return True
    return ("分工" in t or "清单" in t) and any(v in t for v in ("做", "改", "给", "生成", "出", "表"))
