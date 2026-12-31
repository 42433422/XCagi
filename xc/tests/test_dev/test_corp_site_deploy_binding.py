"""Source-only checks for the existing protected corp website deployment binding."""

from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[3] / ".github/workflows"


def _workflow(name):
    return yaml.load(
        (WORKFLOWS / name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader
    )


def test_corp_website_uses_the_existing_production_host_and_credential_binding():
    site = _workflow("corp-site-deploy.yml")
    release = _workflow("publish-release.yml")
    job = site["jobs"]["deploy"]
    step = job["steps"][0]
    binding = step["with"]
    assert job["environment"] == "production"
    assert step["uses"] == "appleboy/ssh-action@v1.2.5"
    assert binding["host"] == "${{ vars.FHD_PUSH_HOST }}"
    assert binding["key"] == "${{ secrets.FHD_PUSH_SSH_KEY || secrets.SERVER_SSH_KEY }}"
    assert binding["username"] == "root"
    shared = [
        s["env"]
        for j in release["jobs"].values()
        if j.get("environment") == "production"
        for s in j.get("steps", [])
        if "FHD_PUSH_SSH_KEY_RAW" in s.get("env", {})
    ]
    assert shared
    for existing in shared:
        assert existing["FHD_PUSH_SSH_KEY_RAW"] == binding["key"]
        assert existing["FHD_PUSH_HOST"].startswith("${{ vars.FHD_PUSH_HOST || ")
        assert existing["FHD_PUSH_USER"] == "${{ secrets.FHD_PUSH_USER || 'root' }}"
    assert site["permissions"] == {"contents": "read"}


def test_website_publish_is_only_the_protected_main_not_a_caller_selected_target():
    site = _workflow("corp-site-deploy.yml")
    branch = site["on"]["workflow_dispatch"]["inputs"]["branch"]
    assert branch["type"] == "choice" and branch["options"] == ["main"]
    assert branch["default"] == "main"
    gate = " ".join(site["jobs"]["deploy"]["if"].split())
    assert gate == (
        "github.repository == '42433422/XCagi' && github.repository_id == '1484367460' && "
        "github.ref == 'refs/heads/main' && github.ref_protected == true && "
        "(github.event_name == 'workflow_dispatch' || github.event_name == 'repository_dispatch' || vars.XCMAX_AUTO_SITE_DEPLOY == 'true') && "
        "(github.event_name != 'workflow_dispatch' || (github.event.inputs.branch || 'main') == 'main') && "
        "(github.event_name != 'repository_dispatch' || (github.event.client_payload.branch || 'main') == 'main')"
    )
    script = site["jobs"]["deploy"]["steps"][0]["with"]["script"]
    assert "\nBRANCH=main\n" in script
    assert "github.event.inputs.branch" not in script
    assert "github.event.client_payload.branch" not in script
    assert "vars.XCMAX_GIT_BRANCH" not in script
    assert "secrets." not in script


def test_website_publish_preserves_static_publication_and_release_pointer_boundaries():
    script = _workflow("corp-site-deploy.yml")["jobs"]["deploy"]["steps"][0]["with"][
        "script"
    ]
    assert "flock -w 60 8" in script
    assert "preserving release-managed download-release.json" in script
    assert "preserving release-managed download-windows-hotfix.json" in script
    assert script.index("flock -w 60 8") < script.index('LIVE_SITE="$(readlink')
    assert "systemctl reload nginx" in script
    assert "systemctl restart" not in script
