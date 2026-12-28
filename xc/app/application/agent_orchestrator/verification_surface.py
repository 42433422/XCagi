"""Read existing surface receipts and bounded live probes under a frozen contract.

These checks prove their stated DOM/pixel/file scope. They never turn a browser
acknowledgement into proof of an external business transaction.
"""

from __future__ import annotations

import copy
import json
import sys
import time
from dataclasses import asdict
from typing import Any

import xcagi_core as core

from app.application.agent_orchestrator.verification_readback import _report
from app.domain.autonomy.browser_policy import BROWSER_ACTIONS, BROWSER_OBSERVATIONS
from app.domain.browser_receipt import assertion_value, evidence_hash
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest as canonical_hash
from app.utils.operational_errors import RECOVERABLE_ERRORS

_NATIVE = frozenset(
    {("browser", "observe"), ("browser", "execute"), ("desktop_automation", "computer_execute")}
)
_PROFILE_ACTIONS = frozenset({"list", "app_status", "open_app"})
_MAX_BYTES = 25 * 1024 * 1024


def supports_surface_verification(tool_id: str, action: str) -> bool:
    return (
        (tool_id, action) in _NATIVE
        or (tool_id == "desktop_automation" and action in _PROFILE_ACTIONS)
        or (tool_id == "aiopen" and action in core.SCREEN_WRITES)
        or (
            tool_id.startswith("mcp__")
            and action in (BROWSER_ACTIONS - BROWSER_OBSERVATIONS) | {"browser_snapshot"}
        )
    )


def capture_surface_acceptance(run: Any, step: Any, context: dict) -> dict:
    """Only the host's registered action semantics choose the evidence scope."""
    from app.application.agent_orchestrator.task_background import task_execution_context
    from app.domain.browser_contract import parse_browser_plan

    acceptance: dict[str, Any] = {
        "request_id": task_execution_context(run, step)["idempotency_key"],
        "frozen_at": time.time(),
        "business_effect_verified": False,
        "current_state_verified": False,
    }
    try:
        if step.tool_id == "aiopen":
            from app.application.aiopen.agent_bridge import downstream_verification

            condition = downstream_verification(
                run, step.params, {**context, "step_id": step.step_id}
            )
            params = copy.deepcopy(condition.get("params") or {})
            target = {
                key: step.params[key]
                for key in ("session_id", "ref", "selector")
                if key in step.params
            }
            if step.action == "ui_navigate":
                params = {
                    "session_id": step.params.get("session_id"),
                    "url_contains": step.params["path"],
                }
            elif target.get("ref") or target.get("selector"):
                if step.action == "ui_type":
                    params = {**target, "value": step.params["text"]}
                elif step.action == "ui_select" and "value" in step.params:
                    params = {**target, "value": step.params["value"]}
            if not params.get("session_id") or not any(
                params.get(key) for key in ("ref", "selector", "text", "url_contains")
            ):
                raise ValueError("screen action has no concrete postcondition")
            acceptance.update(
                scope="live_dom_assertions", assertion=params, current_state_verified=True
            )
            if step.action in {"ui_click", "ui_upload"}:
                from app.application.aiopen.agent_bridge import read_aiopen_postcondition

                before = read_aiopen_postcondition(copy.deepcopy(params), context)
                if not core.screen_checks_match(before, params, passed=False):
                    raise ValueError("screen postcondition is already present or unavailable")
                acceptance["before_observation_sha256"] = evidence_hash(before["checks"])
        elif step.tool_id.startswith("mcp__"):
            acceptance.update(_mcp_action_acceptance(run, step, context))
        elif step.tool_id == "desktop_automation" and step.action in _PROFILE_ACTIONS:
            if step.action == "list":
                acceptance.update(scope="application_profiles", current_state_verified=True)
            else:
                from app.application.computer_use import ComputerUseService

                app_id = step.params["app_id"]
                profile = ComputerUseService().get_profile(app_id) or {}
                bundle = profile.get("mac_bundle_id")
                if not bundle:
                    raise ValueError("application bundle unavailable")
                target = {"app_id": app_id, "mac_bundle_id": bundle}
                metadata = (run.metadata.get("plan") or {}).get("metadata") or {}
                if step.action == "open_app" and "desktop_app_targets" in metadata:
                    approved = metadata["desktop_app_targets"]
                    if not isinstance(approved, dict) or approved.get(step.node_id) != target:
                        raise ValueError("approved application binding changed")
                acceptance.update(
                    scope="application_process", target=target, current_state_verified=True
                )
        elif step.tool_id == "browser":
            plan = parse_browser_plan(step.action, step.params).model_dump(exclude_none=True)
            if plan.get("direct_attachment"):
                from app.domain.browser_policy import receipt_url

                acceptance.update(scope="direct_attachment", source_url=receipt_url(plan["url"]))
                return acceptance
            acceptance.update(
                scope="recorded_dom_assertions"
                if step.action == "execute"
                else "recorded_page_observation",
                assertions=plan.get("verify", []),
                steps=[
                    {"action": item["action"], "assertions": item["verify"]}
                    for item in plan.get("steps", [])
                ],
            )
        else:
            verification = copy.deepcopy(step.params.get("verification"))
            scope = "recorded_visual_pixels"
            if step.params.get("target") == "browser":
                scope = "recorded_dom_assertions"
                from app.desktop_automation.computer_browser import BrowserVerification

                verification = BrowserVerification.model_validate(verification).model_dump(
                    exclude_none=True
                )
            elif step.params.get("target") == "desktop":
                from app.application.desktop_file_readback import output_file_condition
                from app.application.desktop_sales_readback import sales_transition
                from app.domain.autonomy.computer_use_policy import navigation_assertion

                if isinstance(verification, dict) and set(verification) == {"new_button"}:
                    scope = "new_native_button"
                elif sales_transition(verification) is not None:
                    scope = "live_sales_order_state"
                elif output_file_condition(step.params.get("steps", []), verification) is not None:
                    scope = "desktop_output_file"
                elif sys.platform == "darwin" and verification is None:
                    verification = navigation_assertion(step.params.get("steps"))
                    if verification:
                        scope = "recorded_document_origin"
            else:
                raise ValueError("Unknown computer execution target")
            acceptance.update(
                scope=scope,
                assertion=verification,
                effect_request_id=step.params.get("request_id"),
            )
    except (TypeError, PermissionError) + RECOVERABLE_ERRORS:
        acceptance["scope"] = "unavailable"
    return acceptance


