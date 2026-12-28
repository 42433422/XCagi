"""Verify the actual root Event Pump receipt gate, including false-green reports."""

import copy
import os
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
SHA = "a" * 40
CLASS = "tests.test_infrastructure.test_xiaox_event_pump_pressure"
NAMES = (
    "test_event_pump_burst_with_paused_consumer[drain]",
    "test_event_pump_burst_with_paused_consumer[cancel]",
    "test_runtime_routes_reordered_replies_and_drains_early_terminal_on_close",
    "test_runtime_rejects_invalid_frames_and_never_approves_peer_requests",
)


@pytest.mark.parametrize(
    "case",
    [
        "valid", "duplicate", "wrong_name", "wrong_class", "missing", "extra",
        "wrong_sha", "failure", "error", "skipped", "bad_total", "extra_suite",
    ],
)
def test_event_pump_gate_rejects_inexact_receipts(tmp_path, case):
    workflow = yaml.safe_load((ROOT / ".github/workflows/engineering-checks.yml").read_text())
    step = next(
        step for step in workflow["jobs"]["runtime-contracts"]["steps"]
        if step.get("name") == "Verify pinned Xiaox Event Pump pressure and cancellation"
    )
    assert not step.get("if") and not step.get("continue-on-error")
    code = step["run"].split("python - <<'PYTHON'\n", 1)[1].split("\nPYTHON", 1)[0]

    root = ElementTree.Element("testsuites")
    suite = ElementTree.SubElement(
        root, "testsuite", name=SHA, tests="4", failures="0", errors="0", skipped="0"
    )
    nodes = [
        ElementTree.SubElement(suite, "testcase", classname=CLASS, name=name)
        for name in NAMES
    ]
    if case == "duplicate":
        nodes[1].set("name", NAMES[0])
    elif case == "wrong_name":
        nodes[0].set("name", "unrelated_test")
    elif case == "wrong_class":
        nodes[0].set("classname", "unrelated_module")
    elif case == "missing":
        suite.remove(nodes[0])
    elif case == "extra":
        suite.append(copy.deepcopy(nodes[0]))
    elif case == "wrong_sha":
        suite.set("name", "b" * 40)
    elif case in ("failure", "error", "skipped"):
        ElementTree.SubElement(nodes[0], case)
    elif case == "bad_total":
        suite.set("failures", "1")
    elif case == "extra_suite":
        root.append(copy.deepcopy(suite))

    ElementTree.ElementTree(root).write(tmp_path / "xiaox-event-pump-pressure.xml")
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "RUNNER_TEMP": str(tmp_path), "GITHUB_SHA": SHA},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert (result.returncode == 0) == (case == "valid"), result.stderr
