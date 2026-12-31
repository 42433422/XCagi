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

def test_push_plan_classifies_public_mod_and_existing_changelog_without_authorizing(
    repository, monkeypatch
):
    import sys

    root = repository / MOD
    manifest = json.loads((root / "manifest.json").read_text())
    manifest.update(public_listing=True, scope="global", artifact="mod")
    (root / "manifest.json").write_text(json.dumps(manifest))
    (repository / "xc/config").mkdir()
    (repository / "xc/config/duty_roster.json").write_text("{}")
    (repository / "xc/CHANGELOG.md").write_text("## Unreleased\n")
    base = commit_main(repository, "existing public mod")
    update_mod(repository)
    (repository / "xc/CHANGELOG.md").write_text("## Unreleased\n- UI correction\n")
    sha = commit_main(repository, "same host frontend plus changelog")
    output = repository / "source-plan.json"
    monkeypatch.chdir(repository)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "mod_publish_plan",
            "--source-sha",
            sha,
            "--base-sha",
            base,
            "--repository",
            "fixture/xcagi",
            "--public-only",
            "--plan-only",
            "--output",
            str(output),
        ],
    )
    assert plan.main() == 0
    report = json.loads(output.read_text())
    assert report["host_hotfix"]["status"] == "candidate_only"
    assert (
        report["plan_only"] is True
        and report["host_hotfix"]["release_authorized"] is False
    )
    assert report["include"] == [{"id": "host-one", "source": MOD, "version": "1.0.1"}]


def test_nonregular_ui_file_and_employee_pack_are_not_hotfix_candidates(repository):
    base = update_mod(repository)
    (repository / MOD / "frontend/link.js").symlink_to("index.vue")
    sha = commit_main(repository, "synthetic nonregular frontend")
    result = plan.host_hotfix_scope(repository, sha, base)
    assert result["status"] == "requires_full_release_or_review"
    assert f"non_regular_mod_file:{MOD}/frontend/link.js" in result["blocking_reasons"]
    base = sha
    root = repository / "xc/mods_admin/_employees/admin-one"
    manifest = json.loads((root / "manifest.json").read_text())
    manifest["version"] = "1.0.1"
    (root / "manifest.json").write_text(json.dumps(manifest))
    (root / "frontend").mkdir()
    (root / "frontend/index.js").write_text("// fixture")
    sha = commit_main(repository, "employee package not ordinary Mod")
    assert (
        plan.host_hotfix_scope(repository, sha, base)["status"]
        == "requires_full_release_or_review"
    )


def test_explicit_public_hotfix_rejects_nonpublic_candidate(repository, monkeypatch):
    import sys

    (repository / "xc/config").mkdir()
    (repository / "xc/config/duty_roster.json").write_text("{}")
    base = commit_main(repository, "existing private module")
    update_mod(repository)
    sha = commit_main(repository, "private UI update")
    output = repository / "source-plan.json"
    monkeypatch.chdir(repository)
    monkeypatch.setattr(sys, "argv", ["mod_publish_plan", "--source-sha", sha, "--base-sha", base,
        "--repository", "fixture/xcagi", "--public-only", "--plan-only", "--host-hotfix-plan", "--output", str(output)])
    assert plan.main() == 1
    result = json.loads(output.read_text())
    assert result["include"] == [] and result["host_hotfix"]["release_authorized"] is False
    assert "not_all_sources_are_eligible_public_mods" in result["host_hotfix"]["blocking_reasons"]
