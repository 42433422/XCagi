"""Employee scheduler discovery, state transitions and timing contracts."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest

from app.application.employee_runtime import scheduler as mod


def test_truthy_empty_string_returns_default():
    # raw is a whitespace-only string → strip() → "" → branch 47→48
    assert mod._truthy("   ", default=True) is True
    assert mod._truthy("   ", default=False) is False


def test_next_daily_run_future_candidate_no_add():
    tz = ZoneInfo("UTC")
    # Set 'now' to 06:00 and candidate to 08:15 (future) → branch NOT taken
    now = datetime(2024, 1, 15, 6, 0, 0, tzinfo=tz)
    result = mod._next_daily_run(now, hour=8, minute=15)
    assert result.day == 15  # same day
    assert result.hour == 8


def test_to_dict_state_not_running_not_disabled_scheduled():
    job = _timed_job("j1", next_run_at=datetime(2099, 1, 1, tzinfo=ZoneInfo("UTC")))
    d = job.to_dict()
    assert d["state"] == "scheduled"


def test_to_dict_state_not_running_not_disabled_stopped():
    job = _timed_job("j2", next_run_at=None)
    d = job.to_dict()
    assert d["state"] == "stopped"


def test_to_dict_state_retrying():
    job = _timed_job("j3", next_retry_at=datetime(2099, 1, 1, tzinfo=ZoneInfo("UTC")))
    d = job.to_dict()
    assert d["state"] == "retrying"


def test_employees_root_env_var_valid_dir(tmp_path: Path):
    with patch.dict("os.environ", {"MODSTORE_EMPLOYEES_ROOT": str(tmp_path)}):
        result = mod._employees_root()
    assert result == tmp_path


def test_employees_root_env_var_not_a_dir(tmp_path: Path):
    non_dir = tmp_path / "not_a_dir.txt"
    non_dir.write_text("x")

    mock_mgr = MagicMock()
    mock_mgr.all_mods_roots.return_value = []
    mock_mgr.mods_root = None

    with (
        patch.dict("os.environ", {"MODSTORE_EMPLOYEES_ROOT": str(non_dir)}),
        patch(
            "app.infrastructure.mods.mod_manager.get_mod_manager",
            return_value=mock_mgr,
        ),
    ):
        result = mod._employees_root()
    assert result is None


def test_employees_root_no_env_mod_manager_all_mods_roots_empty(tmp_path: Path):
    mock_mgr = MagicMock()
    mock_mgr.all_mods_roots.return_value = []
    # mods_root is a real dir that contains no _employees subdir
    mock_mgr.mods_root = str(tmp_path)

    with (
        patch.dict("os.environ", {"MODSTORE_EMPLOYEES_ROOT": ""}),
        patch(
            "app.infrastructure.mods.mod_manager.get_mod_manager",
            return_value=mock_mgr,
        ),
    ):
        result = mod._employees_root()
    # _employees dir doesn't exist under tmp_path, so returns None
    assert result is None


def test_employees_root_no_env_mod_manager_mods_root_none():
    mock_mgr = MagicMock()
    mock_mgr.all_mods_roots.return_value = []
    mock_mgr.mods_root = None

    with (
        patch.dict("os.environ", {"MODSTORE_EMPLOYEES_ROOT": ""}),
        patch(
            "app.infrastructure.mods.mod_manager.get_mod_manager",
            return_value=mock_mgr,
        ),
    ):
        result = mod._employees_root()
    assert result is None


def test_employees_root_employees_dir_exists(tmp_path: Path):
    employees_dir = tmp_path / "_employees"
    employees_dir.mkdir()

    mock_mgr = MagicMock()
    mock_mgr.all_mods_roots.return_value = [str(tmp_path)]

    with (
        patch.dict("os.environ", {"MODSTORE_EMPLOYEES_ROOT": ""}),
        patch(
            "app.infrastructure.mods.mod_manager.get_mod_manager",
            return_value=mock_mgr,
        ),
    ):
        result = mod._employees_root()
    assert result == employees_dir


def test_employees_root_mod_manager_import_error():
    with (
        patch.dict("os.environ", {"MODSTORE_EMPLOYEES_ROOT": ""}),
        patch(
            "app.infrastructure.mods.mod_manager.get_mod_manager",
            side_effect=ImportError("no mod_manager"),
        ),
    ):
        result = mod._employees_root()
    assert result is None


def test_employees_root_all_mods_roots_raises():
    mock_mgr = MagicMock()
    mock_mgr.all_mods_roots.side_effect = OSError("boom")
    mock_mgr.mods_root = None

    with (
        patch.dict("os.environ", {"MODSTORE_EMPLOYEES_ROOT": ""}),
        patch(
            "app.infrastructure.mods.mod_manager.get_mod_manager",
            return_value=mock_mgr,
        ),
    ):
        result = mod._employees_root()
    assert result is None


def test_employees_root_loop_mods_root_empty_string(tmp_path: Path):
    employees_dir = tmp_path / "_employees"
    employees_dir.mkdir()

    mock_mgr = MagicMock()
    # First entry is empty, second is valid
    mock_mgr.all_mods_roots.return_value = ["", str(tmp_path)]

    with (
        patch.dict("os.environ", {"MODSTORE_EMPLOYEES_ROOT": ""}),
        patch(
            "app.infrastructure.mods.mod_manager.get_mod_manager",
            return_value=mock_mgr,
        ),
    ):
        result = mod._employees_root()
    assert result == employees_dir


def test_parse_manifest_schedule_non_dict_manifest():
    assert mod._parse_manifest_schedule("not a dict") is None
    assert mod._parse_manifest_schedule(None) is None
    assert mod._parse_manifest_schedule([]) is None


def test_parse_manifest_schedule_no_schedule_key():
    manifest = {
        "employee_config_v2": {
            "metadata": {
                # no 'schedule' key
            }
        }
    }
    assert mod._parse_manifest_schedule(manifest) is None

    manifest2 = {
        "employee_config_v2": {
            "metadata": {
                "schedule": "not_a_dict",  # non-dict schedule
            }
        }
    }
    assert mod._parse_manifest_schedule(manifest2) is None


def test_parse_manifest_schedule_enabled_false():
    manifest = {
        "employee_config_v2": {
            "metadata": {
                "schedule": {"enabled": False, "hour": 9, "minute": 0},
            }
        }
    }
    assert mod._parse_manifest_schedule(manifest) is None


def test_parse_manifest_schedule_enabled_true():
    manifest = {
        "employee_config_v2": {
            "metadata": {
                "schedule": {"enabled": True, "hour": 9, "minute": 0, "task": "do it"},
            }
        }
    }
    result = mod._parse_manifest_schedule(manifest)
    assert result is not None
    assert result["hour"] == 9


def test_job_from_manifest_no_schedule():
    manifest = {"id": "emp1"}  # no schedule block
    tz = ZoneInfo("UTC")
    result = mod._job_from_manifest("emp1", manifest, tz)
    assert result is None


def test_job_from_manifest_with_schedule():
    manifest = {
        "id": "emp1",
        "employee_config_v2": {
            "metadata": {
                "schedule": {"enabled": True, "hour": 9, "minute": 30, "task": "run"},
            }
        },
    }
    tz = ZoneInfo("UTC")
    result = mod._job_from_manifest("emp1", manifest, tz)
    assert result is not None
    assert result.employee_id == "emp1"


def test_discover_manifest_jobs_root_none():
    with patch.object(mod, "_employees_root", return_value=None):
        result = mod._discover_manifest_jobs()
    assert result == {}


def test_discover_manifest_jobs_non_dir_child(tmp_path: Path):
    # Create a file (not dir) in the root
    (tmp_path / "readme.txt").write_text("hello")

    with patch.object(mod, "_employees_root", return_value=tmp_path):
        result = mod._discover_manifest_jobs()
    assert result == {}


def test_discover_manifest_jobs_json_error(tmp_path: Path):
    emp_dir = tmp_path / "emp1"
    emp_dir.mkdir()
    (emp_dir / "manifest.json").write_text("{ invalid json }")

    with patch.object(mod, "_employees_root", return_value=tmp_path):
        result = mod._discover_manifest_jobs()
    assert result == {}


def test_discover_manifest_jobs_non_dict_data(tmp_path: Path):
    emp_dir = tmp_path / "emp1"
    emp_dir.mkdir()
    (emp_dir / "manifest.json").write_text(json.dumps([1, 2, 3]))

    with patch.object(mod, "_employees_root", return_value=tmp_path):
        result = mod._discover_manifest_jobs()
    assert result == {}


def test_discover_manifest_jobs_per_emp_env_flag_disabled(tmp_path: Path):
    emp_dir = tmp_path / "myworker"
    emp_dir.mkdir()
    manifest = {
        "id": "myworker",
        "employee_config_v2": {
            "metadata": {
                "schedule": {"enabled": True, "hour": 8, "minute": 0},
            }
        },
    }
    (emp_dir / "manifest.json").write_text(json.dumps(manifest))

    env_key = "MODSTORE_EMPLOYEE_CRON_MYWORKER_ENABLED"
    with (
        patch.object(mod, "_employees_root", return_value=tmp_path),
        patch.dict("os.environ", {env_key: "false"}),
    ):
        result = mod._discover_manifest_jobs()
    assert "myworker" not in result


def test_discover_manifest_jobs_job_from_manifest_returns_none(tmp_path: Path):
    emp_dir = tmp_path / "emp_no_sched"
    emp_dir.mkdir()
    # manifest with no schedule block
    manifest = {"id": "emp_no_sched"}
    (emp_dir / "manifest.json").write_text(json.dumps(manifest))

    with patch.object(mod, "_employees_root", return_value=tmp_path):
        result = mod._discover_manifest_jobs()
    assert "emp_no_sched" not in result


def _timed_job(key="j", *, timezone="UTC", enabled=True, **kwargs):
    return mod.EmployeeCronJob(key, key, "t", "daily", 8, 0, timezone, enabled, **kwargs)


@pytest.fixture
def deadlines(monkeypatch):
    monkeypatch.setattr(mod, "_jobs", {})
    monkeypatch.setenv("MODSTORE_EMPLOYEE_AUTO_CRON_ENABLED", "1")
    return mod


@pytest.fixture
def discovery(deadlines, monkeypatch):
    """Use real environment discovery with a deterministic calendar and isolated manifests."""
    monkeypatch.setattr("app.mod_sdk.product_plane.automatic_employee_runtime_enabled", lambda: True)
    for option, value in (("ENABLED", "1"), ("HOUR", "8"), ("MINUTE", "0"), ("TZ", "UTC")):
        monkeypatch.setenv(f"MODSTORE_DAILY_ORCHESTRATOR_{option}", value)
    with patch.object(deadlines, "_discover_manifest_jobs", return_value={}) as manifests:
        yield deadlines, manifests


def _check_inherited_slot(mod, previous):
    previous.next_run_at = datetime(2025, 1, 2, 8, tzinfo=UTC)
    previous.next_retry_at = previous.next_run_at + timedelta(seconds=30)
    previous.retry_count = 2
    mod._jobs[previous.job_id] = previous
    status = mod.refresh_employee_scheduler_jobs()
    current = mod._jobs[previous.job_id]
    assert current is not previous
    assert current.next_run_at == previous.next_run_at
    assert current.next_retry_at == previous.next_retry_at
    assert current.retry_count == 2
    # Account-specific results must never follow a schedule across refresh.
    assert current.runs_total == current.success_count == 0
    assert current.to_dict() in status["jobs"]


def test_refresh_employee_scheduler_jobs_previous_found_for_configured(discovery):
    mod, _ = discovery
    previous = _timed_job("daily-orchestrator", runs_total=5, success_count=3)
    _check_inherited_slot(mod, previous)


def test_refresh_employee_scheduler_jobs_no_previous_configured(discovery):
    mod, _ = discovery
    mod.refresh_employee_scheduler_jobs()
    job = mod._jobs["daily-orchestrator"]
    assert job.runs_total == job.retry_count == 0
    assert job.next_run_at is not None and job.next_retry_at is None


def test_refresh_employee_scheduler_jobs_manifest_job_already_in_jobs(discovery):
    mod, manifests = discovery
    key = "daily-orchestrator"
    manifests.return_value = {key: _timed_job(key, source="manifest")}
    mod.refresh_employee_scheduler_jobs()
    manifests.assert_called_once_with()
    assert mod._jobs[key].source == "env"


def test_refresh_employee_scheduler_jobs_manifest_previous_found(discovery):
    mod, manifests = discovery
    previous = _timed_job("worker1", source="manifest", runs_total=10)
    fresh = _timed_job("worker1", source="manifest")
    fresh.task = "t new"
    manifests.return_value = {fresh.job_id: fresh}
    _check_inherited_slot(mod, previous)
    assert mod._jobs[fresh.job_id] is fresh


def test_ensure_jobs_locked_jobs_not_empty(discovery):
    mod, manifests = discovery
    existing = _timed_job("existing")
    mod._jobs[existing.job_id] = existing
    with mod._lock, patch.object(mod, "_configured_jobs") as configured:
        mod._ensure_jobs_locked()
    configured.assert_not_called()
    manifests.assert_not_called()
    assert mod._jobs[existing.job_id] is existing


def test_ensure_jobs_locked_manifest_job_already_in_jobs(discovery):
    mod, manifests = discovery
    key = "daily-orchestrator"
    manifests.return_value = {key: _timed_job(key, source="manifest")}
    with mod._lock:
        mod._ensure_jobs_locked()
    manifests.assert_called_once_with()
    assert mod._jobs[key].source == "env"


def test_job_next_due_no_retry_no_run():
    assert mod._job_next_due(_timed_job()) is None


def test_job_next_due_only_next_run_at():
    t = datetime(2099, 1, 1, tzinfo=ZoneInfo("UTC"))
    assert mod._job_next_due(_timed_job(next_run_at=t)) == t


def test_job_next_due_only_next_retry_at():
    t = datetime(2025, 6, 22, tzinfo=ZoneInfo("UTC"))
    assert mod._job_next_due(_timed_job(next_retry_at=t)) == t


def test_seconds_until_next_due_disabled_job_skipped(deadlines):
    deadlines._jobs["d1"] = _timed_job("d1", enabled=False, next_run_at=datetime.now(UTC))
    assert deadlines._seconds_until_next_due() == 60.0


def test_seconds_until_next_due_running_job_skipped(deadlines):
    deadlines._jobs["r1"] = _timed_job("r1", running=True, next_run_at=datetime.now(UTC))
    assert deadlines._seconds_until_next_due() == 60.0


def test_seconds_until_next_due_nxt_none(deadlines):
    deadlines._jobs["nn1"] = _timed_job("nn1")
    assert deadlines._seconds_until_next_due() == 60.0


def test_seconds_until_next_due_due_times_empty(deadlines):
    # An empty mapping first discovers configured jobs.
    assert 1.0 <= deadlines._seconds_until_next_due() <= 60.0


def test_due_job_ids_disabled_job_skipped(deadlines):
    deadlines._jobs["dd"] = _timed_job("dd", enabled=False, next_run_at=datetime.now(UTC))
    assert deadlines._due_job_ids() == []


def test_due_job_ids_running_job_skipped(deadlines):
    deadlines._jobs["rr"] = _timed_job("rr", running=True, next_run_at=datetime.now(UTC))
    assert deadlines._due_job_ids() == []


def test_due_job_ids_tz_cache_hit(deadlines):
    past = datetime.now(ZoneInfo("UTC")) - timedelta(seconds=10)
    for key in ("tz2", "tz1"):
        deadlines._jobs[key] = _timed_job(key, next_run_at=past)
    assert deadlines._due_job_ids() == ["tz2", "tz1"]


def test_cached_deadline_handles_dst_fold_and_changed_retry(deadlines):
    early = datetime(2025, 11, 2, 1, 30, tzinfo=ZoneInfo("America/New_York"))
    late = early.replace(fold=1)
    job = _timed_job("fold", next_run_at=early)
    deadlines._jobs[job.job_id] = job
    with patch.object(deadlines, "datetime") as clock:
        clock.now.return_value = early.astimezone(UTC)
        assert deadlines._due_job_ids() == ["fold"]
        job.next_retry_at = late
        assert deadlines._seconds_until_next_due() == 60.0
        assert deadlines._due_job_ids() == []
        job.next_retry_at = None
        assert deadlines._due_job_ids() == ["fold"]
        job.enabled = False
        assert deadlines._due_job_ids() == []


def test_due_job_ids_invalid_timezone_falls_back_to_utc(deadlines):
    past = datetime.now(UTC) - timedelta(seconds=10)
    deadlines._jobs["bad_tz"] = _timed_job("bad_tz", timezone="Invalid/Timezone", next_run_at=past)
    assert deadlines._due_job_ids() == ["bad_tz"]


def test_due_job_ids_nxt_not_yet_due(deadlines):
    future = datetime.now(UTC) + timedelta(hours=1)
    deadlines._jobs["future_job"] = _timed_job("future_job", next_run_at=future)
    assert deadlines._due_job_ids() == []


def test_due_job_ids_nxt_none_not_added(deadlines):
    deadlines._jobs["no_time_job"] = _timed_job("no_time_job")
    assert deadlines._due_job_ids() == []


def test_deadline_window_preserves_microsecond_boundary_and_frozen_slot(deadlines, monkeypatch):
    now = datetime(2026, 4, 10, 12, tzinfo=UTC)
    pending = _timed_job("pending", next_run_at=now, pending_execution={"run_id": "existing"})
    retry = _timed_job("retry", next_run_at=now, next_retry_at=now + timedelta(seconds=12))
    deadlines._jobs.update(pending=pending, retry=retry)
    with patch.object(deadlines, "datetime") as clock:
        clock.now.return_value = now
        assert (deadlines._seconds_until_next_due(), deadlines._due_job_ids()) == (12.0, [])
        clock.now.return_value = retry.next_retry_at - timedelta(microseconds=1)
        assert (deadlines._seconds_until_next_due(), deadlines._due_job_ids()) == (1.0, [])
        clock.now.return_value = retry.next_retry_at
        assert (deadlines._seconds_until_next_due(), deadlines._due_job_ids()) == (1.0, ["retry"])
        monkeypatch.setenv("MODSTORE_EMPLOYEE_AUTO_CRON_ENABLED", "0")
        assert (deadlines._seconds_until_next_due(), deadlines._due_job_ids()) == (60.0, [])
    assert retry.next_run_at == now


def test_failed_admission_logs_only_failure_class(deadlines, monkeypatch, caplog):
    stop = threading.Event()
    monkeypatch.setattr(deadlines, "_stop_event", stop)
    monkeypatch.setattr(deadlines, "_last_error", "")
    job = _timed_job("private-job", next_run_at=datetime.now(UTC))
    deadlines._jobs[job.job_id] = job
    with (
        patch.object(stop, "wait", side_effect=[False, True]),
        patch.object(deadlines, "run_employee_cron_job", side_effect=OSError("private-message")),
    ):
        deadlines._scheduler_loop()
    assert job.next_retry_at is not None
    assert "OSError" in caplog.text and "private-" not in caplog.text


def test_scheduler_loop_stop_event_already_set():
    stop = threading.Event()
    stop.set()
    with patch.object(mod, "_stop_event", stop), patch.object(mod, "_due_job_ids") as due:
        mod._scheduler_loop()
        due.assert_not_called()


def test_scheduler_loop_runs_then_stops():
    stop = threading.Event()
    with (
        patch.object(mod, "_stop_event", stop),
        patch.object(stop, "wait", side_effect=[False, True]) as wait,
        patch.object(mod, "_due_job_ids", return_value=[]) as due,
        patch.object(mod, "_seconds_until_next_due", return_value=0.01),
    ):
        mod._scheduler_loop()
        assert wait.call_count == 2
        due.assert_called_once_with()


def test_start_employee_scheduler_thread_already_alive(deadlines, monkeypatch):
    alive = MagicMock(spec=threading.Thread)
    alive.is_alive.return_value = True
    monkeypatch.setenv("XCAGI_EMPLOYEE_SCHEDULER", "1")
    monkeypatch.setattr(deadlines, "_thread", alive)
    monkeypatch.setattr(deadlines, "_stop_event", threading.Event())
    monkeypatch.setattr(deadlines, "_started", False)
    status = deadlines.start_employee_scheduler()
    assert deadlines._started and status["running"] and not status["stopping"]
    alive.start.assert_not_called()


def test_start_employee_scheduler_no_enabled_jobs(deadlines, monkeypatch):
    monkeypatch.setenv("XCAGI_EMPLOYEE_SCHEDULER", "1")
    monkeypatch.setattr(deadlines, "_thread", None)
    monkeypatch.setattr(deadlines, "_started", True)
    deadlines._jobs["dis"] = _timed_job("dis", enabled=False)
    assert not deadlines.start_employee_scheduler()["running"]
    assert not deadlines._started and deadlines._thread is None


def test_apply_job_outcome_disabled_skips_next_run_at():
    job = _timed_job("dis_job", enabled=False)
    finished = datetime.now(UTC)
    mod._apply_job_outcome(job, ok=True, error="", duration_ms=10.0, finished=finished)
    assert job.next_run_at is None  # unchanged because enabled=False


def test_run_employee_cron_job_unknown_job_id():
    with mod._lock:
        mod._jobs.clear()

    # Use a made-up id that won't exist and patch discovery to return nothing
    with patch.object(mod, "_discover_manifest_jobs", return_value={}):
        result = mod.run_employee_cron_job(
            "nonexistent-job-zzzz",
            source="manual",
        )

    assert result["success"] is False
    assert "unknown" in result["error"].lower() or "nonexistent" in result["error"]



def test_manifest_invalid_schedule_does_not_hide_midnight_job(tmp_path, monkeypatch):
    monkeypatch.setattr("app.mod_sdk.product_plane.automatic_employee_runtime_enabled", lambda: True)
    monkeypatch.setattr(mod, "_employees_root", lambda: tmp_path)
    for name, hour in (("bad", ["invalid"]), ("midnight", 0)):
        folder = tmp_path / name
        folder.mkdir()
        manifest = {
            "id": name,
            "employee_config_v2": {"metadata": {"schedule": {"enabled": True, "hour": hour}}},
        }
        (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    jobs = mod._discover_manifest_jobs()
    assert set(jobs) == {"midnight"}
    assert jobs["midnight"].hour == 0


def test_disabled_job_is_not_admitted_by_stale_cron_tick(monkeypatch):
    job = mod.EmployeeCronJob("disabled", "disabled", "task", "daily", 8, 0, "UTC", False)
    monkeypatch.setattr(mod, "_jobs", {"disabled": job})
    out = mod.run_employee_cron_job("disabled", source="cron")
    assert out["success"] is False
    assert out["error_code"] == "employee_cron_disabled"


def test_scheduler_stops_before_dispatching_next_due_job(monkeypatch):
    stop = threading.Event()
    dispatched = []
    monkeypatch.setattr(mod, "_stop_event", stop)
    monkeypatch.setattr(mod, "_seconds_until_next_due", lambda: 0)
    monkeypatch.setattr(mod, "_due_job_ids", lambda: ["first", "second"])

    def run(job_id, **kwargs):
        dispatched.append(job_id)
        stop.set()

    monkeypatch.setattr(mod, "run_employee_cron_job", run)
    mod._scheduler_loop()
    assert dispatched == ["first"]

def test_restart_recovers_today_without_inventing_previous_days():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("UTC")
    now = datetime(2026, 12, 6, 8, 16, tzinfo=tz)
    job = mod.EmployeeCronJob("daily", "daily", "task", "daily", 8, 15, "UTC", True)
    job.next_run_at = mod._next_daily_run(now, 8, 15)
    mod._restore_today_due_slot(job, now)
    assert job.next_run_at == datetime(2026, 12, 6, 8, 15, tzinfo=tz)


def test_retry_deadline_does_not_replace_frozen_slot():
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    slot = datetime(2026, 12, 6, 8, 15, tzinfo=ZoneInfo("UTC"))
    job = mod.EmployeeCronJob("daily", "daily", "task", "daily", 8, 15, "UTC", True)
    job.next_run_at = slot
    job.next_retry_at = slot + timedelta(minutes=1)
    assert mod._job_next_due(job) == job.next_retry_at
    assert job.next_run_at == slot


def test_refresh_failure_preserves_existing_job_mapping(monkeypatch):
    job = mod.EmployeeCronJob("old", "old", "task", "daily", 8, 15, "UTC", True)
    monkeypatch.setattr(mod, "_jobs", {"old": job})
    monkeypatch.setattr(mod, "_configured_jobs", lambda: {})

    def unavailable():
        raise OSError("manifest unavailable")

    monkeypatch.setattr(mod, "_discover_manifest_jobs", unavailable)
    with pytest.raises(OSError):
        mod.refresh_employee_scheduler_jobs()
    assert mod._jobs == {"old": job}


def test_manifest_global_cron_switch(monkeypatch, tmp_path):
    monkeypatch.setattr("app.mod_sdk.product_plane.automatic_employee_runtime_enabled", lambda: True)
    monkeypatch.setenv("MODSTORE_EMPLOYEE_AUTO_CRON_ENABLED", "0")
    monkeypatch.setattr(mod, "_employees_root", lambda: tmp_path)
    folder = tmp_path / "worker"
    folder.mkdir()
    (folder / "manifest.json").write_text(json.dumps({
        "id": "worker",
        "employee_config_v2": {"metadata": {"schedule": {"enabled": True, "hour": 8}}},
    }), encoding="utf-8")
    assert mod._discover_manifest_jobs() == {}


def test_timed_out_stop_is_not_reported_as_started(monkeypatch):
    thread = MagicMock(spec=threading.Thread)
    thread.is_alive.return_value = True
    stop = threading.Event()
    stop.set()
    job = mod.EmployeeCronJob("j", "j", "task", "daily", 8, 15, "UTC", True)
    monkeypatch.setattr(mod, "_thread", thread)
    monkeypatch.setattr(mod, "_stop_event", stop)
    monkeypatch.setattr(mod, "_jobs", {"j": job})
    monkeypatch.setattr(mod, "_started", False)
    monkeypatch.setenv("XCAGI_EMPLOYEE_SCHEDULER", "1")
    out = mod.start_employee_scheduler()
    assert out["running"] is False
    assert out["stopping"] is True
    assert stop.is_set()


def test_slot_receipt_requires_original_or_later_admitted_run():
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from app.application.employee_runtime.scheduler_execution import _slot_admitted

    slot = datetime(2026, 12, 6, 8, 15, tzinfo=ZoneInfo("UTC"))
    assert not _slot_admitted({"result": {"success": False}}, slot)
    assert not _slot_admitted({"result": {
        "run_id": "previous", "scheduled_for": (slot - timedelta(days=1)).isoformat(),
    }}, slot)
    assert _slot_admitted({"result": {
        "run_id": "original", "scheduled_for": slot.isoformat(), "execution_state": "queued",
    }}, slot)
