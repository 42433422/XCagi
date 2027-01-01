"""References to original inputs and verified results in one authenticated chat revision."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from xcagi_core import MAX_UPLOADS, owned_uploads

from app.application.agent_orchestrator.run_models import AgentRun, RunContextScope
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest, validate_runtime_goal

REFERENCE_PREFIX = "conversation-upload:"
EVIDENCE_SOURCE = "conversation_uploads"
_MAX_SOURCE_RUNS = 16
_MAX_GROUP = 4

AttachmentViews = dict[str, Any] | list[dict[str, Any]]


@dataclass(frozen=True)
class ConversationUpload:
    origin: str
    name: str
    upload_id: str
    sha256: str

    @property
    def reference(self) -> str:
        return REFERENCE_PREFIX + canonical_digest([self.origin, self.upload_id, self.sha256])[:40]

    def descriptor(self) -> dict[str, str]:
        return {"name": self.name, "upload_id": self.reference, "source_run_id": self.origin}


def conversation_upload_scope(context: dict[str, Any]) -> RunContextScope | None:
    tenant = str(context.get("tenant_id") or "")
    session = context.get("session_id") or context.get("conversation_id")
    revision = context.get("_conversation_revision")
    if (
        not tenant.isdecimal()
        or not isinstance(session, str)
        or not session
        or type(revision) is not int
    ):
        return None
    if context.get("conversation_id") not in (None, "", session) or revision < 0:
        return None
    return RunContextScope(
        tenant, str(context.get("mod_id") or context.get("active_mod_id") or ""), session, revision
    )


def original_conversation_uploads(run: AgentRun) -> list[ConversationUpload]:
    if run.metadata.get("runtime_type") != "xiaox":
        return []
    try:
        digest = validate_runtime_goal(run)
        if digest != run.metadata.get("runtime_goal_digest"):
            return []
        attachments = run.metadata["runtime_goal_contract"]["request"]["attachments"]
    except (KeyError, TypeError, ValueError):
        return []
    return [
        ConversationUpload(run.run_id, name, upload_id, sha)
        for upload_id, sha, name in owned_uploads(attachments, False)
    ]


def conversation_upload_evidence(request: dict[str, Any]) -> dict[str, Any]:
    if request.get("attachments"):
        return {}
    return next(
        (
            item
            for item in request.get("context_evidence") or []
            if item.get("source") == EVIDENCE_SOURCE
        ),
        {},
    )


def recalled_conversation_uploads(request: dict[str, Any]) -> list[dict[str, str]]:
    entries = conversation_upload_evidence(request).get("entries", [])
    if not isinstance(entries, list) or not all(
        isinstance(item, dict)
        and all(isinstance(key, str) and isinstance(value, str) for key, value in item.items())
        for item in entries
    ):
        return []
    return entries


def conversation_upload_directory(run: AgentRun, context: dict[str, Any]) -> list[dict[str, str]]:
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.db.models.elt import EltUpload
    from app.db.session import get_db
    from app.infrastructure.tenant_scope import tenant_scope
    from app.utils.time import utc_now_naive

    scope = conversation_upload_scope(context)
    if scope is None or not run.user_id.isdecimal():
        return []
    tenant_id = int(scope.tenant_id)

    def live_uploads(db):
        return db.query(EltUpload.id, EltUpload.sha256).filter(
            EltUpload.owner_user_id == int(run.user_id),
            EltUpload.tenant_id == tenant_id,
            EltUpload.expires_at > utc_now_naive(),
        )

    # An empty owner index rules out all history. Recheck expiry after the scan.
    with tenant_scope(tenant_id), get_db() as db:
        if live_uploads(db).first() is None:
            return []
    originals = get_agent_run_repository().list_recent(
        user_id=run.user_id,
        runtime_scope=scope,
        matches=lambda earlier: earlier.created_at < run.created_at
        and bool((earlier.metadata.get("runtime_goal_contract") or {}).get("request", {}).get("attachments")),
        limit=_MAX_SOURCE_RUNS,
    )
    uploads: dict[str, ConversationUpload] = {}
    for earlier in sorted(originals, key=lambda item: (item.created_at, item.run_id), reverse=True):
        for ref in original_conversation_uploads(earlier):
            uploads.setdefault(ref.upload_id, ref)
    if not uploads:
        return []
    with tenant_scope(tenant_id), get_db() as db:
        available = dict(live_uploads(db).filter(EltUpload.id.in_(uploads)).all())
    return [ref.descriptor() for key, ref in uploads.items() if available.get(key) == ref.sha256][
        :MAX_UPLOADS
    ]


def _scoped_source(run: AgentRun, context: dict[str, Any], origin: str) -> AgentRun:
    from app.application.agent_orchestrator.run_lifecycle import continuation_conversation_error
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository

    scope = conversation_upload_scope(context)
    if scope is None or not scope.matches(run) or continuation_conversation_error(run, context):
        raise PermissionError("原会话已变化，无法继续读取附件")
    source = get_agent_run_repository().get(origin)
    if (
        source is not None
        and source.user_id == run.user_id
        and scope.matches(source)
        and source.created_at < run.created_at
    ):
        return source
    raise PermissionError("本轮没有该附件引用，请在原会话重新选择附件")


def _scoped_conversation_upload(
    run: AgentRun, context: dict[str, Any], entry: dict[str, str]
) -> ConversationUpload:
    source = _scoped_source(run, context, entry["source_run_id"])
    for upload in original_conversation_uploads(source):
        if upload.reference == entry["upload_id"]:
            return upload
    raise PermissionError("本轮没有该附件引用，请在原会话重新选择附件")


def _preceding_source(user_id: str, context: dict[str, Any]) -> tuple[str, str] | None:
    """Match the previous user message in this run's frozen SQL transcript."""
    from app.application.ai_chat.dialogue_memory import conversation_key
    from app.db.models import AIConversation, AIConversationSession
    from app.db.session import get_db
    from app.infrastructure.tenant_scope import tenant_scope

    scope = conversation_upload_scope(context)
    rows, ids = context.get("_chat_history_messages"), context.get("_chat_history_ids")
    if (
        scope is None
        or context.get("_chat_history_source") != "sql"
        or context.get("_chat_history_revision") != scope.revision
        or not isinstance(rows, list)
        or not isinstance(ids, list)
        or len(rows) != len(ids)
    ):
        return None
    prior_user_id = max(
        (
            row_id
            for item, row_id in zip(rows, ids, strict=True)
            if isinstance(item, dict) and item.get("role") == "user" and type(row_id) is int
        ),
        default=0,
    )
    key = conversation_key(context)
    prior = context.get("_chat_history_prior_summary") or {}
    cutoff = prior.get("covered_through_id") if isinstance(prior, dict) else None
    if not key or (prior_user_id < 1 and not (
        ids and ids[0] is None and type(cutoff) is int and cutoff > 0
        and prior.get("source") == "sql" and prior.get("revision") == scope.revision
    )):
        return None
    with tenant_scope(int(scope.tenant_id)), get_db() as db:
        row = (
            db.query(AIConversation.conversation_metadata)
            .join(
                AIConversationSession, AIConversationSession.session_id == AIConversation.session_id
            )
            .filter(
                AIConversation.id == prior_user_id if prior_user_id > 0 else AIConversation.id <= cutoff,
                AIConversationSession.public_session_id == scope.session_id,
                AIConversationSession.scope_tenant_id == scope.tenant_id,
                AIConversationSession.scope_mod_id == scope.mod_id,
                AIConversationSession.user_id == int(user_id),
                AIConversationSession.revision == scope.revision,
                AIConversationSession.deleted_at.is_(None),
                AIConversation.user_id == user_id,
                AIConversation.role == "user",
            )
            .order_by(AIConversation.id.desc())
            .first()
        )
    try:
        metadata = json.loads(row[0] or "{}") if row else {}
    except (TypeError, ValueError):
        return None
    if not isinstance(metadata, dict):
        return None
    binding, summary = (metadata.get(key) for key in ("business_harness", "summary"))
    if not isinstance(binding, dict) or not isinstance(summary, dict):
        return None
    origin, turn = binding.get("run_id"), binding.get("turn_id")
    if (
        isinstance(origin, str) and origin and isinstance(turn, str) and turn
        and turn != context.get("turn_id")
        and binding.get("recall_bound") is True
        and binding.get("conversation_key") == key
        and binding.get("conversation_id") == scope.session_id
        and origin == summary.get("run_id") and turn == summary.get("turn_id")
    ):
        return origin, turn
    return None


