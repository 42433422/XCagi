from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

import modstore_server.models as models
from modstore_server.release_convergence import _remote_sources, build_release_convergence


@pytest.fixture
def release(tmp_path, monkeypatch):
    monkeypatch.setattr(models, "_engine", None)
    monkeypatch.setattr(models, "_SessionFactory", None)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("MODSTORE_DB_PATH", str(tmp_path / "convergence.sqlite"))
    models.init_db()
    sha, version = "a" * 40, "1.2.3.4"
    release_id = f"xcagi-{version}-{sha}"
    device_id = "fictional-device-0001"
    monkeypatch.setenv("XCMAX_RELEASE_SHA", sha)
    monkeypatch.setenv("XCMAX_PRODUCT_VERSION", version)
    monkeypatch.setenv("XCMAX_REQUIRED_INSTALLATION_IDS", device_id)
    monkeypatch.setenv("XCMAX_FHD_HEALTH_URL", "https://fhd.invalid/health")
    identity = dict(git_sha=sha, release_id=release_id)
    market = dict(identity, artifact_sha256="c" * 64)
    admin = dict(
        identity,
        status="healthy",
        runtime={"status": "healthy", "blockers": []},
        build=dict(
            identity,
            product_version=version,
            artifact_sha256="d" * 64,
            admin_console_git_sha=sha,
            admin_console_sha256="e" * 64,
        ),
    )
    manifest = dict(identity, version=version, release_ready=True)
    monkeypatch.setattr("modstore_server.release_convergence.health_payload", lambda: market)
    monkeypatch.setattr(
        "modstore_server.release_convergence._purchased_plan_rows",
        lambda _db, kind: [SimpleNamespace(user_id=7)] if kind == "permanent" else [],
    )
    factory = models.get_session_factory()
    with factory() as session:
        session.add(models.User(id=7, username="convergence-user-7", password_hash="x"))
        session.flush()
        receipt = models.UpdateInstallationReceipt(
            user_id=7,
            installation_id=device_id,
            idempotency_key="installation-receipt-0001",
            channel="stable",
            platform="win32",
            target_version=version,
            target_build_sha=sha,
            installed_version=version,
            installed_build_sha=sha,
            status="installed",
            source="desktop_ota",
            reported_at=datetime(2026, 9, 4),
        )
        session.add(receipt)
        session.commit()

        def read(url):
            if "github" in url:
                return {"sha": sha}
            return admin if url == "https://fhd.invalid/health" else manifest

        def check(feed_version=version):
            feed = f"productVersion: {feed_version}\nbuildSha: {sha}\nreleaseId: {release_id}\n"
            return build_release_convergence(
                session,
                now=datetime(2026, 9, 4, 8, tzinfo=UTC),
                json_fetcher=read,
                text_fetcher=lambda _url: feed,
            )

        yield SimpleNamespace(
            check=check,
            admin=admin,
            market=market,
            manifest=manifest,
            receipt=receipt,
            session=session,
        )
    models.get_engine().dispose()


def test_release_convergence_requires_every_source_and_device(release):
    result = release.check()
    assert result["converged"] is True and not result["blockers"]
    assert result["active_purchased_accounts"] == 1
    assert {
        row["name"]: row["artifact_sha256"] for row in result["sources"] if "artifact_sha256" in row
    } == {"modstore_production": "c" * 64, "fhd_production": "d" * 64}
    assert "fictional-device-0001" not in str(result)
    assert any(
        r["name"].startswith("device-") and r["status"] == "matched" for r in result["sources"]
    )


def test_unreported_active_account_is_a_blocker(release):
    release.session.delete(release.receipt)
    release.session.flush()
    result = release.check()
    assert not result["converged"]
    assert any(b.startswith("account-") and "unavailable" in b for b in result["blockers"])


def test_stale_or_revoked_device_cannot_disappear_from_required_denominator(release):
    release.receipt.reported_at = datetime(2026, 9, 1)
    for status, reason in [
        ("installed", "installation_receipt_stale_or_device_offline"),
        ("revoked", "latest_receipt_revoked"),
    ]:
        release.receipt.status = status
        result = release.check()
        assert not result["converged"]
        device = next(r for r in result["sources"] if r["name"].startswith("device-"))
        assert device["status"] == "unavailable" and device["reason"] == reason


def test_same_commit_is_not_enough(release):
    release.receipt.installed_version = "1.2.3.3"
    release.admin["build"]["admin_console_git_sha"] = "b" * 40
    release.market["artifact_sha256"] = ""
    release.manifest["version"] = "1.2.3.3"
    result = release.check(feed_version="1.2.3.3")
    matched = [r["name"] for r in result["sources"] if r["status"] == "matched"]
    assert matched == ["origin_main"] and len(result["sources"]) == 7
    assert not result["converged"]


def test_no_default_release_version(monkeypatch):
    monkeypatch.delenv("XCMAX_PRODUCT_VERSION", raising=False)
    assert build_release_convergence(None, expected_sha="a" * 40)["state"] == "unconfigured"


@pytest.mark.parametrize(
    ("override", "reported_sha", "expected_status"),
    [
        (None, "a" * 40, "matched"),
        (None, "b" * 40, "drifted"),
        (None, "", "unavailable"),
        ("https://trusted.invalid/current-main", "a" * 40, "matched"),
    ],
)
def test_origin_main_reads_current_repository(monkeypatch, override, reported_sha, expected_status):
    canonical = "https://api.github.com/repos/42433422/XCagi/commits/main"
    expected_url = override or canonical
    if override is None:
        monkeypatch.delenv("XCMAX_ORIGIN_MAIN_API_URL", raising=False)
    else:
        monkeypatch.setenv("XCMAX_ORIGIN_MAIN_API_URL", override)
    seen = []

    def json_fetcher(url):
        seen.append(url)
        return {"sha": reported_sha if url == expected_url else ""}

    rows = _remote_sources(
        "a" * 40, "release-test", "1.2.3.4", json_fetcher=json_fetcher, text_fetcher=lambda _url: ""
    )
    origin = next(row for row in rows if row["name"] == "origin_main")
    assert seen[0] == expected_url
    assert origin["status"] == expected_status


@pytest.mark.parametrize("field,value", [
    ("channel", "staging"), ("target_version", "1.2.3.3"), ("target_build_sha", "f" * 40),
])
def test_stable_receipt_must_target_this_release(release, field, value):
    setattr(release.receipt, field, value)
    result = release.check()
    assert not result["converged"]
    assert any(row.get("reason") == "installation_target_mismatch" for row in result["sources"])


def test_degraded_runtime_is_not_converged_even_without_explicit_blocker(release):
    release.admin["runtime"]["status"] = "degraded"
    assert not release.check()["converged"]