def _mcp_action_acceptance(run: Any, step: Any, context: dict) -> dict:
    """Freeze one Xiaox-selected action against original, current page evidence."""
    from jsonschema import Draft202012Validator

    from app.application.agent_orchestrator.browser_tool_process import read_browser_snapshot
    from app.application.agent_orchestrator.task_background import task_execution_context
    from app.application.tools.mcp.registry import browser_server_config, mcp_session_scope
    from app.domain.autonomy.browser_evidence import (
        BROWSER_POSTCONDITION_SCHEMA,
        snapshot_text,
        targets_observed,
    )
    from app.infrastructure.xiaox.receipts import browser_action_receipts

    config = browser_server_config(step.tool_id)
    scope = mcp_session_scope({**context, "run_id": run.run_id})
    if config is None or not scope:
        raise ValueError("original browser contract unavailable")
    session = {
        "config_sha256": canonical_hash(asdict(config)),
        "session_scope": scope,
        "current_state_verified": True,
    }
    if step.action == "browser_snapshot":
        return {"scope": "live_page_observation", **session}
    condition = copy.deepcopy(step.params.get("verification"))
    if not Draft202012Validator(BROWSER_POSTCONDITION_SCHEMA).is_valid(condition):
        raise ValueError("original browser contract unavailable")
    if step.action == "browser_navigate":
        if condition["kind"] != "url" or condition["expected"] != step.params.get("url"):
            raise ValueError("navigation must verify its exact target URL")
    else:
        records = browser_action_receipts({**context, "run_id": run.run_id}, step.tool_id)
        previous = records[-1] if records else None
        if (
            condition["kind"] != "text"
            or previous is None
            or previous["step"].action != "browser_snapshot"
            or condition.get("observation_call_id") not in previous["call_ids"]
        ):
            raise ValueError("action requires the latest original page observation")
        child, observed_step, call = previous["child"], previous["step"], previous["record"]
        observed_context = {
            **copy.deepcopy(child.metadata.get("runtime_context") or {}),
            **task_execution_context(child, observed_step),
            "run_id": child.run_id,
            "step_id": observed_step.step_id,
            "node_id": observed_step.node_id,
            "call_id": call.call_id,
            "input_sha256": (call.metadata.get("verification_contract") or {}).get("input_sha256"),
            "node_outputs": {item.node_id: item.output for item in child.steps},
        }
        observed_at = time.time()
        before = read_browser_snapshot(child, observed_step, call, observed_context, config)
        snapshot = snapshot_text(before)
        if (
            before.get("success") is not True
            or not call.output.get("session_id")
            or before.get("session_id") != call.output["session_id"]
            or not core.surface_fresh(before, observed_at, time.time)
            or not snapshot
            or not targets_observed(step.params, snapshot)
            or condition["expected"] in snapshot
        ):
            raise ValueError("page changed, target absent or postcondition already present")
        condition.update(
            before_snapshot_sha256=evidence_hash(snapshot),
            before_run_id=child.run_id,
            before_call_id=call.call_id,
            session_id=call.output["session_id"],
        )
    return {"scope": "live_page_assertion", "assertion": condition, **session}


