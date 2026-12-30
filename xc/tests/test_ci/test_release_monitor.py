from unittest.mock import Mock
import pytest
from scripts.ci import self_heal_freshness as fr, native_ci_retry as native
from scripts.ci import ai_self_heal as heal

REPO = "fixture/xcagi"
SHA = "a" * 40
BUILD_PATH = ".github/workflows/build-all-packages.yml"
RUN = {
    "id": 15,
    "name": "Build All Packages",
    "workflow_id": 7,
    "path": BUILD_PATH,
    "head_sha": SHA,
    "head_branch": "main",
    "head_repository": {"full_name": REPO, "id": 6},
    "repository": {"full_name": REPO, "id": 6},
    "event": "workflow_dispatch",
    "created_at": "2026-11-01T00:00:00Z",
    "status": "completed",
    "conclusion": "failure",
    "run_attempt": 1,
}


def get_source(run=RUN, *, head=SHA, newer_success=None):
    def get(path, params):
        if path.endswith("/actions/runs/15"):
            return 200, run
        if path.endswith("/actions/workflows/7/runs"):
            return 200, {"workflow_runs": [newer_success] if newer_success else []}
        if path.endswith("/branches/main"):
            return 200, {"commit": {"sha": head}}
        raise AssertionError(path)

    return get


def test_current_release_failure_admitted_but_never_rerun():
    decision = fr.evaluate(
        workflow=RUN["name"], run_id=15, repo=REPO, get=get_source(), event_run=RUN
    )
    assert (decision.action, decision.disposition) == (fr.PROCEED, "current")
    write = Mock(side_effect=AssertionError("must not rerun/release"))
    assert native.retry(RUN, REPO, get_source(), write) == "failure"
    write.assert_not_called()


@pytest.mark.parametrize(
    "change",
    [
        {"event": "pull_request"},
        {"head_branch": "feature"},
        {"head_repository": {"full_name": "other/xcagi", "id": 9}},
        {"repository": {"full_name": REPO, "id": 7}},
        {"head_repository": {}},
        {"conclusion": "cancelled"},
    ],
)
def test_release_source_identity_and_cancellation_do_not_dispatch(change):
    run = {**RUN, **change}
    d = fr.evaluate(workflow=run["name"], run_id=15, repo=REPO, get=get_source(run), event_run=run)
    assert d.action in {fr.BLOCK, fr.SKIP}
    write = Mock()
    if d.action == fr.BLOCK:
        with pytest.raises(ValueError):
            native.retry(run, REPO, get_source(run), write)
    else:
        assert native.retry(run, REPO, get_source(run), write) == "skipped"
    write.assert_not_called()


def test_stale_release_is_not_a_recovery_or_retry():
    d = fr.evaluate(
        workflow=RUN["name"], run_id=15, repo=REPO, get=get_source(head="b" * 40), event_run=RUN
    )
    assert (d.action, d.disposition) == (fr.SKIP, "superseded")
    write = Mock()
    assert native.retry(RUN, REPO, get_source(head="b" * 40), write) == "skipped"
    write.assert_not_called()


@pytest.mark.parametrize(
    "latest_status,latest_conclusion,expected",
    [
        ("completed", "failure", True),
        ("in_progress", None, False),
        ("completed", "success", False),
        ("completed", "cancelled", False),
    ],
)
def test_periodic_release_failure_backstop_only_actual_latest_failure(
    monkeypatch, latest_status, latest_conclusion, expected
):
    newer = {
        **RUN,
        "id": 16,
        "created_at": "2026-11-01T11:00:00Z",
        "status": latest_status,
        "conclusion": latest_conclusion,
    }

    def get(path, params):
        if path.endswith("/branches/main"):
            return 200, {"commit": {"sha": SHA}}
        if path.endswith("/actions/workflows/build-all-packages.yml/runs"):
            return 200, {"workflow_runs": [RUN, newer]}
        raise AssertionError(path)

    monkeypatch.setattr(heal, "_github_getter", lambda token, repo: get)
    main = Mock(return_value=0)
    monkeypatch.setattr(heal, "main", main)
    assert heal.scan_release_build("synthetic-test-token", REPO, dry_run=True) == 0
    assert main.call_count == int(expected)
    if expected:
        assert main.call_args.args[0] == [
            "--run-id",
            "16",
            "--workflow",
            "Build All Packages",
            "--branch",
            "main",
            "--head-repo",
            REPO,
            "--dry-run",
        ]


def test_release_incident_retains_original_owner_and_no_publish_instruction():
    response = Mock(status_code=201)
    response.json.return_value = {"html_url": "https://github.com/fixture/xcagi/issues/42"}
    client = Mock()
    client.post.return_value = response
    result = heal.create_remediation_issue(
        run_id=15,
        workflow="Build All Packages",
        branch="main",
        head_repo=REPO,
        fingerprint="f" * 64,
        log_excerpt="synthetic compiler failure",
        errors=[],
        token="synthetic-test-token",
        repo=REPO,
        client=client,
        markers=["Self-Heal-Workflow: `7@.github/workflows/build-all-packages.yml`"],
    )
    assert result.endswith("/42")
    body = client.post.call_args.kwargs["json"]["body"]
    assert "Release-Owner: `deploy-release-officer`" in body
    assert "不得重跑发布流水线、执行发布或替换现有签名制品" in body
    assert "Run ID: `15`" in body


def test_original_workflow_watches_build_not_publish_and_scheduled_backstop():
    from pathlib import Path

    yaml = (
        Path(__file__).resolve().parents[3] / ".github/workflows/fhd-ai-self-heal.yml"
    ).read_text()
    listener = next(line for line in yaml.splitlines() if "workflows:" in line)
    assert "Build All Packages" in listener
    assert "Publish Release" not in listener
    assert "--scan-release-build" in yaml