def _preceding_source_matches(run: AgentRun, source: AgentRun, context: dict[str, Any]) -> bool:
    return _preceding_source(run.user_id, context) == (
        source.run_id, (source.metadata.get("runtime_context") or {}).get("turn_id")
    )


def _previous_task(context: dict, *, through_reply=True):
    """Use the SQL-bound turn, never an ID from the model or the chat transcript."""
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.tools.mcp.input_grants import live_input_owner
    from app.infrastructure.xiaox.binding import XiaoxBindingStore

    scope = conversation_upload_scope(context)
    if not scope or scope.mod_id or context.get("employee_id") or not context.get("_chat_history_ids"):
        return None
    owner = live_input_owner(context)
    if owner is None:
        return None
    user = str(owner.local_user_id)
    identity = _preceding_source(user, context)
    if not identity:
        return None
    repository = get_agent_run_repository()
    source = repository.get(identity[0])
    if not source or source.user_id != user or not scope.matches(source):
        return None
    previous = source.metadata["runtime_context"]
    ledger = source.metadata.get("xiaox_runtime") or {}
    if (source.status not in {"completed", "failed", "blocked"}
            or source.metadata.get("runtime_type") != "xiaox" or previous.get("employee_id")
            or previous.get("turn_id") != identity[1] or ledger.get("coordinator_active")
            or ledger.get("close_reason") in {"cancelled", "revoked"}
            or previous.get("_actor_authorization") != context.get("_actor_authorization")
            or repository.latest_task_control(source.run_id) is not None):
        return None
    # A closed worker has revoked transport tokens. No token, grant or action
    # survives here; independently re-read the original child's signed result.
    XiaoxBindingStore._validate_goal(source, ledger)
    recent = list((ledger.get("calls") or {}).values())[-12:]
    if not recent and through_reply and source.status == "completed":
        return _cited_predecessor(source, previous)
    candidates = [call for call in recent if call.get("state") == "completed"
                  and call.get("generation") == ledger.get("generation") and call.get("child_run_id")]
    children = repository.get_many([c["child_run_id"] for c in candidates])
    return source, [c for c in candidates if _historical_step(children.get(c["child_run_id"]), source, c)]