def _binding(contract: dict) -> dict:
    return {
        key: copy.deepcopy(contract.get(key))
        for key in (
            "contract_sha256",
            "scope",
            "step_id",
            "node_id",
            "call_id",
            "attempt",
            "tool_id",
            "action",
            "input_sha256",
        )
    }


def execution_surface_binding(run: Any, params: dict, context: dict) -> dict:
    """Read the original persisted host contract, never an executor-supplied proof."""
    call = next(
        (
            item
            for item in reversed(getattr(run, "tool_calls", ()))
            if item.step_id == context.get("step_id")
        ),
        None,
    )
    if call is None or call.params != params:
        return {}
    contract = call.metadata.get("verification_contract") or {}
    content = {key: value for key, value in contract.items() if key != "contract_sha256"}
    scope = contract.get("scope") or {}
    if (
        contract.get("contract_sha256") != canonical_hash(content)
        or contract.get("input_sha256") != canonical_hash(params)
        or scope.get("run_id") != run.run_id
        or str(scope.get("actor_id")) != str(context.get("user_id"))
        or str(scope.get("tenant_id")) != str(context.get("tenant_id"))
    ):
        return {}
    return _binding(contract)


def _assertion_matches(expected: dict, actual: dict, frozen_at: float) -> bool:
    return core.surface_assertion(expected, actual, frozen_at, evidence_hash, assertion_value, time.time)


def _verified(source: str, scope: str, contract: dict, *, current: bool = True, **evidence) -> dict:
    return _report(
        "verified",
        "result_verified",
        source,
        verification_scope=scope,
        current_state_verified=current,
        business_effect_verified=False,
        contract_sha256=contract["contract_sha256"],
        **evidence,
    )


