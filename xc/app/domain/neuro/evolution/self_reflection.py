"""自我反思——允许改配置与策略，禁止运行时改代码架构。

反思环：critique → patch proposal → shadow → canary → promote
可反思对象白名单：路由策略、技能描述、槽位 schema、阈值、prompt 模板、注意力权重。
禁止：处理器拓扑、权限边界、支付/库存副作用代码。
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from xcagi_core import REFLECT_DENYLIST, REFLECT_WHITELIST, REFLECTION_STAGES, reflection_transition

from app.utils.operational_errors import RECOVERABLE_ERRORS
from app.utils.process_lock import exclusive_file_lock
from app.utils.time import utc_now_iso as _utc_now

logger = logging.getLogger(__name__)


@dataclass
class ReflectionPatch:
    patch_id: str
    target: str
    critique: str
    proposal: dict[str, Any]
    stage: str = "proposed"
    evidence: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""
    policy_write_state: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "patch_id": self.patch_id,
            "target": self.target,
            "critique": self.critique,
            "proposal": dict(self.proposal),
            "stage": self.stage,
            "evidence": dict(self.evidence),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "policy_write_state": self.policy_write_state,
            "whitelisted": self.target in REFLECT_WHITELIST,
            "denied": self.target in REFLECT_DENYLIST,
        }



def _ledger_path() -> Path:
    override = (os.environ.get("XCAGI_REFLECTION_LEDGER") or "").strip()
    if override:
        return Path(override)
    from app.neuro_bus.routing.policy_paths import writable_policies_dir

    # Unlike a policy seed, personal execution history must never fall back to an app bundle.
    return writable_policies_dir() / "reflection_ledger.jsonl"


def is_reflectable(target: str) -> bool:
    t = str(target or "").strip()
    return t not in REFLECT_DENYLIST and t in REFLECT_WHITELIST


class SelfReflectionEngine:
    """白名单自我反思引擎。"""

    def critique_and_propose(
        self,
        *,
        target: str,
        critique: str,
        proposal: dict[str, Any] | None = None,
        evidence: dict[str, Any] | None = None,
    ) -> ReflectionPatch:
        return self._propose(
            patch_id=uuid.uuid4().hex[:12],
            target=target,
            critique=critique,
            proposal=proposal,
            evidence=evidence,
        )

    def propose_selection_once(
        self, *, candidate_id: str, proposal: dict[str, Any], evidence: dict[str, Any]
    ) -> ReflectionPatch:
        """Persist one original selection observation; this grants no promotion."""
        if (
            len(candidate_id) != 64
            or any(c not in "0123456789abcdef" for c in candidate_id)
            or proposal.get("candidate_id") != candidate_id
        ):
            raise ValueError("invalid selection observation identity")
        patch_id = "selection-" + candidate_id
        ledger = _ledger_path()
        with exclusive_file_lock(ledger.with_name(ledger.name + ".lock"), blocking=True):
            existing = self.get_patch(patch_id, strict=True)
            if existing is not None:
                if (
                    existing.target != "soft_constraints"
                    or existing.proposal != proposal
                    or any(existing.evidence.get(k) != v for k, v in evidence.items())
                ):
                    raise ValueError("selection observation receipt changed")
                return existing
            return self._propose(
                patch_id=patch_id,
                target="soft_constraints",
                critique="原 SQL 候选选优结果待独立留出、影子和灰度复验；没有发布授权",
                proposal=proposal,
                evidence=evidence,
            )

    def _propose(
        self,
        *,
        patch_id: str,
        target: str,
        critique: str,
        proposal: dict[str, Any] | None,
        evidence: dict[str, Any] | None,
    ) -> ReflectionPatch:
        now = _utc_now()
        target_key = str(target or "").strip()
        allowed = is_reflectable(target_key)
        if not allowed:
            proposal = {
                "action": "rfc_only",
                "reason": "target_not_whitelisted",
                "human_gate": True,
                **(proposal or {}),
            }
        patch = ReflectionPatch(
            patch_id=patch_id,
            target=target_key,
            critique=str(critique or "")[:500],
            proposal=dict(proposal or {}),
            stage="proposed" if allowed else "rejected",
            evidence=dict(evidence or {}),
            created_at=now,
            updated_at=now,
        )
        self._append(patch)
        return patch

    def advance(
        self,
        patch_id: str,
        *,
        to_stage: str,
        evidence: dict[str, Any] | None = None,
    ) -> ReflectionPatch | None:
        """推进阶段：proposed→shadow→canary→promoted（或 rejected）。"""
        to_stage = str(to_stage or "").strip()
        if to_stage not in REFLECTION_STAGES:
            return None
        ledger = _ledger_path()
        with exclusive_file_lock(ledger.with_name(ledger.name + ".lock"), blocking=True):
            return self._advance_locked(patch_id, to_stage, evidence)

    def _advance_locked(
        self, patch_id: str, to_stage: str, evidence: dict[str, Any] | None
    ) -> ReflectionPatch | None:
        existing = self.get_patch(patch_id)
        if existing is None:
            return None
        # A pending two-file policy write needs independent reconciliation.
        decision = reflection_transition(
            existing.stage,
            to_stage,
            is_reflectable(existing.target),
            existing.target == "soft_constraints",
            existing.policy_write_state,
        )
        if decision is None:
            return None
        if decision == "existing":
            return existing
        if decision == "blocked":
            to_stage = "rejected"
            evidence = {**(evidence or {}), "blocked": True}
        if to_stage == "promoted":
            self._apply_promotion(existing)
        existing.stage = to_stage
        existing.updated_at = _utc_now()
        if evidence:
            existing.evidence = {**existing.evidence, **evidence}
        self._append(existing)
        return existing

    def reflect_on_routing_mistake(
        self,
        *,
        selected: str,
        better: str,
        reason: str,
        metrics: dict[str, Any] | None = None,
    ) -> ReflectionPatch:
        """典型反思：为何选错层/错技能。"""
        return self.critique_and_propose(
            target="routing_policy",
            critique=f"选了 {selected}，更优应为 {better}：{reason}",
            proposal={
                "action": "bias_processor",
                "from": selected,
                "to": better,
                "delta": 0.05,
            },
            evidence=dict(metrics or {}),
        )

    def get_patch(self, patch_id: str, *, strict: bool = False) -> ReflectionPatch | None:
        path = _ledger_path()
        if not path.is_file():
            return None

        def invalid(reason: str) -> None:
            message = f"reflection ledger contains an {reason} record"
            if strict:
                raise ValueError(message) from None
            logger.warning("%s; advancement blocked", message)

        latest: ReflectionPatch | None = None
        try:
            with path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    if not line.endswith("\n"):
                        return invalid("incomplete")
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        return invalid("unreadable")
                    if (
                        not isinstance(rec, dict)
                        or not isinstance(rec.get("patch_id"), str)
                        or not rec["patch_id"]
                    ):
                        return invalid("invalid")
                    if rec.get("patch_id") != patch_id:
                        continue
                    latest = ReflectionPatch(
                        patch_id=str(rec.get("patch_id")),
                        target=str(rec.get("target") or ""),
                        critique=str(rec.get("critique") or ""),
                        proposal=dict(rec.get("proposal") or {}),
                        stage=str(rec.get("stage") or "proposed"),
                        evidence=dict(rec.get("evidence") or {}),
                        created_at=str(rec.get("created_at") or ""),
                        updated_at=str(rec.get("updated_at") or ""),
                        policy_write_state=str(rec.get("policy_write_state") or ""),
                    )
        except RECOVERABLE_ERRORS:
            if strict:
                raise
            logger.debug("get_patch failed", exc_info=True)
            return None
        return latest

    def _append(self, patch: ReflectionPatch) -> None:
        path = _ledger_path()
        rec = patch.to_dict()
        rec["ts_unix"] = time.time()
        with exclusive_file_lock(path.with_name(path.name + ".lock"), blocking=True):
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())

    def _apply_promotion(self, patch: ReflectionPatch) -> None:
        """晋升时仅改白名单配置；架构变更不自动 merge。"""
        if patch.target == "soft_constraints":
            from app.domain.neuro.cognition.plan_constraints import (
                load_soft_constraints,
                save_soft_constraints,
                soft_constraints_update,
            )

            with soft_constraints_update() as destination:
                # A writable policy supersedes its bundled seed, including when malformed.
                source = destination if os.path.lexists(destination) else None
                c = load_soft_constraints(path=source, strict=True)
                c.apply_proposal(patch.proposal)
                # Journal the uncertain interval before changing the separate policy file.
                patch.policy_write_state = "pending"
                self._append(patch)
                save_soft_constraints(c, path=destination)
                patch.policy_write_state = "applied"
            logger.info("promoted soft_constraints patch %s", patch.patch_id)
            return
        # 其他白名单目标：只记账，由运维/CI 消费 proposal
        logger.info(
            "reflection patch %s promoted for target=%s (ledger-only apply)",
            patch.patch_id,
            patch.target,
        )


_engine: SelfReflectionEngine | None = None


def get_self_reflection_engine() -> SelfReflectionEngine:
    global _engine
    if _engine is None:
        _engine = SelfReflectionEngine()
    return _engine


def reset_self_reflection_engine() -> None:
    global _engine
    _engine = None