def _cited_predecessor(reply, context):
    """Cross exactly one answer-only turn, only along accepted historical citations."""
    from app.domain.task_lifecycle.agent_runtime_contract import goal_answers, goal_report_coverage

    report = reply.metadata.get("runtime_goal_verification") or {}
    contract = reply.metadata["runtime_goal_contract"]
    frozen = (contract["request"].get("input_data") or {}).get("previous_task") or {}
    output = (reply.final_output.get("xiaox_result") or {}).get("output")
    if (not frozen or not output or report.get("accepted") is not True
            or not goal_report_coverage(contract, [], output, goal_answers(reply), report)["completed"]):
        return None
    cited = {
        cite["evidence_id"] for goal in (report.get("review") or {}).get("goals", [])
        if goal.get("kind") == "reply" and goal.get("status") == "satisfied"
        for cite in goal.get("read_citations") or []
    }
    original = _previous_task(context, through_reply=False) if cited else None
    if not original or original[0].run_id != frozen.get("source_run_id") or original[0].created_at >= reply.created_at:
        return None
    calls = [c for c in original[1] if c["child_run_id"] in cited and _public_data(c)]
    if {c["child_run_id"] for c in calls} == cited:
        return original[0], calls
    return None


def _historical_step(child, source, call):
    """Verify the original report against the unchanged SQL child, not a new tool schema."""
    receipt = call.get("receipt") or {}
    if (receipt.get("verified") is not True or receipt.get("success") is not True
            or receipt.get("reconciliation_required") is True):
        return False
    return matches_stored_step(child, source, call)