def _artifact_checks(run: Any, call: Any, output: dict, context: dict) -> tuple[list, dict, dict]:
    from app.application.agent_orchestrator.artifact_files import (
        artifact_path,
        read_verified_run_file,
    )

    artifacts = output.get("artifacts")
    if not isinstance(artifacts, list) or not 1 <= len(artifacts) <= 32:
        raise ValueError("missing original surface artifacts")
    checks, receipts = [], []
    scope = None
    for artifact in artifacts:
        if not isinstance(artifact, dict) or artifact.get("artifact_type") != "file":
            raise ValueError("invalid surface artifact")
        identity = artifact.get("artifact_id")
        if not isinstance(identity, str) or not identity:
            raise ValueError("invalid surface artifact identity")
        metadata = artifact.get("metadata") or {}
        if scope is None:
            scope = {
                "run_id": run.run_id,
                "owner_user_id": context["user_id"],
                "tenant_id": context["tenant_id"],
                "call_id": call.call_id,
                "step_id": call.step_id,
                "params_sha256": canonical_hash(call.params),
            }
        if (
            any(str(metadata.get(field)) != str(value) for field, value in scope.items())
            or artifact.get("uri") != f"/api/agent/runs/{run.run_id}/artifacts/{identity}"
        ):
            raise ValueError("surface artifact scope changed")
        if artifact_path(run.run_id, identity).stat().st_size > _MAX_BYTES:
            raise ValueError("surface artifact is too large")
        content = read_verified_run_file(run.run_id, artifact)
        checks.extend(
            _report(
                "verified",
                "result_verified",
                "run_artifact",
                artifact_id=identity,
                sha256=metadata["sha256"],
                size_bytes=len(content),
                verification_scope="artifact_integrity",
                business_effect_verified=False,
            )["checks"]
        )
        if artifact.get("name") == "browser-receipt.json":
            receipts.append((json.loads(content), artifact))
    if len(receipts) != 1:
        raise ValueError("ambiguous browser receipt")
    receipt, artifact = receipts[0]
    return checks, receipt, artifact


def _browser(run: Any, step: Any, call: Any, output: dict, context: dict, contract: dict) -> dict:
    checks, receipt, receipt_artifact = _artifact_checks(run, call, output, context)
    acceptance = contract["surface_acceptance"]
    frozen_at = acceptance["frozen_at"]
    attachment = step.action == "execute" and acceptance.get("scope") == "direct_attachment"
    if (
        receipt.get("binding") != _binding(contract)
        or receipt.get("success") is not True
        or receipt.get("run_id") != run.run_id
        or receipt.get("artifacts")
        != [item for item in output["artifacts"] if item != receipt_artifact]
        or receipt.get("downloads", []) != output.get("downloads", [])
        or (attachment and not core.surface_attachment(acceptance, receipt))
    ):
        return _report("failed", "result_surface_binding_mismatch", "surface_receipt")
    if step.action == "execute":
        if not attachment and not core.surface_steps(
            acceptance, receipt, frozen_at, evidence_hash, assertion_value, time.time
        ):
            return _report(
                "inconclusive", "result_surface_assertion_unavailable", "surface_receipt"
            )
    elif receipt.get("snapshot_sha256") != evidence_hash(output.get("snapshot")):
        return _report("failed", "result_surface_observation_mismatch", "surface_receipt")
    report = _verified(
        "surface_receipt", acceptance["scope"], contract,
        current=False, receipt_artifact_id=receipt_artifact["artifact_id"],
    )
    report["checks"] = checks + report["checks"]
    return report


def _computer_record_matches(
    record: dict, binding: dict, run: Any, step: Any, request_id: str
) -> bool:
    return bool(
        binding
        and record.get("binding") == binding
        and record.get("fingerprint") == canonical_hash(step.params)
        and (record.get("run_id"), record.get("step_id")) == (run.run_id, step.step_id)
        and (record.get("result") or {}).get("request_id") == request_id
    )


