"""Run real Mei tasks under the supervisor.

    python -m harness.run --task create_desktop_folder [--repeat N] [--timeout S]
                          [--grammar per_tool|name_only|off]
                          [--mode real|mock] [--env live|sandbox] [--trace PATH]
                          [--sandbox DIR] [--mei-env NAME=VALUE ...]

Each attempt gets its own folder under harness_runs/ holding runner.log,
events.jsonl, self_report.json and result.json; since Phase 1b also
world.json, journal.json, grade.json, tool_calls.jsonl and tool_schemas.json.
--mode mock replays the family's trace (default: its reference) in the
sandbox with no models (harness/trace_runner.py); it runs on Linux too.
--env sandbox runs Mei itself in the sandbox profile (harness/sandbox.py,
Phase 1b-07: USERPROFILE in the sandbox, an allowlisted environment, a run id
per family and slot, always --memory fresh); --sandbox moves the sandbox root
(default C:\\Users\\<user>\\Projects\\mei_sandbox). --mei-env passes a MEI_*
variable on purpose (both profiles; a sandbox run gets no other MEI_* from this
shell).

The batch summary keeps every key it had, with the same meaning; Phase 1b adds
"grader" (harness/grader/report.py batch_summary), "runs" (one entry per run)
and "mei_env" (the MEI_* variables this shell passes to the runner).
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime
from pathlib import Path

from Mei.security.tool_policy import shell_enabled

from .families.base import mei_env_of
from .scoring import summarize
from .supervisor import run_task
from .tasks import ENVS, MODES, REPO_ROOT, TASKS


def llm_env(environ=None) -> dict:
    """Phi context options set in this shell (Phase 1p A/B: MEI_INTENT_*,
    MEI_LLM_VERBOSE). The runner inherits them; the effective values are in
    each run's LLM_LOADED event."""
    env = os.environ if environ is None else environ
    return {k: v for k, v in sorted(env.items()) if k.startswith("MEI_INTENT_") or k == "MEI_LLM_VERBOSE"}


def parse_mei_env(items) -> dict:
    """--mei-env NAME=VALUE ... -> {NAME: VALUE}; only MEI_* names."""
    out = {}
    for item in items or []:
        name, sep, value = str(item).partition("=")
        if not sep or not name.startswith("MEI_"):
            raise ValueError(f"--mei-env takes MEI_NAME=VALUE, not {item!r}")
        out[name] = value
    return out