def matches_stored_step(child, source, call):
    """Check SQL identity and output binding after the caller checks the required receipt level."""
    from app.application.agent_orchestrator.run_audit_scope import contracted_child_identity
    from app.infrastructure.xiaox.receipts import _safe_output, _verified_step

    receipt = call.get("receipt") or {}
    if (not child or child.status != "completed" or child.run_id != receipt.get("run_id")
            or child.updated_at != receipt.get("child_updated_at") or len(child.steps) != 1
            or len(child.tool_calls) != 1):
        return False
    try:
        contracted_child_identity(source, child)
    except ValueError:
        return False
    record = child.tool_calls[0]
    return (
        (record.tool_id, record.action, record.params) == (call["tool_id"], call["action"], call["params"])
        and receipt.get("tool_calls") == [_safe_output(record.to_dict())]
        and _verified_step(child, child.steps[0], record)
    )


def _public_data(call):
    from app.application.tools.mcp.external_access import _observations, valid_public_observation

    if call.get("tool_id") not in {"external_mcp", "internet_search"}:
        return {}
    data = next(_observations([call], call["tool_id"], call["action"]), {})
    if data and call["action"] == "document":
        return data if valid_public_observation("document", call["params"], data) else {}
    if data and call["action"] == "read":
        from app.infrastructure.mcp.public import public_arguments

        query = call["params"].get("query")
        if data.get("read_id") and data["read_id"] != call["child_task_id"]:
            return {}
        expected = public_arguments(data, query) if data.get("read_id") else {"query": query}
        if (not query or not expected or data.get("arguments") != expected
                or data.get("query", query) != query):
            return {}
    return data


def _followup_excerpt(step: dict, data: dict, limit: int) -> None:
    """Refocus the verified snippets without treating provider order as authority."""
    from datetime import date

    from app.infrastructure.mcp.public import _excerpt
    from app.security.log_redaction import redact_log_text

    text = redact_log_text(data["content"])
    terms = tuple(dict.fromkeys((step.get("query") or "").casefold().split()))
    step["content"] = text
    if data.get("truncated") or len(text) > limit:
        step["truncated"] = True
    sources = step.get("sources") or []
    if len(text) <= limit and len(sources) <= 1:
        return
    # _trial_evidence joins title + body for up to four hits. A URL may
    # occur in several hits, while duplicate titles cannot identify a URL.
    titles = [s["title"] for s in sources if s.get("title") and s.get("url")]
    headings = [(m.start(), m[0]) for m in re.finditer(r"(?m)^[^\r\n]+", text) if m[0] in titles]
    if (not headings or headings[0][0] or len(headings) > 4
            or list(dict.fromkeys(label for _, label in headings)) != titles):
        if len(sources) > 1:
            step["source_ambiguous"] = True
        step["content"] = _excerpt(text, terms, limit)
        return

    def score(passage):
        # Table labels contribute context, not a freshness bonus.
        lines = passage.casefold().splitlines()
        stamp = re.search(r"(?m)^[#* \t]*(\d{4})[-/](\d{1,2})[-/](\d{1,2})\b", "\n".join(lines[:4]))
        try:
            published = date(*map(int, stamp.groups())) if stamp else None
        except ValueError:
            published = None
        header = next((lines[i - 1] for i, line in enumerate(lines)
                       if i and line.startswith("|") and re.fullmatch(r"[| :\-]+", line)), "")
        overlap = max(sum(term in line or term in lines[0] or term in header for term in terms) for line in lines)
        return overlap, published

    sections = []
    for i, (start, title) in enumerate(headings):
        end = headings[i + 1][0] if i + 1 < len(headings) else len(text)
        passage = text[start:end].rstrip()
        sections.append((*score(passage), title, passage))
    best = max(row[0] for row in sections)
    # An undated source cannot establish recency. Retain it alongside
    # equally relevant dated evidence, with ambiguity explicit to the model.
    latest = max((d for rank, d, _, _ in sections if rank == best and d), default=None)
    matches = [(title, passage) for rank, d, title, passage in sections if rank == best and d in (None, latest)]
    # After chronological selection, a topic-specific heading can
    # disambiguate multiple sections even when their bodies match equally.
    focused = [(title, passage) for title, passage in matches if any(t in title.casefold() for t in terms)]
    matches = focused or matches
    if len(matches) > 1 or not best:
        step["source_ambiguous"] = True
    if len(text) <= limit:
        return
    priority = [title for title, _ in matches]
    step["sources"] = sorted(sources, key=lambda s: s.get("title") not in priority)
    separator = "\n…\n"
    budget = (limit - (len(matches) - 1) * len(separator)) // len(matches)
    step["content"] = separator.join(_excerpt(passage, terms, budget) for _, passage in matches)


