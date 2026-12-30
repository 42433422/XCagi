import json

import pytest

from tests.test_dev.test_mod_publish_plan import commit_main, git, plan
from tests.test_dev.test_mod_publish_plan import repository as repository

MOD = "xc/mods/host-one"


def update_mod(repository):
    base = git(repository, "rev-parse", "HEAD")
    root = repository / MOD
    manifest = json.loads((root / "manifest.json").read_text())
    manifest["version"] = "1.0.1"
    (root / "manifest.json").write_text(json.dumps(manifest))
    path = root / "frontend/index.vue"
    path.parent.mkdir(parents=True)
    path.write_text("<template>Fix</template>")
    return base


def test_only_existing_versioned_frontend_mod_is_a_plan_not_release(repository):
    base = update_mod(repository)
    sha = commit_main(repository, "synthetic hotfix")
    result = plan.host_hotfix_scope(repository, sha, base)
    assert result["status"] == "candidate_only" and result["sources"] == [MOD]
    assert (
        result["release_authorized"] is False
        and result["requires_user_update_confirmation"] is True
    )
    assert (
        result["requires_signed_package"] is True
        and result["requires_installed_host_identity"] is True
    )
    assert [(r["id"], r["version"]) for r in plan.discover(repository, sha, base_sha=base)] == [
        ("host-one", "1.0.1")
    ]


@pytest.mark.parametrize(
    "path",
    [
        "xc/app/application/core.py",
        "xc/packages/xcagi_core/src/lib.rs",
        "xc/alembic/versions/schema.py",
        MOD + "/backend/migrations/001.py",
        MOD + "/frontend/native/client.dll",
        MOD + "/backend/worker.py",
    ],
)
def test_native_database_backend_or_nonmod_changes_need_full_release(repository, path):
    base = update_mod(repository)
    file = repository / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("synthetic fixture")
    sha = commit_main(repository, "mixed hotfix")
    result = plan.host_hotfix_scope(repository, sha, base)
    assert result["status"] == "requires_full_release_or_review"
    assert result["release_authorized"] is False and result["blocking_reasons"]


def test_manifest_authority_change_cannot_use_same_host_hotfix(repository):
    base = update_mod(repository)
    file = repository / MOD / "manifest.json"
    value = json.loads(file.read_text())
    value["permissions"] = ["new-permission"]
    file.write_text(json.dumps(value))
    sha = commit_main(repository, "authority changes")
    result = plan.host_hotfix_scope(repository, sha, base)
    assert result["status"] == "requires_full_release_or_review"
    assert result["blocking_reasons"] == ["manifest_requires_compatibility_review:" + MOD]


def test_cli_hotfix_report_requires_plan_only_and_never_authorizes(repository, monkeypatch):
    import sys

    base = update_mod(repository)
    sha = commit_main(repository, "host hotfix")
    output = repository / "plan.json"
    monkeypatch.chdir(repository)
    args = [
        "mod_publish_plan",
        "--source-sha",
        sha,
        "--base-sha",
        base,
        "--repository",
        "fixture/xcagi",
        "--host-hotfix-plan",
        "--output",
        str(output),
    ]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(ValueError, match="plan-only"):
        plan.main()
    assert not output.exists()
    monkeypatch.setattr(sys, "argv", args + ["--plan-only"])
    assert plan.main() == 0
    result = json.loads(output.read_text())
    assert result["plan_only"] is True and result["host_hotfix"]["release_authorized"] is False
    assert result["include"][0]["id"] == "host-one"
