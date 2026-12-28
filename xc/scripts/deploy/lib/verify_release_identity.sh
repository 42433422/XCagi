#!/usr/bin/env bash
# shellcheck shell=bash

# Check the extracted module before stopping either service, isolated from installed wheels.
verify_release_core() (
  cd "$1" || exit 1
  "$2" -BES - <<'PYCORE'
from json import loads
from xcagi_core import (
    RecordLayout, event_offset, request_merge_allowed, queue_transition, progress_summary,
    goal_source_spans, obligation_mismatches, goal_span_errors, review_tally,
    reviewed_query_policy, tool_write_policy, ENTITY_READ_PERMISSIONS, bind_tool_arguments,
    QUERY_IDENTITY_FIELDS, TOOL_CONTROL_FIELDS,
    redact, project_runtime, project_registry, tool_http_error,
    resolve_application_domain, bus_health, feedback_health_reasons,
    receipt_disposition, browser_observation_verified, review_segment_items,
    AIOPEN_OUTPUT, CapabilityLexicon, tool_permission, tool_cost_units, aiopen_tool_risk,
    validate_event_payload, execution_phase, execution_wait_flags, execution_rollup, progress_units,
    plan_review_text, inventory_error, gateway_message, execution_message,
    reference_sites, normalize_field, numeric_bound_error, string_constraint_error,
    ITEM_ENDS, TASK_TERMINAL, TASK_WAITING, TURN_ENDS, MemoryQuery, TurnItems, TurnMessages,
    employee_memory_owner, employee_run_source, employee_memory_matches, EMPLOYEE_MEMORY_PREFIX,
    rank_recall, relation_score, exact_identifiers, exact_matches, relation_walk, relation_mentions,
    GoalTree, dependency_order, score_plan, rank_plans, stress_plan, uncovered_goals,
    plan_forecast, plan_calibration, paired_delta, recovery_score, recovery_rank,
    recovery_lineage, recovery_baseline, decomposition_grade, decomposition_schedule, decomposition_failures,
    receipt_agreement, verified_files, verification_supports_business_completion,
    surface_policy, actionable_policy, AIOPEN_TOOLS, SCREEN_WRITES, SCREEN_READS,
    BreakerWindow, BreakerState, Bucket, EventRates, EventClaims, RetryProgress, RequestWindows,
    estimate_tokens, estimate_messages_tokens, attention_terms, attention_jaccard,
    select_attention, session_memory, recall_memories, reflex_signature, mine_reflexes,
    reflection_transition, feedback_preference, REFLECT_WHITELIST, REFLECT_DENYLIST, REFLECTION_STAGES,
    memory_graph, merge_memory_graph, persy_strength,
    child_budget, delta_channel, detect_tool_loop, dispatch_window, employee_flag,
    memory_options, native_error_kind, notice_scope, observation_status, perception_options,
    remaining_scope_budget, task_backoff, task_transition, EventSequence,
    task_state, adapted_task_transition, execution_result_states, execution_outcome,
    UNFINISHED_STATES, dispatched_state, xiaox_outcome, cross_module_outcome,
    RETRYABLE_CODES, queue_claim, queue_settle, WorkflowSchedule, repair_limit, read_retry_allowed,
    approval_gate, review_duty_denial, employee_tool_denial, tool_return, tool_settlement,
    input_schemas, output_schemas, contract_samples, mcp_schemas, plan_order, same_planned_call,
    frozen_context_fields, request_context_capacity, receipt_transition,
    ModelToolContract, response_usage, prepare_request_input, portable_fallback_body,
    intake_schemas, attachment_tools, workbook_schemas, workbook_tools, table_batches,
    time_seconds, interval_union, active_time_totals, type_matches, allows_empty_value,
)
GoalTree.project
if verification_supports_business_completion({"status": "verified", "checks": []}):
    raise RuntimeError("xcagi_core accepted a report without evidence")
if SCREEN_WRITES & SCREEN_READS or not SCREEN_WRITES <= {t["name"] for t in loads(AIOPEN_TOOLS)}:
    raise RuntimeError("xcagi_core has inconsistent screen permissions")
BreakerState._closed, BreakerState._half_open, RequestWindows.sample, EventClaims.acquire
TurnItems.readback_indices, MemoryQuery.rank, EventSequence.stage, EventSequence.forward, EventSequence.verify_tools
if execution_outcome([{"status": "interrupted"}], check_pending=True, stop_on_unknown=True)[1] != "unknown":
    raise RuntimeError("xcagi_core failed the interrupted receipt check")
WorkflowSchedule.ready, WorkflowSchedule.failure, WorkflowSchedule.serial, WorkflowSchedule.impact
schemas = loads(input_schemas())
schemas['reports'], schemas['host'], schemas['kellai'], loads(mcp_schemas())['assess_task']
PYCORE
)