def previous_task_input(context: dict) -> dict:
    """A historical observation for the model, never a new task or admission."""
    from app.infrastructure.mcp.public import _valid_url
    from app.security.log_redaction import redact_log_text
    from app.utils.operational_errors import RECOVERABLE_ERRORS

    try:
        prior = _previous_task(context)
        if not prior:
            return {}
        source, calls = prior
        report = source.metadata.get("runtime_goal_verification") or {}
        goals = (report.get("review") or {}).get("goals") or []
        summary = {
            "source_run_id": source.run_id, "status": source.status,
            "failure_stage": source.metadata.get("runtime_failure_stage"),
            "unmet_goals": [{"id": g["goal_id"], "kind": g["kind"]} for g in goals if g["status"] != "satisfied"],
            "incomplete_steps": [
                {"tool_id": c["tool_id"], "action": c["action"], "state": c.get("state"),
                 "read_only": c.get("read_only") is True}
                for c in list(source.metadata["xiaox_runtime"].get("calls", {}).values())[-12:]
                if c.get("state") != "completed"
            ],
            "verified_steps": [],
        }
        for call in calls:
            step = {"tool_id": call["tool_id"], "action": call["action"], "child_run_id": call["child_run_id"],
                    "observed_at": call["receipt"].get("child_updated_at")}
            data = _public_data(call)
            if call["tool_id"] == "external_mcp" and call["action"] in {"read", "document"} and not data:
                continue
            if call["action"] in {"read", "probe"} and data:
                step.update({k: data[k] for k in ("documentation", "endpoint", "tool", "sources") if k in data})
                if call["action"] == "read":
                    step["query"] = call["params"]["query"]
                    _followup_excerpt(step, data, 2200)
                else:
                    step["tools"] = [t["name"] for t in data["tools"]]
            elif call["action"] == "discover" and data:
                step["services"] = data["services"][:3]
            elif call["action"] == "query" and data:
                step["sources"] = [{"url": s["url"], "title": redact_log_text(s.get("title") or "")[:140]}
                                   for s in data.get("sources", [])[:2] if _valid_url(s.get("url"))]
            elif call["action"] == "document" and data:
                step.update({k: data[k] for k in ("url", "file", "query", "tool") if k in data})
                _followup_excerpt(step, data, 1600)
            summary["verified_steps"].append(step)
        return {"previous_task": summary} if calls or summary["unmet_goals"] or summary["incomplete_steps"] else {}
    except (KeyError, TypeError, ValueError, *RECOVERABLE_ERRORS):
        return {}


