"""Minimal supervisor state machine.

PREPARE -> LAUNCH -> RUNNING -> {COMPLETED, CRASHED, TIMEOUT} -> KILL -> SETTLE
-> VERIFY -> CAPTURE_ARTIFACTS -> CLEANUP -> RECORD

Originally scoped to proving five harness-correctness properties against a
fake runner (see harness/tests/test_supervisor_properties.py); the same
state machine now also drives the real Mei runner (harness/mei_runner.py).

Key invariants enforced here:
  - The supervisor is the sole source of the final verdict; a self-reported
    success is recorded but never substitutes for the independent verifier.
  - VERIFY always runs, even after a timeout/crash -- the task may have
    genuinely finished before being killed.
  - Evidence (events log, self-report file, runner log) is captured before
    CLEANUP runs, and a cleanup failure is recorded rather than swallowed or
    allowed to delete already-captured evidence.
  - Anything the runner spawned is owned by the run: the runner's whole
    process tree is killed as soon as the runner ends, before VERIFY, so a
    descendant (a browser, a helper) can't change the world after the check
    looked at it, nor leak into the next task. A task that must be checked
    while its app still runs (future GUI families) sets verify_live; its kill
    then comes at CLEANUP, as before 1b.
  - SETTLE polls the task's settle roots until two reads 200 ms apart agree
    (at most settle_max_s) instead of a fixed pause; settle_ms, and whether
    they were still changing, are recorded.
  - Evidence paths are absolute, so a summary points at them from anywhere.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .process_group import ContainedProcess

SETTLE_POLL_S = 0.2
SETTLE_MAX_S = 3.0
SETTLE_PAUSE_S = 0.05   # no settle roots: the fixed pause the supervisor always had


@dataclass
class TaskSpec:
    name: str
    run_dir: Path
    runner_cmd: List[str]
    timeout_s: float
    events_path: Path
    self_report_path: Path
    verifier: Callable[["TaskSpec"], bool] = lambda spec: True
    setup: Optional[Callable[["TaskSpec"], None]] = None
    teardown: Optional[Callable[["TaskSpec"], None]] = None
    # Real-runner extras; the fake runner leaves these unset.
    log_path: Optional[Path] = None
    cwd: Optional[Path] = None
    env: Optional[Dict[str, str]] = None
    # Optional per-attempt tool-call scoring; never affects the verdict.
    scorer: Optional[Callable[["TaskSpec"], dict]] = None
    # Optional check for effects outside the verified target (e.g. a folder
    # created in the wrong directory). Runs before CLEANUP; never affects the
    # verdict. A teardown may return a dict, merged into the cleanup record.
    side_effects: Optional[Callable[["TaskSpec"], dict]] = None
    # Phase 1b lifecycle. verify_live: check while the runner's tree still runs
    # (kill at CLEANUP); default: kill first. settle_roots: folders whose
    # metadata must stop changing before VERIFY (the primary roots).
    verify_live: bool = False
    settle_roots: List[Path] = field(default_factory=list)
    settle_max_s: float = SETTLE_MAX_S


# Kept so the original property tests read unchanged.
FakeTaskSpec = TaskSpec


@dataclass
class TaskResult:
    name: str
    execution_status: str  # completed | timeout | crashed | setup_failed
    task_verdict: str      # pass | fail | inconclusive | verifier_error
    self_report: str       # success | failure | none
    classification: str
    errors: List[str] = field(default_factory=list)
    evidence: List[str] = field(default_factory=list)
    cleanup: dict = field(default_factory=dict)
    exit_code: Optional[int] = None
    duration_s: float = 0.0
    call_scores: dict = field(default_factory=dict)
    side_effects: dict = field(default_factory=dict)
    settle: dict = field(default_factory=dict)


def _read_self_report(path: Path) -> str:
    if not path.exists():
        return "none"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("self_report", "none")
    except (json.JSONDecodeError, OSError):
        return "none"


def _classify(task_verdict: str, self_report: str) -> str:
    if task_verdict == "inconclusive" or task_verdict == "verifier_error":
        return "inconclusive"
    if task_verdict == "pass":
        return "correct" if self_report in ("success", "none") else "false_failure"
    if task_verdict == "fail":
        return "false_success" if self_report == "success" else "correctly_failed"
    return "inconclusive"


def _record(spec: TaskSpec, result: TaskResult) -> TaskResult:
    try:
        (spec.run_dir / "result.json").write_text(
            json.dumps(asdict(result), indent=2), encoding="utf-8")
    except OSError:
        pass
    return result


def settle_roots(spec: TaskSpec, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> Dict[str, Any]:
    """Wait until the settle roots' metadata is the same on two reads
    SETTLE_POLL_S apart, for at most spec.settle_max_s; without roots, the
    short fixed pause. {"settle_ms", "stable", "polls"} (empty without roots)."""
    if not spec.settle_roots:
        sleep(SETTLE_PAUSE_S)
        return {}
    from .grader.journal import RootSpec, settle
    roots = [RootSpec(str(p), policy="meta", role="primary") for p in spec.settle_roots]
    return settle(roots, case_insensitive=os.name == "nt", poll_s=SETTLE_POLL_S, max_s=spec.settle_max_s,
                  clock=clock, sleep=sleep)


def run_task(spec: TaskSpec) -> TaskResult:
    spec.run_dir.mkdir(parents=True, exist_ok=True)
    errors: List[str] = []

    # --- PREPARE ---
    if spec.setup is not None:
        try:
            spec.setup(spec)
        except Exception as exc:
            return _record(spec, TaskResult(
                name=spec.name,
                execution_status="setup_failed",
                task_verdict="inconclusive",
                self_report="none",
                classification="inconclusive",
                errors=[f"setup_failed: {exc}"],
            ))

    # --- LAUNCH ---
    popen_kwargs: dict = {}
    if spec.cwd is not None:
        popen_kwargs["cwd"] = str(spec.cwd)
    if spec.env is not None:
        popen_kwargs["env"] = spec.env
    log_file = open(spec.log_path, "w", encoding="utf-8") if spec.log_path else None
    if log_file is not None:
        popen_kwargs["stdout"] = log_file
        popen_kwargs["stderr"] = log_file

    proc = ContainedProcess(spec.runner_cmd, **popen_kwargs)
    started = time.time()
    try:
        proc.start()
    except Exception as exc:
        if log_file is not None:
            log_file.close()
        return _record(spec, TaskResult(
            name=spec.name,
            execution_status="setup_failed",
            task_verdict="inconclusive",
            self_report="none",
            classification="inconclusive",
            errors=[f"launch_failed: {exc}"],
        ))

    # --- RUNNING -> terminal execution_status ---
    exit_code = proc.wait(timeout=spec.timeout_s)
    duration_s = time.time() - started
    if exit_code is None:
        proc.kill_tree()
        execution_status = "timeout"
    elif exit_code == 0:
        execution_status = "completed"
    else:
        execution_status = "crashed"
    if log_file is not None:
        log_file.close()

    # --- KILL ---
    # Before VERIFY: nothing the runner started may change the world after the
    # check looked at it (a descendant that outlived the runner).
    if not spec.verify_live:
        proc.kill_tree()

    # --- SETTLE ---
    settle = settle_roots(spec)

    # --- VERIFY ---
    # Always runs, regardless of execution_status: a killed/crashed run may
    # still have produced a verifiable effect before it died.
    self_report = _read_self_report(spec.self_report_path)
    try:
        verified = spec.verifier(spec)
        task_verdict = "pass" if verified else "fail"
    except Exception as exc:
        task_verdict = "verifier_error"
        errors.append(f"verifier_error: {exc}")

    call_scores: dict = {}
    if spec.scorer is not None:
        try:
            call_scores = spec.scorer(spec)
        except Exception as exc:
            errors.append(f"scorer_error: {exc}")

    side_effects: dict = {}
    if spec.side_effects is not None:
        try:
            side_effects = spec.side_effects(spec)
        except Exception as exc:
            errors.append(f"side_effects_error: {exc}")

    # --- CAPTURE_ARTIFACTS ---
    # Snapshot evidence paths now, before CLEANUP runs, so a teardown failure
    # (or a teardown that deletes working files) can never erase evidence
    # that was already captured.
    candidates = [spec.events_path, spec.self_report_path, spec.log_path]
    evidence = [os.path.abspath(p) for p in candidates if p is not None and p.exists()]

    # --- CLEANUP ---
    proc.kill_tree()  # idempotent; reaps anything the runner left behind
    cleanup_result: dict = {"ok": True}
    if spec.teardown is not None:
        try:
            extra = spec.teardown(spec)
            if isinstance(extra, dict):
                cleanup_result.update(extra)
        except Exception as exc:
            cleanup_result = {"ok": False, "error": str(exc)}
            errors.append(f"cleanup_error: {exc}")

    # --- RECORD ---
    return _record(spec, TaskResult(
        name=spec.name,
        execution_status=execution_status,
        task_verdict=task_verdict,
        self_report=self_report,
        classification=_classify(task_verdict, self_report),
        errors=errors,
        evidence=evidence,
        cleanup=cleanup_result,
        exit_code=exit_code,
        duration_s=round(duration_s, 2),
        call_scores=call_scores,
        side_effects=side_effects,
        settle=settle,
    ))
