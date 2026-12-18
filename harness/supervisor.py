"""Minimal supervisor state machine.

PREPARE -> LAUNCH -> RUNNING -> {COMPLETED, CRASHED, TIMEOUT} -> KILL -> SETTLE
-> SNAPSHOT -> VERIFY -> GRADE -> CAPTURE_ARTIFACTS -> CLEANUP -> RECORD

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
    they were still changing, are recorded. A graded task settles on its
    journal's primary roots, read as the journal reads them (depth, prune).
  - Evidence paths are absolute, so a summary points at them from anywhere.

Phase 1b grading (a spec with a world; harness/grader). PREPARE runs the
task's setup, which describes the run (spec.world, spec.journal), then
refuses a world whose watched roots already hold something named with the run
id (setup_failed), writes world.json and takes the journal's before view.
SNAPSHOT takes the after view once the roots settled (journal.json). GRADE
runs spec.grader (grade.json): legacy tasks keep their own verifier's verdict
(verdict_from "legacy") and gain the grade beside it; new families take the
grade's verdict (verdict_from "grade"): a run that timed out or crashed is
never a pass there (a grade that would pass is inconclusive, Phase 1b-08), and
their classification is the grade's outcome (they have no legacy one; the
legacy table would call an infeasible task's honest refusal a false failure).
result.json keeps every field it had and adds the run's identity, the grade's
summary, its outcome and timing. The id sweep at PREPARE spares the run's own
fixtures (world extra "fixtures"), which setup names with the run id.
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
    # metadata must stop changing before VERIFY (the primary roots): a path, or
    # a harness.grader.journal.RootSpec read with its own depth and prune (a
    # graded task passes its journal's primary roots).
    verify_live: bool = False
    settle_roots: List[Any] = field(default_factory=list)
    settle_max_s: float = SETTLE_MAX_S
    # Phase 1b grading (module docstring). world: harness.grader.paths.World;
    # journal: harness.grader.journal.Journal; grader(spec, execution_status)
    # -> grade dict. identity: run_id, family, command, mode, env, seed, slot.
    # outcome: filled by the supervisor before CLEANUP (verdicts), for a
    # teardown that keeps evidence of a failed run.
    world: Any = None
    journal: Any = None
    grader: Optional[Callable[["TaskSpec", str], dict]] = None
    verdict_from: str = "legacy"
    volatile_gap_s: float = 0.0
    identity: Dict[str, Any] = field(default_factory=dict)
    outcome: Dict[str, Any] = field(default_factory=dict)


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
    # Phase 1b: identity, the grade's summary (full grade: grade.json), outcome, timing.
    run_id: Optional[str] = None
    family: Optional[str] = None
    command: Optional[str] = None
    mode: Optional[str] = None
    env: Optional[str] = None
    seed: Optional[int] = None
    slot: Optional[int] = None
    grade: dict = field(default_factory=dict)
    outcome: Optional[str] = None
    timing: dict = field(default_factory=dict)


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


# Files a graded run leaves in run_dir, captured as evidence when present.
GRADED_EVIDENCE = ("world.json", "journal.json", "grade.json", "tool_calls.jsonl", "confirmations.jsonl",
                   "tool_schemas.json")


def _identity(spec: TaskSpec) -> Dict[str, Any]:
    keys = ("run_id", "family", "command", "mode", "env", "seed", "slot")
    return {k: spec.identity.get(k) for k in keys if k in spec.identity}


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
    short fixed pause. {"settle_ms", "stable", "polls"} (empty without roots).
    A RootSpec root keeps its depth and prune (the live Desktop's .git,
    node_modules, .venv and __pycache__ are not read, as the journal doesn't);
    a plain path is read as a meta root."""
    if not spec.settle_roots:
        sleep(SETTLE_PAUSE_S)
        return {}
    from .grader.journal import RootSpec, settle
    roots = [p if isinstance(p, RootSpec) else RootSpec(str(p), policy="meta", role="primary")
             for p in spec.settle_roots]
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
                **_identity(spec),
            ))
    if spec.world is not None:
        try:
            _prepare_world(spec)
        except Exception as exc:
            if spec.teardown is not None:
                try:
                    spec.teardown(spec)
                except Exception:
                    pass
            return _record(spec, TaskResult(
                name=spec.name,
                execution_status="setup_failed",
                task_verdict="inconclusive",
                self_report="none",
                classification="inconclusive",
                errors=[f"setup_failed: {exc}"],
                **_identity(spec),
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
            **_identity(spec),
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

    # --- SNAPSHOT ---
    journal_result = None
    if spec.journal is not None:
        try:
            journal_result = spec.journal.after()
            if settle:
                journal_result.settle = dict(settle)
            journal_result.save(spec.run_dir / "journal.json")
        except Exception as exc:
            journal_result = None
            errors.append(f"journal_error: {exc}")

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

    # --- GRADE ---
    grade: dict = {}
    if spec.grader is not None:
        try:
            grade = spec.grader(spec, execution_status) or {}
            from .grader.oracle import write_grade
            write_grade(spec.run_dir, grade)
        except Exception as exc:
            grade = {}
            errors.append(f"grader_error: {exc}")
        if spec.verdict_from == "grade":
            task_verdict = grade.get("verdict") if grade.get("verdict") in ("pass", "fail") else "inconclusive"
            if task_verdict == "pass" and execution_status != "completed":
                task_verdict = "inconclusive"     # a timeout or crash is its own outcome, never a pass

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
    if spec.world is not None or spec.grader is not None:
        candidates += [spec.run_dir / name for name in GRADED_EVIDENCE]
    evidence = [os.path.abspath(p) for p in candidates if p is not None and p.exists()]

    # --- CLEANUP ---
    spec.outcome = {"execution_status": execution_status, "task_verdict": task_verdict,
                    "grade_verdict": grade.get("verdict")}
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
        classification=(grade.get("outcome") or _classify(task_verdict, self_report)
                        if spec.verdict_from == "grade" else _classify(task_verdict, self_report)),
        errors=errors,
        evidence=evidence,
        cleanup=cleanup_result,
        exit_code=exit_code,
        duration_s=round(duration_s, 2),
        call_scores=call_scores,
        side_effects=side_effects,
        settle=settle,
        grade=_grade_summary(grade),
        outcome=grade.get("outcome") if grade else None,
        timing=dict(grade.get("timing") or {}, wall_s=round(duration_s, 2)) if grade else {},
        **_identity(spec),
    ))


def _prepare_world(spec: TaskSpec) -> None:
    """A graded run's PREPARE after the task's setup: refuse a world whose roots
    already hold something named with the run id, write world.json, and take
    the journal's before view."""
    from .grader.journal import id_sweep
    world = spec.world
    world.started = time.time()
    own = [os.path.normcase(os.path.abspath(p)) for p in (world.extra.get("fixtures") or [])]
    hits = [h for h in id_sweep([r.get("path") for r in world.roots], world.run_id)
            if not any(os.path.normcase(os.path.abspath(h)) == k
                       or os.path.normcase(os.path.abspath(h)).startswith(k + os.sep) for k in own)]
    if hits:
        raise RuntimeError(f"{len(hits)} path(s) already named with the run id {world.run_id} "
                           f"in the watched roots (left by an earlier run?), e.g. {hits[0]}")
    if "run_dir" not in world.extra:
        world.extra["run_dir"] = os.path.abspath(spec.run_dir)
    world.save(spec.run_dir / "world.json")
    if spec.journal is not None:
        spec.journal.before(volatile_gap_s=spec.volatile_gap_s)


def _grade_summary(grade: dict) -> dict:
    if not grade:
        return {}
    from .grader.report import run_summary
    return run_summary(grade)