def _public_research_only(run: AgentRun) -> bool:
    """Mixed business and research tasks cannot lend their original message."""
    request = run.metadata["runtime_goal_contract"]["request"]
    return (
        not request.get("attachments")
        and not set(request.get("input_data") or {}) - {"previous_task"}
        and all(
            call.get("read_only") is True and (
                call["tool_id"] in {"external_mcp", "internet_search"}
                or (call["tool_id"], call["action"]) == ("tasks", "query")
            )
            for call in run.metadata.get("xiaox_runtime", {}).get("calls", {}).values()
        )
    )


def _active_public_tool(call: dict, data: dict, params: dict) -> bool:
    from datetime import UTC, datetime

    from app.application.tools.mcp.external_access import valid_public_observation
    from app.application.tools.mcp.registry import _CACHE_TTL_SECONDS

    observed = datetime.fromisoformat(call["receipt"]["child_updated_at"])
    return bool(
        observed.tzinfo and 0 <= (datetime.now(UTC) - observed).total_seconds() <= _CACHE_TTL_SECONDS
        and valid_public_observation("probe", params, data)
        and any(t["name"] == params["tool"] for t in data["tools"])
    )


def linked_public_scope(run: AgentRun, params: dict) -> tuple[list[dict], str]:
    """Recheck the SQL turn. The message is for local term validation only."""
    frozen = (run.metadata.get("_xiaox_input_data") or {}).get("previous_task") or {}
    if not params.get("source_run_id") or frozen.get("source_run_id") != params["source_run_id"]:
        return [], ""
    prior = _previous_task(run.metadata["runtime_context"])
    if not prior:
        return [], ""
    source, calls = prior
    if (source.run_id != params["source_run_id"] or source.created_at >= run.created_at
            or source.user_id != run.user_id):
        return [], ""
    steps = {step["child_run_id"]: step for step in frozen.get("verified_steps", [])}
    target = params.get("documentation"), params.get("endpoint")
    selected = []
    previous = ""
    current_probe = None
    if "tool" in params:
        if not _public_research_only(source) or not _public_research_only(run):
            return [], ""
        # The latest handshake on this endpoint supersedes the previous tool list.
        runtime = run.metadata.get("xiaox_runtime", {})
        for call in reversed(runtime.get("calls", {}).values()):
            if call["action"] != "probe" or call.get("generation") != runtime["generation"]:
                continue
            data = _public_data(call)
            if (data.get("documentation"), data.get("endpoint")) == target:
                current_probe = _active_public_tool(call, data, params)
                if not current_probe:
                    return [], ""
                break
    for call in reversed(calls):
        step = steps.get(call["child_run_id"])
        if not step or (step["tool_id"], step["action"]) != (call["tool_id"], call["action"]):
            continue
        data = _public_data(call)
        if not data:
            continue
        action = call["action"]
        if "tool" not in params:
            # A published URL can be rechecked by probe. It never authorizes tools/call.
            if (
                action == "query" and any(s["url"] == target[0] for s in data["sources"])
                or action == "discover" and any(
                    s["documentation"] == target[0] and (not target[1] or s["endpoint"] == target[1])
                    for s in data["services"]
                )
            ):
                selected.append(call)
            continue
        if action not in {"probe", "read"} or any(
            (row.get("documentation"), row.get("endpoint")) != target for row in (data, step)
        ):
            continue
        if action == "read":
            if (step.get("query") == call["params"].get("query")
                    and step.get("tool") == data["tool"] == params["tool"]):
                selected.append(call)
        elif step.get("tools") == [t["name"] for t in data["tools"]]:
            if current_probe is None:
                current_probe = _active_public_tool(call, data, params)
                if current_probe:
                    selected.append(call)
            if current_probe:
                previous = source.message
    return list(reversed(selected)), previous


def linked_public_calls(run: AgentRun, params: dict) -> list[dict]:
    return linked_public_scope(run, params)[0]


