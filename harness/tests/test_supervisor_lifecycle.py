"""Phase 1b-05a: the supervisor's lifecycle. The runner's tree is killed before
VERIFY (a descendant can't change the world after the check looked at it),
SETTLE polls the settle roots until they stop changing, and evidence paths
are absolute. Uses harness.fake_runner (no Mei)."""
from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

from harness.supervisor import SETTLE_PAUSE_S, TaskSpec, run_task, settle_roots

FAKE_RUNNER = [sys.executable, "-m", "harness.fake_runner"]


def _spec(run_dir: Path, mode: str, *extra, **kw) -> TaskSpec:
    run_dir.mkdir(parents=True, exist_ok=True)
    cmd = FAKE_RUNNER + ["--mode", mode, "--events-out", str(run_dir / "events.jsonl"),
                         "--self-report-out", str(run_dir / "self_report.json"), *extra]
    return TaskSpec(name=f"test-{mode}", run_dir=run_dir, runner_cmd=cmd, timeout_s=20,
                    events_path=run_dir / "events.jsonl", self_report_path=run_dir / "self_report.json", **kw)


def test_the_runners_tree_is_killed_before_verify(tmp_path):
    # The child writes the marker 1 s after the runner exits; the check takes 2.5 s.
    # Killed first, it never writes: not during the check, not after.
    marker = tmp_path / "late_marker.txt"
    seen = {}

    def slow_verifier(spec):
        time.sleep(2.5)
        seen["marker"] = marker.exists()
        return True

    spec = _spec(tmp_path / "run", "late-writer", "--marker-path", str(marker), "--late-delay", "1.0",
                 verifier=slow_verifier)
    result = run_task(spec)
    assert result.execution_status == "completed"
    assert seen["marker"] is False, "a descendant of the runner wrote after the runner ended"
    time.sleep(1.0)
    assert not marker.exists()


def test_verify_live_keeps_the_tree_until_cleanup(tmp_path):
    marker = tmp_path / "late_marker.txt"
    seen = {}

    def slow_verifier(spec):
        deadline = time.time() + 10
        while not marker.exists() and time.time() < deadline:
            time.sleep(0.05)
        seen["marker"] = marker.exists()
        return True

    spec = _spec(tmp_path / "run", "late-writer", "--marker-path", str(marker), "--late-delay", "0.3",
                 verifier=slow_verifier, verify_live=True)
    run_task(spec)
    assert seen["marker"] is True, "verify_live: the app still runs while it is checked"


def test_settle_waits_for_a_late_writer(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    run_dir = tmp_path / "run"
    names = [f"f{i}.txt" for i in range(6)]

    def writer():
        # Starts when the runner has reported, then keeps writing for ~0.5 s.
        deadline = time.time() + 20
        while not (run_dir / "self_report.json").exists() and time.time() < deadline:
            time.sleep(0.01)
        for n in names:
            (root / n).write_text("x")
            time.sleep(0.1)

    t = threading.Thread(target=writer, daemon=True)
    t.start()
    seen = {}
    spec = _spec(run_dir, "success", verifier=lambda s: seen.setdefault("files", sorted(os.listdir(root))) == names,
                 settle_roots=[root])
    result = run_task(spec)
    t.join(5)
    assert seen["files"] == names, "VERIFY ran before the roots stopped changing"
    assert result.task_verdict == "pass"
    assert result.settle["stable"] is True and result.settle["settle_ms"] >= 300


def test_settle_gives_up_and_says_so(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    clock = {"t": 0.0}
    n = {"i": 0}

    def sleep(s):
        clock["t"] += s
        n["i"] += 1
        (root / f"f{n['i']}.txt").write_text("x")   # someone keeps writing

    spec = _spec(tmp_path / "run", "success", settle_roots=[root], settle_max_s=1.0)
    out = settle_roots(spec, sleep=sleep, clock=lambda: clock["t"])
    assert out["stable"] is False and out["settle_ms"] >= 1000


def test_no_settle_roots_keeps_the_short_pause(tmp_path):
    pauses = []
    assert settle_roots(_spec(tmp_path / "run", "success"), sleep=pauses.append) == {}
    assert pauses == [SETTLE_PAUSE_S]


def test_evidence_paths_are_absolute(tmp_path, monkeypatch):
    # The spec names its files relative to the harness's working folder; the
    # result must point at them from anywhere.
    repo = Path(__file__).resolve().parents[2]
    spec = _spec(tmp_path / "rel_run", "success", cwd=repo)
    monkeypatch.chdir(tmp_path)
    spec.events_path, spec.self_report_path = Path("rel_run/events.jsonl"), Path("rel_run/self_report.json")
    result = run_task(spec)
    assert result.execution_status == "completed"
    assert sorted(result.evidence) == sorted(str(tmp_path / "rel_run" / n) for n in ("events.jsonl", "self_report.json"))
