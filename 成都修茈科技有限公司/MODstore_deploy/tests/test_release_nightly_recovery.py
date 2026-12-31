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