def conversation_upload_context(
    run: AgentRun, context: dict[str, Any], entries: list[dict[str, str]]
) -> AttachmentViews | None:
    """Read all members of one exact, unambiguous original selection, or none."""
    from app.application.agent_orchestrator.attachment_inputs import (
        AttachmentInputError,
        resolve_attachment_inputs,
    )

    if not 1 <= len(entries) <= _MAX_GROUP:
        return None
    origins = {item["source_run_id"] for item in entries}
    if len(origins) != 1:
        return None
    try:
        source = _scoped_source(run, context, next(iter(origins)))
        uploads = original_conversation_uploads(source)
        if [upload.descriptor() for upload in uploads] != entries:
            return None
        if len(uploads) > 1 and not _preceding_source_matches(run, source, context):
            return None
        artifacts = resolve_attachment_inputs(
            {**context, "attachment_upload_ids": [upload.upload_id for upload in uploads]},
            inline_context=True,
        )
    except (AttachmentInputError, PermissionError):
        return None
    if len(artifacts) != len(uploads) or any(
        artifact["name"] != upload.name
        or artifact["metadata"]["sha256"] != upload.sha256
        or artifact["metadata"]["upload_id"] != upload.upload_id
        for upload, artifact in zip(uploads, artifacts, strict=True)
    ):
        return None
    views = [
        {**upload.descriptor(), "sha256": upload.sha256, **artifact["preview"]}
        for upload, artifact in zip(uploads, artifacts, strict=True)
    ]
    return views if len(views) > 1 else views[0]


def recalled_attachment_view(run: AgentRun, context: dict[str, Any]) -> AttachmentViews | None:
    """Only expose frozen source text while the entire original selection still validates."""
    request = (run.metadata.get("runtime_goal_contract") or {}).get("request") or {}
    evidence = conversation_upload_evidence(request)
    expected = evidence.get("verified_reads", evidence.get("verified_read"))
    if expected is None or validate_runtime_goal(run) != run.metadata.get("runtime_goal_digest"):
        return None
    observed = conversation_upload_context(run, context, evidence["entries"])
    return observed if observed == expected else None


def live_goal_file_evidence(
    run: AgentRun,
    context: dict[str, Any],
    contract: dict[str, Any],
    snapshot: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]] | None, set[str]]:
    """Apply the original live history fence to frozen goal file evidence."""
    from app.domain.task_lifecycle.goal_file_evidence import runtime_file_evidence

    evidence = runtime_file_evidence(contract, snapshot)
    stale: set[str] = set()
    if evidence is not None and (
        recalled := {
            key for key, source in evidence.items() if source["origin"] == EVIDENCE_SOURCE
        }
    ):
        verified = recalled_attachment_view(run, context)
        views = verified if isinstance(verified, list) else [verified] if verified else []
        stale = recalled - {view["upload_id"] for view in views}
        evidence = {key: source for key, source in evidence.items() if key not in stale}
    return evidence, stale


def require_current_upload_receipt(
    selected: Any, reference: ConversationUpload | None, context: dict[str, Any]
) -> None:
    """Recheck the persisted identity and expiry of an expressly confirmed upload."""
    from app.utils.time import utc_now_naive

    digest = (context.get("_clarification_workbook_digests") or {}).get(selected.id)
    if reference is None and digest is None:
        return
    if (
        (reference and (selected.id, selected.sha256) != (reference.upload_id, reference.sha256))
        or (digest is not None and digest != selected.sha256)
        or selected.expires_at is None
        or selected.expires_at.replace(tzinfo=None) <= utc_now_naive()
    ):
        raise PermissionError("原附件已过期或内容已变化，请重新上传原件")


def resolve_conversation_upload(value: str, context: dict[str, Any]) -> ConversationUpload | None:
    if not value.startswith(REFERENCE_PREFIX):
        return None
    from app.infrastructure.xiaox.receipts import action_parent

    parent = action_parent(context)
    if parent is None:
        raise PermissionError("该附件引用只在原会话中可用")
    _, binding, _ = parent
    request = binding.run.metadata["runtime_goal_contract"]["request"]
    for item in recalled_conversation_uploads(request):
        if item["upload_id"] == value:
            return _scoped_conversation_upload(binding.run, binding.context, item)
    raise PermissionError("本轮没有该附件引用，请在原会话重新选择附件")