def _load_grade(run_dir: Path) -> dict:
    try:
        return json.loads((Path(run_dir) / "grade.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def grader_summary(results, run_dirs, env=None) -> dict:
    """The summary's Phase 1b keys: "grader" (the batch block) and "runs" (one
    entry per graded run). Empty when no run was graded."""
    from .grader.report import batch_summary, run_entry
    pairs = [(r, d, _load_grade(d)) for r, d in zip(results, run_dirs)]
    graded = [(r, d, g) for r, d, g in pairs if g]
    if not graded:
        return {}
    grades = [g for _, _, g in graded]
    fingerprints = [(g.get("prompt_states") or {}).get("fingerprints") or [] for g in grades]
    profile = env or next((g.get("env") for g in grades if g.get("env")), None)
    runs = []
    for r, d, g in graded:
        d = Path(d).absolute()
        runs.append(run_entry(g, run_dir=str(d), command=getattr(r, "command", None),
                              task_verdict=r.task_verdict, classification=r.classification,
                              execution_status=r.execution_status,
                              evidence={name: str(d / f) for name, f in (("grade", "grade.json"),
                                                                        ("journal", "journal.json"),
                                                                        ("events", "events.jsonl"))
                                        if (d / f).exists()}))
    return {"grader": batch_summary(grades, fingerprints, profile=profile), "runs": runs}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--task", required=True, choices=sorted(TASKS))
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=600.0,
                        help="per-attempt wall clock, seconds (cold model loads are slow)")
    parser.add_argument("--memory", choices=["fresh", "real"], default="fresh")
    parser.add_argument("--out", type=Path, default=REPO_ROOT / "harness_runs")
    parser.add_argument("--grammar", choices=["per_tool", "name_only", "off"], default=None,
                        help="tool-call grammar for Mei (MEI_TOOL_GRAMMAR); default: Mei's own default")
    parser.add_argument("--mode", choices=MODES, default="real",
                        help="real: Mei with its models; mock: the family's trace, no models")
    parser.add_argument("--env", choices=ENVS, default=None,
                        help="default: the family's (legacy families: live); mock runs in the sandbox")
    parser.add_argument("--trace", type=Path, default=None, help="mock: the trace to replay (default: reference)")
    parser.add_argument("--sandbox", type=Path, default=None, help="the sandbox root (env sandbox, mock)")
    parser.add_argument("--mei-env", action="append", default=[], metavar="NAME=VALUE",
                        help="a MEI_* variable to pass to the runner on purpose (repeatable)")
    args = parser.parse_args()
    try:
        mei_env = parse_mei_env(args.mei_env)
    except ValueError as e:
        parser.error(str(e))

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    results, run_dirs = [], []
    for i in range(1, args.repeat + 1):
        run_dir = args.out / f"{stamp}_{args.task}_{i:02d}"
        extra = {k: v for k, v in (("mode", args.mode), ("env", args.env), ("trace", args.trace),
                                   ("sandbox_root", args.sandbox), ("mei_env", mei_env or None)) if v is not None}
        spec = TASKS[args.task](run_dir, timeout_s=args.timeout, memory=args.memory,
                                grammar=args.grammar, slot=i, **extra)
        print(f"[harness] {args.task} #{i}/{args.repeat} -> {run_dir}")
        result = run_task(spec)
        results.append(result)
        run_dirs.append(run_dir)
        print(f"[harness]   status={result.execution_status} verdict={result.task_verdict} "
              f"self_report={result.self_report} -> {result.classification} "
              f"({result.duration_s}s)")
        grade = getattr(result, "grade", None) or {}
        if grade:
            print(f"[harness]   grade={grade.get('verdict')} outcome={grade.get('outcome')} "
                  f"reasons={','.join(grade.get('reasons') or []) or '-'}")
        for err in result.errors:
            print(f"[harness]   error: {err}")
        for stray in result.side_effects.get("strays", []):
            print(f"[harness]   stray {stray['type']}: {stray['path']}")

    passed = sum(r.task_verdict == "pass" for r in results)
    summary = {
        "task": args.task,
        "attempts": len(results),
        "passed": passed,
        "pass_rate": passed / len(results) if results else 0.0,
        "by_classification": {c: sum(r.classification == c for r in results)
                              for c in sorted({r.classification for r in results})},
        "timeouts": sum(r.execution_status == "timeout" for r in results),
        # Runs that wrote something named with the run's id outside the target.
        "runs_with_strays": sum(bool(r.side_effects.get("strays")) for r in results),
        "strays_kept": sorted(p for r in results for p in r.cleanup.get("strays_kept", [])),
        # Without --grammar the runner inherits this shell's MEI_TOOL_GRAMMAR,
        # so record that rather than claiming Mei's default.
        "grammar_requested": args.grammar or (f"inherited:{os.environ['MEI_TOOL_GRAMMAR']}"
                                              if os.environ.get("MEI_TOOL_GRAMMAR") else "default"),
        # 1a.2: the runner inherits this shell's MEI_ENABLE_SHELL.
        "shell_enabled": shell_enabled(),
        # Which Phase 1p arm this batch ran, so batches are not identified only
        # by their --out folder name.
        "llm_env": llm_env(),
        "call_metrics": summarize([r.call_scores for r in results]),
        # Phase 1b: every MEI_* the runner inherits from this shell (hermeticity, F8).
        "mei_env": mei_env_of(os.environ),
    }
    summary.update(grader_summary(results, run_dirs, args.env))
    (args.out / f"{stamp}_{args.task}_summary.json").write_text(
        json.dumps(summary, indent=2), encoding="utf-8")
    print(f"[harness] {passed}/{len(results)} passed")
    if summary["runs_with_strays"]:
        print(f"[harness] runs with strays: {summary['runs_with_strays']} | "
              f"left in place: {summary['strays_kept'] or 'none'}")
    cm = summary["call_metrics"]
    if cm:
        print(f"[harness] first call correct: {cm['first_call_correct_rate']} | "
              f"arg accuracy: {cm['first_arg_accuracy']} | arg present: {cm['first_arg_present_rate']} | "
              f"wrong-but-valid: {cm['wrong_but_valid_total']} | no_tool: {cm['no_tool_total']} | "
              f"grammar seen: {cm['grammar_modes_seen']}")
        print(f"[harness] no_tool (all steps): {cm.get('no_tool_all_steps_total')} in "
              f"{cm.get('runs_with_any_no_tool')} runs | task tool misused on other steps: "
              f"{cm.get('expected_tool_off_target_total')} | step 1 ran: {cm.get('first_step_executed_action')}")


if __name__ == "__main__":
    main()