verify_release_identity_payload() {
  local payload="$1"
  local expected_git_sha="$2"
  local expected_image_digest="${3:-}"
  local expected_artifact_sha256="${4:-}"
  local expected_admin_console_sha256="${5:-}"

  local verification_mode="${6:-identity}"

  if [[ -z "$expected_git_sha" ]]; then
    echo "[identity] expected git SHA is required" >&2
    return 1
  fi
  HEALTH_PAYLOAD="$payload" EXPECTED_GIT_SHA="$expected_git_sha" \
    EXPECTED_IMAGE_DIGEST="$expected_image_digest" \
    EXPECTED_ARTIFACT_SHA256="$expected_artifact_sha256" \
    EXPECTED_ADMIN_CONSOLE_SHA256="$expected_admin_console_sha256" \
    VERIFICATION_MODE="$verification_mode" python3 - <<'PY'
import json
import os
import re
import sys

def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("ambiguous health identity")
        result[key] = value
    return result


def reject_constant(_value):
    raise ValueError("invalid JSON constant")


try:
    payload = json.loads(os.environ["HEALTH_PAYLOAD"], object_pairs_hook=unique_object,
                         parse_constant=reject_constant)
except (KeyError, ValueError, RecursionError):
    print("[identity] invalid health JSON", file=sys.stderr)
    raise SystemExit(1)

if not isinstance(payload, dict):
    print("[identity] health JSON must be an object", file=sys.stderr)
    raise SystemExit(1)
mode = os.environ["VERIFICATION_MODE"]
if mode == "health":
    runtime = payload.get("runtime")
    if (
        payload.get("status") not in ("healthy", "degraded")
        or not isinstance(runtime, dict)
        or runtime.get("status") not in ("healthy", "degraded")
        or runtime.get("blockers") != []
    ):
        print("[identity] required runtime readiness not verified", file=sys.stderr)
        raise SystemExit(1)
elif mode != "identity":
    print("[identity] unknown verification mode", file=sys.stderr)
    raise SystemExit(1)

build = payload.get("build", payload)
if not isinstance(build, dict):
    print("[identity] malformed build identity", file=sys.stderr)
    raise SystemExit(1)
if "git_sha" in payload and payload["git_sha"] != build.get("git_sha"):
    print("[identity] conflicting deployment identities", file=sys.stderr)
    raise SystemExit(1)
expected_sha = os.environ["EXPECTED_GIT_SHA"]
expected_digest = os.environ.get("EXPECTED_IMAGE_DIGEST", "")
expected_artifact = os.environ.get("EXPECTED_ARTIFACT_SHA256", "")
expected_admin = os.environ.get("EXPECTED_ADMIN_CONSOLE_SHA256", "")
# Legacy probes omitted this field. Once advertised, the installed UI
# source must agree even if the configured asset checksum still matches.
if expected_admin and "admin_console_git_sha" in build and build["admin_console_git_sha"] != expected_sha:
    print("[identity] admin console git SHA mismatch", file=sys.stderr)
    raise SystemExit(1)
# Echo checked identities and well-formed optional checksums only. Remote fields
# (including optional digests) must never become arbitrary public log text.
verified = {}
for field, expected, label in (
    ("git_sha", expected_sha, "git SHA"),
    ("image_digest", expected_digest, "image digest"),
    ("artifact_sha256", expected_artifact, "artifact SHA256"),
    ("admin_console_sha256", expected_admin, "admin console SHA256"),
):
    if expected and build.get(field) != expected:
        print(f"[identity] {label} mismatch", file=sys.stderr)
        raise SystemExit(1)
    value = build.get(field)
    pattern = r"sha256:[0-9a-f]{64}" if field == "image_digest" else r"[0-9a-f]{64}"
    verified[field] = expected or (value if isinstance(value, str) and re.fullmatch(pattern, value) else "")
print(json.dumps(verified, sort_keys=True))
PY
}

verify_release_health_identity() {
  local health_url="$1"
  local expected_git_sha="$2"
  local expected_image_digest="${3:-}"
  local expected_artifact_sha256="${4:-}"
  local expected_admin_console_sha256="${5:-}"
  local payload

  payload="$(curl --noproxy '*' -fsS --max-time 8 "$health_url")" || return 1
  verify_release_identity_payload \
    "$payload" "$expected_git_sha" "$expected_image_digest" "$expected_artifact_sha256" "$expected_admin_console_sha256" health
}

# Compare the served UI against its independently recorded release tree.
verify_release_admin_files() {
  local root="$1" git_sha="$2" admin_sha="$3"
  python3 "${BASH_SOURCE[0]%/*}/verify_admin_console.py" \
    --root "$root" --base-url "http://127.0.0.1:${HEALTH_PORT}/admin/" \
    --expected-git-sha "$git_sha" --expected-sha256 "$admin_sha"
}

# The recovered service must report the previous complete identity, including
# runtime readiness. A first deployment may have no prior verifiable identity.
verify_restored_release_health() {
  local url="$1" git_sha="$2" image="$3" artifact="$4" admin="$5"
  local attempt retries="${FHD_HEALTH_RETRIES:-30}" interval="${FHD_HEALTH_INTERVAL:-2}"
  if [[ ! "$git_sha" =~ ^[0-9a-f]{40}$ || ! "$artifact" =~ ^[0-9a-f]{64}$ || ! "$admin" =~ ^[0-9a-f]{64}$ ]]; then
    echo "[identity] previous release identity is incomplete; recovery unconfirmed" >&2
    return 1
  fi
  [[ "$retries" =~ ^[1-9][0-9]*$ ]] || { echo "[identity] invalid recovery retry count" >&2; return 1; }
  for ((attempt=1; attempt<=retries; attempt++)); do
    if verify_release_health_identity "$url" "$git_sha" "$image" "$artifact" "$admin"; then
      return 0
    fi
    if (( attempt < retries )); then sleep "$interval"; fi
  done
  echo "[identity] restored service did not confirm its previous release and runtime readiness" >&2
  return 1
}
