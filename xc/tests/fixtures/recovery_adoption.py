"""Build pending recovery adoptions and persist their original SQL evidence in tests."""

import copy
import json

from app.application.agent_orchestrator.plan_revision import classify_local_failure
from app.application.agent_orchestrator.recovery_learning import bind_recovery_strategy
from app.application.agent_orchestrator.run_models import AgentStep
from app.db.models.agent import AgentRunRecord


def revision_snapshot(previous, original, proposal, **history):
    """Freeze a single replacement with the original step's actual failure."""
    failure = classify_local_failure(previous, original).model_dump(mode="json")
    return {
        "version": 1, "superseded_step_ids": [original.step_id],
        "history": [{
            "version": 1, "base_version": 0, "proposal": proposal,
            "local_failure": {"failures": [failure], "preserved_results": []},
            **history,
        }],
    }


def pending_adoption(facts, source, previous, *, rename=False):
    """Run the real host binder against original SQL facts; execute no new effect."""
    candidate = copy.deepcopy(previous)
    original = candidate.steps[0]
    source_history = source.metadata["plan_revision"]["history"][-1]
    proposal = copy.deepcopy(source_history["proposal"])
    identities = {
        node["node_id"]: f"renamed-node-{index}" if rename else node["node_id"]
        for index, node in enumerate(proposal["nodes"])
    }
    source_slot = next(iter(proposal["replacements"]))
    old_group = proposal["replacements"][source_slot]
    old_output = proposal["output_sources"][source_slot]
    for node in proposal["nodes"]:
        node["node_id"] = identities[node["node_id"]]
        node["depends_on"] = [identities[value] for value in node.get("depends_on") or []]
        if node.get("next"):
            node["next"] = identities[node["next"]]
        if node["action"] == original.action:
            node["params"] = copy.deepcopy(original.params)
    proposal["replacements"] = {original.node_id: [identities[identity] for identity in old_group]}
    proposal["output_sources"] = {original.node_id: identities[old_output]}
    candidate.metadata["plan_revision"] = revision_snapshot(
        previous, previous.steps[0], proposal, plan=copy.deepcopy(previous.metadata["plan"])
    )
    candidate.metadata["plan"] = {
        **copy.deepcopy(previous.metadata["plan"]),
        "nodes": copy.deepcopy(proposal["nodes"]),
    }
    original.status = "skipped"
    candidate.steps.extend(
        AgentStep(
            node_id=node["node_id"],
            tool_id=node["tool_id"],
            action=node["action"],
            params=copy.deepcopy(node.get("params") or {}),
            depends_on=list(node.get("depends_on") or []),
        )
        for node in proposal["nodes"]
    )
    candidate.status = "queued"
    before = copy.deepcopy(facts.repository.get(previous.run_id).to_dict())
    bind_recovery_strategy(facts.repository, candidate, previous)
    assert facts.repository.get(previous.run_id).to_dict() == before
    return candidate


def inject_sql_snapshot(facts, snapshot):
    """Simulate damaged durable evidence, not an authorized plan publication."""
    with facts.factory.begin() as db:
        record = db.get(AgentRunRecord, snapshot.run_id)
        assert record is not None
        assert record.user_id == snapshot.user_id
        record.status = snapshot.status
        record.payload_json = json.dumps(snapshot.to_dict(), ensure_ascii=False)