def attested_stale_desktop_result(step: Any, output: dict, context: dict) -> dict | None:
    """Prove zero input from the host receipt for this exact call before plan revision."""
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.computer_use import ComputerUseService, _metadata
    from app.desktop_automation.control_grounding import query_digest
    from app.domain.task_lifecycle.results import execution_result_proven_not_executed

    params = step.params
    steps = params.get("steps")
    if (
        params.get("target") != "desktop"
        or not isinstance(steps, list)
        or len(steps) != 1
        or not isinstance(steps[0], dict)
        or steps[0].get("action") not in ("click_text", "click_visual")
    ):
        return None
    recovery = output.get("recovery")
    if not isinstance(recovery, dict) or recovery.get("status") != "new_approval_required":
        return None
    request_id = params.get("request_id")
    if not request_id or output.get("request_id") != request_id:
        return None
    try:
        service = ComputerUseService()
        owner = service._owner(context)
        record = service._read(service._path(owner, "effect", request_id))
        run = get_agent_run_repository().get(str(context.get("run_id") or ""))
        binding = execution_surface_binding(run, params, context) if run else {}
        actual = record.get("result") or {}
        if (
            not binding
            or not context.get("call_id")
            or binding.get("call_id") != context["call_id"]
            or record.get("state") != "finished"
            or not _computer_record_matches(record, binding, run, step, request_id)
            or actual.get("run_id") != run.run_id
            # The shared normalizer may supply a display message. All other persisted
            # fields, including recovery scope and negative execution facts, must agree.
            or canonical_hash(_metadata({**output, "message": actual.get("message")}))
            != canonical_hash({**actual, "message": actual.get("message")})
        ):
            return None
        if (
            actual.get("status") != "stale_observation"
            or actual.get("code") != "stale_observation"
            or actual.get("error_code") != "stale_observation"
            or actual.get("executed") is not False
            or actual.get("may_have_executed") is not False
            or type(actual.get("steps_completed")) is not int
            or actual["steps_completed"] != 0
            or "execution" in actual
        ):
            return None
        snapshot_id = recovery.get("snapshot_id")
        if (
            not isinstance(snapshot_id, str)
            or not snapshot_id
            or snapshot_id == params.get("snapshot_id")
        ):
            return None
        snapshot = service._read(service._path(owner, "observation", snapshot_id))
        is_visual = steps[0]["action"] == "click_visual"
        target = snapshot.get("visual_target" if is_visual else "text_target") or {}
        if target.get("query_sha256") != query_digest(steps[0]["query" if is_visual else "text"]):
            return None
        if is_visual and (
            not target.get("window_handle")
            or not target.get("process_id")
            or recovery.get("candidate") != {"x": target["x"], "y": target["y"]}
        ):
            return None
        # Preserve the original code and recovery ID. The domain's no-effect contract
        # accepts failed status with an explicit negative execution attestation.
        proof = {
            **actual,
            "status": "failed",
            "execution": {
                "outcome": "not_executed",
                "committed": False,
                "effect": "none",
            },
        }
        return proof if execution_result_proven_not_executed(proof) else None
    except (TypeError, KeyError, AttributeError) + RECOVERABLE_ERRORS:
        pass
    return None


def _computer(run: Any, step: Any, call: Any, output: dict, context: dict, contract: dict) -> dict:
    from app.application.computer_use import ComputerUseService

    service = ComputerUseService()
    owner = service._owner(context)
    acceptance = contract["surface_acceptance"]
    record = service._read(service._path(owner, "effect", acceptance.get("effect_request_id")))
    actual = record.get("result") or {}
    if not record or record.get("state") != "finished":
        return _report("inconclusive", "result_surface_receipt_unavailable", "computer_effect")
    binding = _binding(contract)
    if (
        not _computer_record_matches(record, binding, run, step, acceptance.get("effect_request_id"))
        or output.get("request_id") != actual.get("request_id")
        or actual.get("success") is not True
        or actual.get("steps_completed") != len(step.params.get("steps") or [])
    ):
        return _report("failed", "result_surface_binding_mismatch", "computer_effect")
    expected, observed = acceptance.get("assertion"), actual.get("verification") or {}
    matched = False
    if acceptance["scope"] == "desktop_output_file" and isinstance(expected, dict):
        from app.application.desktop_file_readback import (
            output_file_condition,
            verify_output_artifact,
        )

        condition = output_file_condition(step.params["steps"], expected)
        evidence = None
        if (
            condition is not None
            and actual.get("executed") is True
            and actual.get("verified") is True
            and observed.get("scope") == "desktop_output_file"
            and observed.get("initially_absent") is True
            and observed == output.get("verification")
            and core.surface_fresh(observed, acceptance["frozen_at"], time.time)
            and actual.get("artifacts") == output.get("artifacts")
        ):
            evidence = verify_output_artifact(condition, output.get("artifacts"), context, binding)
        if not evidence:
            return _report("inconclusive", "result_surface_assertion_unavailable", "run_artifact")
        return _verified("run_artifact", acceptance["scope"], contract, **evidence)
    if acceptance["scope"] in {"new_native_button", "recorded_visual_pixels", "recorded_document_origin"}:
        from app.desktop_automation.control_grounding import matches_desktop_readback

        matched = matches_desktop_readback(actual, output, acceptance, _assertion_matches)
    elif acceptance["scope"] == "live_sales_order_state" and isinstance(expected, dict):
        from app.application.desktop_sales_readback import matches_live_state, sales_transition

        condition = sales_transition(expected)
        matched = bool(
            condition
            and actual.get("executed") is True
            and actual.get("verified") is True
            and observed == output.get("verification")
            and matches_live_state(condition, observed, context, acceptance["frozen_at"])
        )
    elif isinstance(expected, dict):
        matched = _assertion_matches(expected, observed, acceptance["frozen_at"])
    if not matched:
        return _report("inconclusive", "result_surface_assertion_unavailable", "computer_effect")
    live = acceptance["scope"] == "live_sales_order_state"
    return _verified(
        "computer_effect", acceptance["scope"], contract,
        current=live,
        request_id=acceptance["effect_request_id"],
        params_sha256=record["fingerprint"],
        **({"business_state_verified": True} if live else {}),
    )


