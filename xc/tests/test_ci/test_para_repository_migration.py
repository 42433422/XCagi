"""Same-ID transfer migration; only local fixtures and original Git CAS."""

from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace

import pytest

from scripts.ci import para_pr_coordination as c
from scripts.ci import para_pr_integration as integration
from scripts.ci import para_pr_state as engineering_state
from tests.test_ci.pr_integration_fixtures import NOW, LeaseFacts
from tests.test_ci.test_para_pr_coordination_store import (
    FakeGitHub,
    claimed,
    snapshot,
    state,
)


def old_state(value=None):
    value = copy.deepcopy(state() if value is None else value)
    value["repository"] = value["snapshot"]["repository"] = "xcagi/XCagi"
    for row in value["snapshot"]["pulls"]:
        for name in ("head_repository", "base_repository"):
            if row.get(name) == c.REPOSITORY:
                row[name] = "xcagi/XCagi"
    value["snapshot"]["snapshot_id"] = c.snapshot_digest(value["snapshot"])
    return value


def seed(api, value):
    blob = api(
        "git/blobs",
        method="POST",
        body={"content": c._json(value) + "\n", "encoding": "utf-8"},
    )
    tree = api(
        "git/trees",
        method="POST",
        body={
            "tree": [
                {
                    "path": c.STATE_PATH,
                    "mode": "100644",
                    "type": "blob",
                    "sha": blob["sha"],
                }
            ]
        },
    )
    revision = api("git/commits", method="POST", body={"tree": tree["sha"], "parents": []})["sha"]
    api(
        "git/refs",
        method="POST",
        body={"ref": f"refs/heads/{c.STATE_BRANCH}", "sha": revision},
    )
    api.calls.clear()
    return revision


@pytest.mark.parametrize("field", ["state_id", "snapshot_id", "unknown_alias", "digest", "claims"])
def test_migration_rejects_wrong_old_identity_or_claims(field):
    old = old_state(claimed() if field == "claims" else None)
    if field == "state_id":
        old["repository_id"] += 1
    elif field == "snapshot_id":
        old["snapshot"]["repository_id"] += 1
        old["snapshot"]["snapshot_id"] = c.snapshot_digest(old["snapshot"])
    elif field == "unknown_alias":
        old["repository"] = old["snapshot"]["repository"] = "unknown/XCagi"
        old["snapshot"]["snapshot_id"] = c.snapshot_digest(old["snapshot"])
    elif field == "digest":
        old["snapshot"]["main_sha"] = "f" * 40
    api = FakeGitHub()
    revision = seed(api, old)
    store = c.GitHubStateStore(api)
    with pytest.raises(c.CoordinationBlocked):
        store.migrate_repository(revision, snapshot(now=NOW), now=NOW, authorize=lambda: None)
    assert api.ref == revision
    assert all(method == "GET" for _, method, _ in api.calls)


@pytest.mark.parametrize("problem", ["incomplete", "stale", "future", "wrong_id", "legacy_name"])
def test_fresh_canonical_snapshot_required(problem):
    old = old_state()
    fresh = snapshot(now=NOW)
    if problem == "incomplete":
        fresh["complete"] = False
    elif problem == "stale":
        fresh["observed_at"] = (NOW - timedelta(seconds=301)).isoformat()
    elif problem == "future":
        fresh["observed_at"] = (NOW + timedelta(seconds=1)).isoformat()
    elif problem == "wrong_id":
        fresh["repository_id"] += 1
    else:
        fresh["repository"] = "xcagi/XCagi"
    fresh["snapshot_id"] = c.snapshot_digest(fresh)
    with pytest.raises(c.CoordinationBlocked):
        c.migrate_repository_identity(old, fresh, now=NOW)


def test_explicit_cli_refresh_uses_same_git_history_and_no_claims():
    facts = LeaseFacts()
    fresh = engineering_state.collect_snapshot(facts.read, facts.read_threads, now=NOW)
    old = old_state(c.new_state(fresh, now=NOW))
    old["lifecycle"] = {"2": {"state": "DISCOVERED", "events": [{"kind": "HISTORICAL"}]}}
    old["epoch"] = 7
    api = FakeGitHub()
    revision = seed(api, old)
    store = c.GitHubStateStore(api)
    normal = SimpleNamespace(action="refresh", initialize=True)
    with pytest.raises(c.CoordinationBlocked, match="identity mismatch"):
        integration.engineering_command(
            normal,
            read=facts.read,
            read_threads=facts.read_threads,
            store=store,
            clock=lambda: NOW,
        )
    assert api.ref == revision and all(method == "GET" for _, method, _ in api.calls)
    args = SimpleNamespace(action="refresh", initialize=False, migrate_repository_identity=True)
    result = integration.engineering_command(
        args,
        read=facts.read,
        read_threads=facts.read_threads,
        store=store,
        clock=lambda: NOW,
    )
    assert result["status"] == "REPOSITORY_IDENTITY_MIGRATED"
    migrated_revision, migrated = store.read()
    assert migrated_revision == result["revision"]
    assert api.commits[migrated_revision]["parents"] == [{"sha": revision}]
    assert (
        migrated["repository"] == c.REPOSITORY and migrated["repository_id"] == old["repository_id"]
    )
    assert migrated["snapshot"] == fresh
    assert migrated["created_at"] == old["created_at"]
    assert migrated["claims"] == old["claims"] == {}
    assert migrated["lifecycle"] == old["lifecycle"]
    assert migrated["epoch"] == old["epoch"]
    assert migrated["events"][:-1] == old["events"]
    assert migrated["events"][-1]["previous_snapshot_id"] == old["snapshot"]["snapshot_id"]
    assert migrated["events"][-1]["snapshot_id"] == fresh["snapshot_id"]
    assert migrated["events"][-1]["kind"] == "REPOSITORY_IDENTITY_MIGRATED"
    with pytest.raises(c.CoordinationBlocked, match="identity mismatch"):
        store.read_pre_transfer()  # migration cannot be replayed


def test_explicit_migration_preserves_cas_and_authorization():
    api = FakeGitHub()
    revision = seed(api, old_state())
    store = c.GitHubStateStore(api)

    def reject():
        raise c.CoordinationBlocked("authorization revoked")

    with pytest.raises(c.CoordinationBlocked, match="authorization revoked"):
        store.migrate_repository(revision, snapshot(now=NOW), now=NOW, authorize=reject)
    assert api.ref == revision
    assert not any(method == "PATCH" for _, method, _ in api.calls)
    with pytest.raises(c.CoordinationBlocked, match="state revision changed"):
        store.migrate_repository("f" * 40, snapshot(now=NOW), now=NOW, authorize=lambda: None)
    assert api.ref == revision


def test_migration_race_has_one_winner():
    import threading

    api = FakeGitHub()
    revision = seed(api, old_state())
    api.patch_barrier = threading.Barrier(2)
    store = c.GitHubStateStore(api)

    def migrate():
        try:
            store.migrate_repository(revision, snapshot(now=NOW), now=NOW, authorize=lambda: None)
            return "PASS"
        except c.CompareAndSwapConflict:
            return "CONFLICT"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: migrate(), range(2)))
    assert sorted(outcomes) == ["CONFLICT", "PASS"]
    assert store.read()[1]["claims"] == {}
