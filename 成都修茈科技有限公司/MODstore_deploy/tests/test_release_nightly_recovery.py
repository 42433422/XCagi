from datetime import UTC, datetime, timedelta
import base64
import hashlib

import pytest

from modstore_server.release_train_digest import inspect_nightly_release

NOW = datetime(2026, 12, 31, 0, 30, tzinfo=UTC)
VERSION = "1.0.2.7"
REPO = "42433422/XCagi"


def run(rid, sha, *, hours=0, status="in_progress", conclusion=None, message="recovery", repo=REPO):
    return {
        "id": rid,
        "head_sha": sha,
        "head_branch": "main",
        "event": "workflow_dispatch",
        "path": ".github/workflows/build-all-packages.yml",
        "head_repository": {"full_name": repo},
        "head_commit": {"message": message},
        "created_at": (NOW - timedelta(hours=hours)).isoformat(),
        "updated_at": NOW.isoformat(),
        "run_attempt": 1,
        "status": status,
        "conclusion": conclusion,
    }


def version_item(version):
    path = "xc/VERSION.md"
    data = f"| **XCAGI 稳定产品版本** | `{version}` |".encode()
    return {
        "type": "file",
        "path": path,
        "encoding": "base64",
        "size": len(data),
        "content": base64.b64encode(data).decode(),
        "sha": hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest(),
    }


@pytest.mark.parametrize(
    "outcome", ["running", "success", "different", "foreign", "bad-blob", "old-pointer"]
)
def test_nightly_follows_only_same_version_trusted_recovery(outcome):
    old = run(
        1,
        "a" * 40,
        hours=4,
        status="completed",
        conclusion="cancelled",
        message=f"chore(release): nightly candidate {VERSION} from daily changelog",
    )
    recovered = run(
        2,
        "b" * 40,
        hours=1,
        status="completed" if outcome in {"success", "old-pointer"} else "in_progress",
        conclusion="success" if outcome in {"success", "old-pointer"} else None,
        repo="fork/XCagi" if outcome == "foreign" else REPO,
    )
    calls = []

    def fetch(path, params):
        calls.append((path, params))
        assert path.startswith(f"/repos/{REPO}/")
        if path.endswith("/contents/xc/VERSION.md"):
            item = version_item(
                "1.0.2.8"
                if params["ref"] == recovered["head_sha"] and outcome == "different"
                else VERSION
            )
            if outcome == "bad-blob" and params["ref"] == recovered["head_sha"]:
                item["sha"] = "0" * 40
            return item
        if path.endswith("/jobs"):
            rid = int(path.split("/")[-2])
            selected = old if rid == old["id"] else recovered
            return {
                "total_count": 1,
                "jobs": [
                    dict(
                        name="macOS arm64",
                        status=selected["status"],
                        conclusion=selected["conclusion"],
                        head_sha=selected["head_sha"],
                        run_id=rid,
                        run_attempt=1,
                    )
                ],
            }
        assert path.endswith("/workflows/build-all-packages.yml/runs")
        return {"workflow_runs": [recovered, old]}

    def read_manifest(url):
        assert url in (
            "https://xiu-ci.com/download-release.json",
            f"https://xiu-ci.com/xcagi-v{VERSION}/manifest.json",
        )
        selected = old if outcome == "old-pointer" else recovered
        return dict(
            version=VERSION,
            download_version=VERSION,
            release_ready=True,
            git_sha=selected["head_sha"],
            build_workflow_run_id=selected["id"],
        )

    if outcome == "bad-blob":
        with pytest.raises(ValueError, match="blob mismatch"):
            inspect_nightly_release(fetch, NOW, read_manifest)
        assert not any(path.endswith("/jobs") for path, _ in calls)
        return
    report = inspect_nightly_release(fetch, NOW, read_manifest)
    expected = {
        "running": (2, "building"),
        "success": (2, "manifest_matched"),
        "different": (1, "build_blocked"),
        "foreign": (1, "build_blocked"),
        "old-pointer": (2, "awaiting_publication"),
    }[outcome]
    assert report["ref"] == f"{expected[0]}:1"
    assert report["state"] == expected[1]
    assert report["version"] == VERSION
    if outcome == "foreign":
        assert not any(params.get("ref") == recovered["head_sha"] for _, params in calls)


def test_marker_must_match_immutable_source_version():
    nightly = run(
        1,
        "a" * 40,
        hours=4,
        message=f"chore(release): nightly candidate {VERSION} from daily changelog",
    )

    def fetch(path, params):
        if path.endswith("/contents/xc/VERSION.md"):
            return version_item("1.0.2.8")
        assert not path.endswith("/jobs")
        return {"workflow_runs": [nightly]}

    with pytest.raises(ValueError, match="marker disagrees"):
        inspect_nightly_release(fetch, NOW, lambda _: pytest.fail("manifest not authoritative"))