def verify_surface_result(run: Any, step: Any, call: Any, output: dict, context: dict) -> dict:
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial

    if actor_tool_denial(step.tool_id, step.action, context, step.params):
        return _report("inconclusive", "result_read_permission_unavailable", "task_scope")
    contract = call.metadata.get("verification_contract") or {}
    acceptance = contract.get("surface_acceptance")
    if not isinstance(acceptance, dict) or acceptance.get("scope") in {None, "unavailable"}:
        return _report("inconclusive", "result_surface_contract_unavailable", "surface_contract")
    if step.tool_id == "browser":
        return _browser(run, step, call, output, context, contract)
    if step.tool_id.startswith("mcp__"):
        return _mcp_browser(run, step, call, output, context, contract)
    if step.tool_id == "aiopen":
        return _aiopen(run, step, call, output, context, contract)
    if step.tool_id == "desktop_automation" and step.action in _PROFILE_ACTIONS:
        return _profile_readback(step, output, context, contract)
    return _computer(run, step, call, output, context, contract)


def _profile_readback(step: Any, output: dict, context: dict, contract: dict) -> dict:
    from app.application.computer_use import ComputerUseService

    service = ComputerUseService()
    acceptance = contract["surface_acceptance"]
    scope = acceptance["scope"]
    if step.action == "list":
        observed = service.invoke("list", {}, context)
        if (
            scope != "application_profiles"
            or observed.get("success") is not True
            or not isinstance((observed.get("data") or {}).get("profiles"), list)
            or set(output) - {"success", "data", "message"}
            or output.get("data") != observed["data"]
        ):
            return _report("inconclusive", "result_surface_observation_changed", scope)
        evidence = {"profiles_sha256": canonical_hash(observed["data"]["profiles"])}
    else:
        target = acceptance.get("target") or {}
        observed = service.invoke("app_status", {"app_id": step.params["app_id"]}, context)
        if (
            scope != "application_process"
            or target.get("app_id") != step.params["app_id"]
            or not target.get("mac_bundle_id")
            or observed.get("success") is not True
            or observed.get("workflow") != "app_status"
            or output.get("workflow") != step.action
            or output.get("success") is not True
            or type(observed.get("running")) is not bool
            or type(observed.get("accessibility_trusted")) is not bool
            or type(output.get("accessibility_trusted")) is not bool
            or any(
                observed.get(key) != value or output.get(key) != value
                for key, value in target.items()
            )
        ):
            return _report("inconclusive", "result_surface_postcondition_unmet", scope)
        if step.action == "open_app":
            # Historical successful launch receipts observed the process before returning.
            accepted = output.get("launch_accepted", output.get("running"))
            if (
                accepted is not True
                or "running" not in output
                or (output["running"] is not None and type(output["running"]) is not bool)
                or set(output) - (set(observed) | {"launch_accepted"})
                or observed["running"] is not True
            ):
                return _report("inconclusive", "result_surface_postcondition_unmet", scope)
        elif (
            set(output) - set(observed)
            or output.get("running") is not observed["running"]
            or output.get("accessibility_trusted") is not observed["accessibility_trusted"]
        ):
            return _report("inconclusive", "result_surface_observation_changed", scope)
        evidence = {
            **target,
            "running": observed["running"],
            "accessibility_trusted": observed["accessibility_trusted"],
        }
    return _verified(scope, scope, contract, **evidence)


