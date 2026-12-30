"""Read-only marketing material view of already authorized, bound screenshot runs.

No dispatch, no new screenshot authority, no external send, and no terminal
status mutation. Callers must already have authorized the original parent.
"""

from __future__ import annotations

import re
from typing import Any, Callable

from app.application.agent_orchestrator.artifact_files import read_owned_run_file
from app.application.agent_orchestrator.run_audit_scope import (
    _child_result_scope,
    bound_child_run_ids,
    contracted_child_identity,
)


def _package(receipt: dict) -> dict | None:
    # Official direct-python worker result envelope only. Do not search
    # free-text model output, arbitrary paths, or user-supplied URIs.
    data = receipt.get("data")
    outputs = data.get("outputs") if isinstance(data, dict) else None
    if not isinstance(outputs, list):
        return None
    bundles = []
    for item in outputs:
        output = item.get("output") if isinstance(item, dict) else None
        if (
            not isinstance(output, dict)
            or item.get("handler") != "direct_python"
            or item.get("ok") is not True
        ):
            continue
        moments = output.get("wechat_moments")
        if (
            isinstance(moments, dict)
            and moments.get("kind") == "wechat_moments"
            and isinstance(moments.get("capture_handoff"), dict)
            and moments["capture_handoff"].get("requester") == "site-content-editor"
            and moments["capture_handoff"].get("recipient") == "management_main_agent"
            and moments.get("publication") == "not_published"
            and isinstance(moments.get("caption"), str)
            and moments["caption"]
            and moments.get("image_count") == 2
        ):
            bundles.append(moments)
    return bundles[0] if len(bundles) == 1 else None


def _bound_marketing_png(child: Any, call: Any, entry: dict, artifact: Any) -> bool:
    """New marketing PNGs require the original complete host write binding.

    The generic file reader still supports historical non-marketing artifacts.
    This consumer may not use that compatibility path as proof of a new capture.
    """
    from app.application.agent_orchestrator.task_models import tenant_id_of_run
    from app.application.agent_orchestrator.verification_surface import execution_surface_binding

    tenant = tenant_id_of_run(child)
    steps = [step for step in child.steps if step.step_id == call.step_id]
    if not tenant or len(steps) != 1:
        return False
    step = steps[0]
    output = step.output if isinstance(step.output, dict) else {}
    if (
        not step.node_id
        or step.node_id != call.node_id
        or (step.tool_id, step.action) != (call.tool_id, call.action)
        or step.status != "completed"
        or step.params != call.params
        or output.get("success") is not True
        or output.get("artifacts") != [entry]
    ):
        return False
    # Reuse the original persisted host contract reader, not a model-supplied
    # checksum or artifact declaration. It checks the frozen digest and scope.
    contract = (
        call.metadata.get("verification_contract") if isinstance(call.metadata, dict) else None
    )
    if not isinstance(contract, dict) or not isinstance(contract.get("scope"), dict):
        return False
    binding = execution_surface_binding(
        child,
        call.params,
        {
            "step_id": step.step_id,
            "user_id": child.user_id,
            "tenant_id": tenant,
        },
    )
    if (
        not binding.get("input_sha256")
        or binding.get("step_id") != step.step_id
        or binding.get("node_id") != step.node_id
        or binding.get("call_id") != call.call_id
        or (binding.get("tool_id"), binding.get("action")) != (call.tool_id, call.action)
    ):
        return False
    meta = artifact.metadata or {}
    declared_meta = entry.get("metadata")
    if not isinstance(meta, dict) or not isinstance(declared_meta, dict):
        return False
    expected = {
        "run_id": child.run_id,
        "owner_user_id": str(child.user_id),
        "tenant_id": tenant,
        "step_id": step.step_id,
        "node_id": step.node_id,
        "call_id": call.call_id,
        "params_sha256": binding["input_sha256"],
    }
    return (
        all(
            meta.get(key) == value and declared_meta.get(key) == value
            for key, value in expected.items()
        )
        and isinstance(meta.get("sha256"), str)
        and re.fullmatch(r"[0-9a-f]{64}", meta["sha256"]) is not None
        and meta["sha256"] == declared_meta.get("sha256")
        and type(meta.get("size_bytes")) is int
        and 0 < meta["size_bytes"] <= 4 * 1024 * 1024  # Original PNG write limit.
        and type(declared_meta.get("size_bytes")) is int
        and declared_meta["size_bytes"] == meta["size_bytes"]
        and entry.get("artifact_id") == artifact.artifact_id == f"png_{meta['sha256'][:32]}"
        and entry.get("mime_type") == artifact.mime_type == "image/png"
        and entry.get("uri")
        == artifact.uri
        == f"/api/agent/runs/{child.run_id}/artifacts/{artifact.artifact_id}"
    )


