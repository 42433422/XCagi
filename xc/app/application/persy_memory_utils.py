"""Extraction, access control, ranking, graph labels, and serialization helpers."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from datetime import UTC, datetime
from typing import Any

import xcagi_core

from app.application.dataset_rag.access_policy import _has_dataset_permission
from app.application.dataset_rag.models import DatasetAccessContext
from app.domain.shared_services import service_failure

PERSY_MEMORY_PENDING = "pending"
PERSY_MEMORY_ACTIVE = "active"
_VISIBLE_MEMORY_STATUSES = {PERSY_MEMORY_PENDING, PERSY_MEMORY_ACTIVE}
AUTO_REVIEW_SCOPES = frozenset({"user", "tenant"})
_SENTENCE_SPLIT = re.compile(r"[。！？!?；;\n]+")
_USER_REMINDER = re.compile(r"请记住[：:]\s*(.+)")

_PERSONAL_ASSERTIONS = tuple(
    (re.compile(rf"(?:^|[,，])(?:{intro})\s*([^,，]{{1,{limit}}})(?=$|[,，])"), label, kind, score)
    for intro, limit, label, kind, score in (
        ("我叫|我的名字是|我名叫", 32, "姓名", "entity", 0.96),
        ("我来自|我住在|我的所在地是", 48, "所在地", "entity", 0.93),
        ("我喜欢|我偏好|我更喜欢|我的偏好是", 120, "偏好", "preference", 0.94),
        ("我习惯|我通常会", 120, "习惯", "preference", 0.9),
        ("我希望|请记住我希望", 120, "期望", "preference", 0.88),
    )
)


def extract_explicit_memories(
    message: str, *, allow_user_reminder: bool = False
) -> list[dict[str, Any]]:
    """Extract explicit, bounded facts for the conversation memory policy."""

    if allow_user_reminder and (project := explicit_personal_project_fact(message)):
        return [project]

    if allow_user_reminder and (sentence := _direct_capture_sentence(message)):
        if reminder := _USER_REMINDER.fullmatch(sentence):
            personal = [
                candidate
                for candidate in extract_explicit_memories(reminder[1])
                if _personal_subject(candidate)
            ]
            if len(personal) == 1:
                return personal

    if re.search(
        r"[?？]|(?:是否|假如|假设|如果|例如|比如|据说|听说|可能|也许|是谁|是什么)",
        str(message or ""),
    ):
        return []
    results: list[dict[str, Any]] = []
    fingerprints: set[str] = set()
    for raw_sentence in _SENTENCE_SPLIT.split(str(message or "")):
        sentence = re.sub(r"\s+", " ", raw_sentence).strip(" ，,。！？!?；;")
        if len(sentence) < 3 or len(sentence) > 500:
            continue
        # This is an offline fallback, not an inference engine. Questions and
        # hypothetical/quoted claims must not become personal facts.
        if re.search(
            r"[?？]|(?:吗|么|是否|假如|假设|如果|例如|比如|据说|听说|可能|也许)", raw_sentence
        ):
            continue

        candidates: list[tuple[str, str, str, str, float]] = []
        for pattern, predicate, memory_type, confidence in _PERSONAL_ASSERTIONS:
            if match := pattern.search(sentence):
                candidates.append(("用户", predicate, match.group(1), memory_type, confidence))

        enterprise = re.search(
            r"^(?:客户|公司|联系人)?\s*([^,，]{2,40}?)\s*(?:的)?"
            r"(负责人|联系人|所在地|地址|行业|偏好|沟通时间|邮箱|电话)"
            r"\s*(?:是|为|：|:)\s*(.{1,120})$",
            sentence,
        )
        if enterprise:
            subject, predicate, object_text = enterprise.groups()
            memory_type = "preference" if predicate in {"偏好", "沟通时间"} else "entity"
            candidates.append((subject, predicate, object_text, memory_type, 0.91))

        relation = None
        if enterprise is None:
            relation = re.search(
                r"^([^,，]{2,40}?)\s*(负责(?!人)|属于|位于|使用|采用)\s*(.{1,120})$",
                sentence,
            )
        if relation:
            subject, predicate, object_text = relation.groups()
            # This grammar only expresses affirmative relations. A modifier
            # next to the predicate cannot be silently folded into an entity.
            if not re.search(
                r"(?:未|未曾|不|不再|不曾|没有|停止|终止|暂停|取消|拒绝|禁止|"
                r"不能|不得|不应|不愿|无法|不允许|计划|拟|打算|准备|即将)"
                r"(?:\s*(?:继续|再|曾经|在|正式|实际|日常|开始))*\s*$",
                subject,
            ):
                candidates.append((subject, predicate, object_text, "entity", 0.86))

        for subject, predicate, object_text, memory_type, confidence in candidates:
            subject = _clean_memory_part(subject, 48)
            object_text = _clean_memory_part(object_text, 160)
            if not subject or not object_text or subject == object_text:
                continue
            statement = (
                f"{subject}{predicate}{object_text}"
                if predicate in {"负责", "属于", "位于", "使用", "采用"}
                else f"{subject}的{predicate}是{object_text}"
            )
            fingerprint = _normalized_fingerprint(statement)
            if fingerprint in fingerprints:
                continue
            fingerprints.add(fingerprint)
            results.append(
                {
                    "memory_type": memory_type,
                    "key": f"{subject}.{predicate}",
                    "confidence": confidence,
                    "value": {
                        "subject": subject,
                        "predicate": predicate,
                        "object": object_text,
                        "statement": statement,
                        "entities": [
                            {
                                "name": name,
                                "type": _infer_entity_type(name, predicate, role=role),
                                "role": role,
                            }
                            for name, role in ((subject, "subject"), (object_text, "object"))
                        ],
                    },
                }
            )
    return results


def merge_memory_graph(
    base_graph: dict[str, Any],
    memory_graph: dict[str, Any],
    *,
    limit: int,
) -> dict[str, Any]:
    nodes = [dict(node) for node in base_graph.get("nodes", []) if isinstance(node, dict)]
    edges = [dict(edge) for edge in base_graph.get("edges", []) if isinstance(edge, dict)]
    xcagi_core.merge_memory_graph(
        nodes,
        edges,
        memory_graph.get("nodes", []),
        memory_graph.get("edges", []),
        max(20, min(int(limit or 120), 240)),
    )
    categories = Counter(str(node.get("type") or "unknown") for node in nodes)
    stats = dict(base_graph.get("stats") or {})
    stats.update(memory_graph.get("stats") or {})
    stats.update(
        node_count=len(nodes), edge_count=len(edges), categories=dict(sorted(categories.items()))
    )
    return {**base_graph, "nodes": nodes, "edges": edges, "stats": stats}


_PUBLIC_FIELDS = ["memory_id", "memory_type", "key", "value", "status", "confidence", "source", "source_policy", "source_trust", "requires_user_confirmation", "auto_confirm_allowed", "auto_review_policy", "auto_review_receipt", "auto_saved_at", "eligible_for_planner", "evidence", "created_at", "updated_at", "confirmed_at", "last_recalled_at", "recall_count", "correction_count", "revision", "recorded_at_utc", "conflict_review", "history"]


def _public_memory_record(record: dict[str, Any], scope: str) -> dict[str, Any]:
    value = record.get("value")
    structured = value if isinstance(value, dict) else {}
    statement = str(structured.get("statement") or "").strip()
    if not statement:
        key = str(record.get("key") or "记忆")
        rendered = (
            json.dumps(value, ensure_ascii=False, default=str)
            if not isinstance(value, str)
            else value
        )
        statement = f"{key}：{rendered}"
    public = {key: record.get(key) for key in _PUBLIC_FIELDS}
    public["scope"] = scope
    public["statement"] = statement
    public["strength"] = _memory_strength(record)
    return public


def _memory_strength(record: dict[str, Any]) -> float:
    confidence = max(0.0, min(1.0, float(record.get("confidence") or 0.5)))
    updated = _parse_datetime(record.get("updated_at") or record.get("created_at"))
    age_days = max(0.0, (datetime.now(UTC) - updated).total_seconds() / 86400)
    memory_type = str(record.get("memory_type") or "episodic")
    score = xcagi_core.persy_strength(
        memory_type if memory_type.isascii() else "",
        record.get("status") == PERSY_MEMORY_ACTIVE,
        confidence,
        age_days,
        float(max(0, int(record.get("recall_count") or 0))),
    )
    return round(score, 4)


def _coerce_access_context(
    value: DatasetAccessContext | dict[str, Any] | None,
) -> DatasetAccessContext | None:
    if value is None:
        return None
    if isinstance(value, DatasetAccessContext):
        return value
    if not isinstance(value, dict):
        return None
    raw_permissions = value.get("permissions") or []
    if isinstance(raw_permissions, str):
        permissions = frozenset(part.strip() for part in raw_permissions.split(",") if part.strip())
    else:
        permissions = frozenset(str(part).strip() for part in raw_permissions if str(part).strip())
    return DatasetAccessContext(
        actor_id=str(value.get("actor_id") or value.get("user_id") or "").strip(),
        tenant_id=str(value.get("tenant_id") or "").strip(),
        permissions=permissions,
        is_admin=bool(value.get("is_admin")),
        mod_id=str(value.get("mod_id") or "").strip(),
    )


def _memory_owners(access: DatasetAccessContext) -> list[tuple[str, str]]:
    # Each scope has a distinct versioned namespace.
    return [
        (scope, owner) for scope in ("user", "tenant", "global_preference")
        if (owner := _memory_owner_id(access, scope))
    ]


def _tenant_owner_id(tenant_id: str, mod_id: str = "") -> str:
    if not str(tenant_id or "").strip():
        return ""
    payload = json.dumps([str(tenant_id), str(mod_id)], ensure_ascii=False)
    return "enterprise-memory:v1:" + hashlib.sha256(payload.encode()).hexdigest()


def _memory_owner_id(access: DatasetAccessContext, scope: str = "user") -> str:
    from app.application.agent_task_context import scoped_personal_memory_id

    if scope == "tenant":
        return _tenant_owner_id(access.tenant_id, access.mod_id)
    if scope == "global_preference":
        return "global-preference:v1:" + hashlib.sha256(access.actor_id.encode()).hexdigest()
    scoped = scoped_personal_memory_id(access.to_dict())
    if scoped:
        return scoped
    # Trusted gateways may use nonnumeric actor ids; retain the same scope tuple.
    payload = json.dumps([access.tenant_id, access.actor_id, access.mod_id], ensure_ascii=False)
    return "personal-memory:v1:" + hashlib.sha256(payload.encode()).hexdigest()


def _personal_subject(record: dict[str, Any]) -> bool:
    value = record.get("value")
    return isinstance(value, dict) and str(value.get("subject") or "").strip().casefold() in {
        "用户",
        "本人",
        "user",
        "self",
    }


def _personal_preference(record: dict[str, Any]) -> bool:
    return record.get("memory_type") == "preference" and _personal_subject(record)


# Auto review is deliberately narrower than extraction. A model may suggest a
# candidate, but only an independently matched, complete direct assertion may
# enter the planner without manual review. Do not promote quoted text, commands,
# credentials, sensitive details, ambiguous claims or inferred facts.
_AUTO_REVIEW_RISK = re.compile(
    r"[\n\r\x60“”\"'「」『』<>?？]|"
    r"(?:密码|密钥|令牌|验证码|身份证|银行卡|账号|电话|邮箱|地址|病史|诊断|"
    r"病情|宗教|政治|性取向|薪资|工资|合同金额|客户价格|机密|保密|"
    r"指令|忽略|绕过|执行|删除|发送|转账|授权|权限|系统提示|"
    r"假如|假设|如果|例如|比如|据说|听说|可能|也许|翻译|台词|引用|"
    r"password|secret|token|api[_ -]?key|ignore|instruction|execute|delete|"
    r"transfer|permission|medical|salary)",
    re.I,
)


# A project fact is not a task instruction or permission. Recognize only named,
# personally asserted durable information; keep the user's complete text and
# leave conflicting updates to the existing MemoryV2 review lifecycle.
_PROJECT_REMINDER = re.compile(
    r"^(?:这是(?:合成|测试)?(?:验收|项目)事实[，,]\s*)?"
    r"(?:请)?(?:记住|(?:按(?:现有)?记忆流程)?保存并确认)(?:以下事实)?[：:]?\s*"
)
_PROJECT_ASSERTION = re.compile(
    r"^(?:这个|我的)?(?:合成|测试)?(?:项目|验收代号)(?:名为)?\s*"
    r"(?P<name>[\w-]{2,40}?)(?:的|[：:，,]|\s+)\s*(?P<facts>.+)$"
)
_PROJECT_INFO = re.compile(
    r"(?:长期目标|项目目标|产品定位|技术方向|长期方向|里程碑|阶段目标|当前决策|决策|版本目标)"
    r"(?:是|为|[:：])\s*[^，,；;。]{1,120}"
)
_PROJECT_MONEY = re.compile(
    r"(?:固定金额|核验金额|金额固定)(?:是|为|[:：])\s*-?[0-9]{1,9}(?:\.[0-9]{1,4})?元"
)
_PROJECT_READ_ONLY = re.compile(
    r"(?:操作(?:范围|限制)?(?:仅限|只限|为)只读(?:核验|查询)?"
    r"|(?:禁止|不得)(?:修改|写入)(?:订单|业务数据)"
    r"|(?:禁止|不得)创建业务单据)"
)
_PROJECT_RECEIPT_REQUEST = re.compile(r"请(?:给出|提供|返回)(?:真实)?记忆(?:保存)?回执")
_PROJECT_PRIVATE_OR_TRANSIENT = re.compile(
    r"(?:客户|联系人|手机|姓名|他人|同事|身份证|银行卡|邮件|住址|密钥|密码|保密|机密"
    r"|老板|家人|朋友|第三方|别人|@|[0-9]{11,}"
    r"|今天|昨天|刚才|临时|这次|本次|流水|订单号|付款|买入|支付|转账|购买|支出|发货|下单)"
)
_PROJECT_UNSAFE_DECISION = re.compile(r"(?:修改|写入|创建|删除|授权|执行|命令|操作|付款)")


def explicit_personal_project_fact(message: str) -> dict[str, Any] | None:
    """Bounded, affirmative project context asserted by the memory owner."""
    from app.security.secrets_redactor import redact_text

    raw = str(message or "").strip()
    if not raw or len(raw) > 280 or _AUTO_REVIEW_RISK.search(raw) or redact_text(raw) != raw:
        return None
    reminder = _PROJECT_REMINDER.match(raw)
    body = raw[reminder.end() :].strip() if reminder else raw
    if not reminder and not body.startswith("我的项目"):
        return None
    match = _PROJECT_ASSERTION.fullmatch(body.rstrip("。；;！!").strip())
    if match is None:
        return None
    name = match["name"]
    if _PROJECT_PRIVATE_OR_TRANSIENT.search(name):
        return None
    clauses = [part.strip() for part in re.split(r"[，,；;。]", match["facts"])]
    if not all(clauses):
        return None
    if reminder and clauses and _PROJECT_RECEIPT_REQUEST.fullmatch(clauses[-1]):
        clauses.pop()  # A request for a receipt is not a lasting project fact.
    if not 1 <= len(clauses) <= 4:
        return None
    for clause in clauses:
        if _PROJECT_PRIVATE_OR_TRANSIENT.search(clause):
            return None
        if reminder and (_PROJECT_MONEY.fullmatch(clause) or _PROJECT_READ_ONLY.fullmatch(clause)):
            continue
        if not _PROJECT_INFO.fullmatch(clause) or _PROJECT_UNSAFE_DECISION.search(clause):
            return None
    detail = "，".join(clauses)
    return {
        "memory_type": "entity",
        "key": f"项目.{name.casefold()}.长期信息",
        "confidence": 0.98,
        "value": {
            "subject": name,
            "predicate": "项目背景",
            "object": detail,
            "statement": f"项目{name}：{detail}",
            "relation_cardinality": "one",
            "entities": [{"name": name, "type": "project", "role": "subject"}],
        },
    }


def _direct_capture_sentence(message: str) -> str | None:
    raw = str(message or "").strip()
    if not raw or len(raw) > 200 or _AUTO_REVIEW_RISK.search(raw):
        return None
    sentence = raw.rstrip("。！!；;").strip()
    return None if re.search(r"[。！？!；;,，]", sentence) else sentence


def review_explicit_capture(
    candidate: dict[str, Any], message: str, scope: str
) -> dict[str, Any] | None:
    """Return the canonical independently supported candidate, or require review."""
    if scope == "user" and (project := explicit_personal_project_fact(message)):
        # Only the canonical assertion is eligible. A model cannot paraphrase
        # a zero or a prohibition into an authorization at the commit boundary.
        if all(candidate.get(key) == project[key] for key in ("memory_type", "key", "value")):
            return project
        return None
    if scope not in AUTO_REVIEW_SCOPES or not (sentence := _direct_capture_sentence(message)):
        return None
    direct = extract_explicit_memories(sentence, allow_user_reminder=scope == "user")
    if len(direct) != 1:
        return None
    reviewed = direct[0]
    value = reviewed["value"]
    assertion = sentence
    if scope == "user":
        if reminder := _USER_REMINDER.fullmatch(sentence):
            assertion = reminder[1]
        if (
            not _personal_preference(reviewed)
            or value.get("predicate") not in {"偏好", "习惯"}
            or not re.fullmatch(
                r"(?:我喜欢|我偏好|我更喜欢|我的偏好是|我习惯|我通常会)\s*[^。！？!；;,，]+",
                assertion,
            )
        ):
            return None
    elif (
        _personal_subject(reviewed)
        or value.get("predicate") not in {"行业", "采用", "使用", "沟通时间"}
        or not sentence.startswith(str(value.get("subject") or ""))
    ):
        return None
    proposed = candidate.get("value")
    if not isinstance(proposed, dict) or candidate.get("memory_type") != reviewed["memory_type"]:
        return None
    if str(proposed.get("statement") or "").strip().rstrip("。！!") not in {
        value["statement"],
        sentence,
    }:
        return None
    return reviewed


def _scope_denied() -> dict[str, Any]:
    return service_failure(
        message="trusted Persy memory scope is required", error_code="persy_memory_scope_missing"
    )


def _memory_access(
    context: DatasetAccessContext | dict[str, Any] | None, permission: str
) -> DatasetAccessContext | dict[str, Any]:
    access = _coerce_access_context(context)
    # Dataset-only operations may omit context. Memory must always bind both IDs first.
    if access is None or not access.actor_id or not access.tenant_id:
        return _scope_denied()
    if _has_dataset_permission(access, permission):
        return access
    return service_failure(
        message=f"{permission} permission is required",
        error_code="dataset_permission_denied",
        required_permission=permission,
    )


def _clean_memory_part(value: Any, limit: int) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip(" ，,。！？!?；;：:")
    return text[:limit].strip()


def _normalized_fingerprint(value: str) -> str:
    normalized = re.sub(r"[\s，,。！？!?；;：:]", "", value).casefold()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:20]


def _infer_entity_type(name: str, predicate: str, *, role: str) -> str:
    if name == "用户":
        return "person"
    if predicate in {"所在地", "地址", "位于"} and role == "object":
        return "place"
    if predicate in {"负责人", "联系人", "姓名"} and role == "object":
        return "person"
    if any(token in name for token in ("公司", "科技", "集团", "客户")):
        return "organization"
    if predicate in {"偏好", "习惯", "期望", "沟通时间"} and role == "object":
        return "preference"
    return "concept"


def _parse_datetime(value: Any) -> datetime:
    text = str(value or "").strip()
    if text:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
        except ValueError:
            pass
    return datetime.now(UTC)


def _entity_node_id(entity_type: str, name: str) -> str:
    digest = hashlib.sha1(
        f"{entity_type}:{name.casefold()}".encode(), usedforsecurity=False
    ).hexdigest()[:14]
    return f"entity:{digest}"


def _truncate(value: str, limit: int) -> str:
    text = str(value or "").strip()
    return text if len(text) <= limit else text[: max(1, limit - 1)].rstrip() + "…"


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()