def _aiopen(run: Any, step: Any, call: Any, output: dict, context: dict, contract: dict) -> dict:
    from app.application.aiopen.agent_bridge import read_aiopen_postcondition

    acceptance = contract["surface_acceptance"]
    assertion = acceptance["assertion"]
    observed = read_aiopen_postcondition(copy.deepcopy(assertion), context)
    if (
        not core.screen_checks_match(observed, assertion, passed=True)
        or output.get("session_id") != assertion["session_id"]
        or observed["request_id"] == output.get("request_id")
        or not core.surface_fresh(observed, acceptance["frozen_at"], time.time)
    ):
        return _report("inconclusive", "result_surface_postcondition_unmet", "owned_screen")
    return _verified(
        "owned_screen", "visible_dom_assertions", contract,
        session_id=assertion["session_id"],
        request_id=observed["request_id"],
        observed_at=observed["observed_at"],
        assertion_sha256=evidence_hash(assertion),
        observations_sha256=evidence_hash(observed["checks"]),
    )


def _mcp_browser(
    run: Any, step: Any, call: Any, output: dict, context: dict, contract: dict
) -> dict:
    from app.application.agent_orchestrator.browser_tool_process import read_browser_snapshot
    from app.application.tools.mcp.registry import browser_server_config, mcp_session_scope
    from app.domain.autonomy.browser_evidence import snapshot_text, snapshot_url

    acceptance = contract["surface_acceptance"]
    config = browser_server_config(step.tool_id)
    generation = output.get("session_id")
    if (
        config is None
        or canonical_hash(asdict(config)) != acceptance.get("config_sha256")
        or mcp_session_scope(context) != acceptance.get("session_scope")
        or not isinstance(generation, str)
        or not generation
    ):
        return _report("inconclusive", "result_surface_session_unavailable", "browser_session")
    if step.action == "browser_snapshot" and call.params:
        observed = read_browser_snapshot(run, step, call, context, config, original_observation=True)
    else:
        observed = read_browser_snapshot(run, step, call, context, config)
    snapshot = snapshot_text(observed)
    if (
        observed.get("success") is not True
        or observed.get("session_id") != generation
        or not snapshot
        or not core.surface_fresh(observed, acceptance["frozen_at"], time.time)
    ):
        return _report("inconclusive", "result_surface_readback_unavailable", "browser_session")
    if step.action == "browser_snapshot":
        proof = (
            contract.get("read_only") is True
            and acceptance.get("scope") == "live_page_observation"
            and snapshot_text(output)
            and core.surface_snapshot(
                output, observed, config.name, acceptance["frozen_at"], time.time, canonical_hash
            )
        )
        if not proof:
            return _report("inconclusive", "result_surface_observation_changed", "browser_session")
        digest, fields = proof
        scope = "visible_page_observation"
        evidence = {"observation_sha256": digest, "verified_fields": fields}
    else:
        condition = acceptance["assertion"]
        matched = (
            condition["expected"] == snapshot_url(observed)
            if condition["kind"] == "url"
            else condition["expected"] in snapshot
        )
        if not matched:
            return _report("inconclusive", "result_surface_postcondition_unmet", "browser_session")
        scope = "visible_page_assertion"
        evidence = {"assertion_sha256": evidence_hash(condition)}
    return _verified(
        "browser_session", scope, contract,
        session_id=generation,
        snapshot_sha256=evidence_hash(snapshot),
        observed_at=observed["observed_at"],
        **evidence,
    )