def project_marketing_materials(
    parent: Any,
    receipt: dict,
    read_run: Callable[[str], Any],
) -> dict | None:
    """Return same-owner PNG references from the parent's existing child links.

    The role's material request does not itself grant screenshot access.
    A real host child must have independently executed the original screenshot
    action and attached its true scoped artifact. A missing result is pending.
    """
    if parent.metadata.get("admin_employee_id") != "site-content-editor":
        return None
    package = _package(receipt)
    if package is None:
        return None
    refs = []
    seen = set()
    for child_id in bound_child_run_ids(parent):
        child = read_run(child_id)
        if (
            child is None
            or child.run_id != child_id
            or child.run_id == parent.run_id
            or not _child_result_scope(parent, child)
            or (child.metadata.get("runtime_context") or {}).get("parent_run_id") != parent.run_id
            or child.status != "completed"
            or not child.steps
            or any(step.status != "completed" for step in child.steps)
            or any(
                (step.tool_id, step.action) != ("aiopen", "ui_screenshot") for step in child.steps
            )
            or not child.tool_calls
            or any(
                (call.tool_id, call.action) != ("aiopen", "ui_screenshot")
                for call in child.tool_calls
            )
        ):
            continue
        if "subtask_contract" in child.metadata:
            try:
                contracted_child_identity(parent, child)
            except ValueError:
                continue
        # This is file availability, not business-outcome settlement: the
        # original screenshot read receipt is intentionally verified=False.
        # Do not replace parent/child terminal states or impose a second judge.
        # Only actual original screenshot calls with explicit artifact request.
        # Earlier/foreign ordinary screenshots are not guessed from titles.
        for call in child.tool_calls:
            params = call.params if isinstance(call.params, dict) else {}
            output = call.output if isinstance(call.output, dict) else {}
            if (
                (call.tool_id, call.action) != ("aiopen", "ui_screenshot")
                or call.status != "completed"
                or output.get("success") is not True
                or params.get("save_artifact") is not True
                or not params.get("session_id")
                or not (params.get("ref") or params.get("selector"))
            ):
                continue
            declared = output.get("artifacts")
            if not isinstance(declared, list) or len(declared) != 1:
                continue
            entry = declared[0]
            if not isinstance(entry, dict):
                continue
            artifact = next(
                (a for a in child.artifacts if a.artifact_id == entry.get("artifact_id")), None
            )
            if artifact is None or artifact.mime_type != "image/png":
                continue
            meta = artifact.metadata or {}
            if artifact.artifact_id in seen or not _bound_marketing_png(
                child, call, entry, artifact
            ):
                continue
            try:
                content = read_owned_run_file(child, artifact)
            except (ValueError, OSError):
                continue
            seen.add(artifact.artifact_id)
            refs.append(
                {
                    "run_id": child.run_id,
                    "artifact_id": artifact.artifact_id,
                    "uri": artifact.uri,
                    "sha256": meta["sha256"],
                    "size_bytes": len(content),
                    "mime_type": "image/png",
                }
            )
    # Never choose two arbitrarily if there are more than expected.
    return {
        "caption": package["caption"],
        "status": "ready_for_material_review"
        if len(refs) == 2
        else "awaiting_exact_material_receipts",
        "images": refs if len(refs) == 2 else [],
        "observed_png_count": len(refs),
        "expected_png_count": 2,
        "publication": "not_published",
    }