@pytest.mark.parametrize(
    "anchor_status,anchor_conclusion,expected",
    [("in_progress", None, "build_overdue"), ("completed", "success", "manifest_matched")],
)
def test_running_or_successful_anchor_is_not_displaced(anchor_status, anchor_conclusion, expected):
    anchor = run(
        1,
        "a" * 40,
        hours=4,
        status=anchor_status,
        conclusion=anchor_conclusion,
        message=f"chore(release): nightly candidate {VERSION} from daily changelog",
    )
    later = run(2, "b" * 40, hours=1, status="completed", conclusion="failure")
    calls = []

    def fetch(path, params):
        calls.append((path, params))
        if path.endswith("/contents/xc/VERSION.md"):
            assert params == {"ref": anchor["head_sha"]}
            return version_item(VERSION)
        if path.endswith("/jobs"):
            assert path.endswith("/runs/1/jobs")
            return {
                "total_count": 1,
                "jobs": [
                    dict(
                        name="macOS arm64",
                        status=anchor_status,
                        conclusion=anchor_conclusion,
                        head_sha=anchor["head_sha"],
                        run_id=1,
                        run_attempt=1,
                    )
                ],
            }
        return {"workflow_runs": [later, anchor]}

    report = inspect_nightly_release(
        fetch,
        NOW,
        lambda _: dict(
            version=VERSION,
            download_version=VERSION,
            release_ready=True,
            git_sha=anchor["head_sha"],
            build_workflow_run_id=1,
        ),
    )
    assert report["ref"] == "1:1" and report["state"] == expected
    assert not any(params.get("ref") == later["head_sha"] for _, params in calls)


@pytest.mark.parametrize(
    "case,expected",
    [
        ("download-only", "signed_feed_missing"),
        ("missing-pointer", "feed_pointer_missing"),
        ("mismatched-signature", "feed_metadata_unverified"),
        ("wrong-build", "feed_metadata_unverified"),
        ("stable", "metadata_present_pending_client_acceptance"),
        ("stable-drift", "feed_metadata_unverified"),
        ("metadata-only", "metadata_present_pending_client_acceptance"),
    ],
)
def test_official_download_is_not_desktop_same_version_update_acceptance(case, expected):
    from modstore_server.release_train_digest import inspect_desktop_ota

    sha = "a" * 40
    evidence = {"version": VERSION, "sha": sha, "ref": "42:1"}
    origin = f"https://xiu-ci.com/xcagi-v{VERSION}"
    signature = "ed25519:" + base64.b64encode(b"fixture".ljust(64, b"0")).decode()
    manifest = {
        "version": VERSION,
        "git_sha": sha,
        "release_ready": True,
        "build_workflow_run_id": 42,
        "channels": {"official_download": {"base_url": origin}},
        "update_metadata_signatures": {},
    }
    if case != "download-only":
        manifest["channels"]["auto_update"] = {"base_url": origin}
        manifest["update_metadata_signatures"] = {"win": signature, "mac": signature}
    stable = "https://xiu-ci.com/releases/stable"
    if case == "stable":
        manifest["channels"]["auto_update"]["base_url"] = stable
    calls = []

    def read_feed(url):
        calls.append(url)
        if case == "stable-drift" and url.startswith(stable):
            return "wrong"
        if case == "missing-pointer":
            return None
        return (
            f"productVersion: {VERSION}\nbuildSha: {sha if case != 'wrong-build' else 'b'*40}\n"
            f"releaseId: xcagi-{VERSION}-{sha}\nsignature: "
            + ("wrong" if case == "mismatched-signature" else signature)
        )

    frozen = f"https://xiu-ci.com/releases/builds/{VERSION}/{sha}/manifest.json"
    url = frozen if case == "stable" else f"{origin}/manifest.json"
    result = inspect_desktop_ota({url: manifest}.__getitem__, read_feed, evidence, {"manifest_url": url})
    assert result["state"] == expected
    if case == "download-only":
        assert result["official_download_ready"] is True and calls == []
    if case in {"metadata-only", "stable"}:
        assert {f"{stable}/enterprise/latest.yml", f"{stable}/enterprise/latest-mac.yml"} <= set(calls)
        if case == "metadata-only":
            assert {f"{origin}/enterprise/latest.yml", f"{origin}/enterprise/latest-mac.yml"} <= set(calls)
        assert "accepted" not in result["state"]


def test_officer_queues_missing_ota_instead_of_reporting_all_delivery_complete(monkeypatch):
    from modstore_server import employee_autonomy_service, release_train_digest, release_convergence

    sha = "a" * 40
    # The currently published build is not the newer in-progress nightly candidate.
    monkeypatch.setattr(
        release_train_digest,
        "inspect_nightly_release",
        lambda *_: pytest.fail("independent check must not depend on nightly"),
    )
    calls = []

    def fetch(url):
        calls.append(url)
        return {
            "download_version": VERSION,
            "version": VERSION,
            "git_sha": sha,
            "release_ready": True,
            "build_workflow_run_id": 42,
            "channels": {"official_download": {}},
            "update_metadata_signatures": {},
        }

    monkeypatch.setattr(release_convergence, "_fetch_json", fetch)
    receipts = []

    def enqueue(**kwargs):
        receipts.append(kwargs)
        return {"ok": True, "created": 1}

    monkeypatch.setattr(employee_autonomy_service, "enqueue_daily_brief_todos", enqueue)
    result = release_train_digest.monitor_officer_desktop_ota()
    assert result["state"] == "desktop_ota_followup"
    assert result["published"]["sha"] == sha
    assert calls == [
        "https://xiu-ci.com/download-release.json",
        f"https://xiu-ci.com/xcagi-v{VERSION}/manifest.json",
    ]
    assert result["desktop_ota"]["state"] == "signed_feed_missing"
    assert receipts[0]["owner_employee_id"] == "deploy-release-officer"
    assert "保持自动更新关闭" in receipts[0]["todo_markdown"]
