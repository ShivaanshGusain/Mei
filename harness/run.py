"""Run real Mei tasks under the supervisor.

    python -m harness.run --task create_desktop_folder [--repeat N] [--timeout S]
                          [--grammar per_tool|name_only|off]
                          [--mode real|mock] [--env live|sandbox] [--trace PATH]
                          [--sandbox DIR] [--mei-env NAME=VALUE ...]
                          [--seed N | --seeds N,N,...]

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
--seed N runs every attempt with Mei's sampling seed N (MEI_LLM_SEED, Phase
1b-09); --seeds 0,1,2 runs each of the --repeat slots once per seed, slot by
slot (run folders <stamp>_<task>_<slot>_seed<N>). A seed listed twice runs
twice in each slot: the summary's grader.seeds.same_seed_and_slot then says
whether those runs proposed identical calls (W7; use --env sandbox, whose run
id, and so the command, is the same for a slot under every seed). Real mode
only (a mock run loads no model). In llama-cpp-python 0.3.4 seed 0 is its
default seed, the one an unseeded run uses.

The batch summary keeps every key it had, with the same meaning; Phase 1b adds
"grader" (harness/grader/report.py batch_summary), "runs" (one entry per run),
"mei_env" (the MEI_* variables this shell passes to the runner) and "seeds"
(the seeds requested, in order, or null).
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
from .tasks import ENVS, MODES, REPO_ROOT, SEED_MAX, SEED_VAR, TASKS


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


def parse_seeds(text) -> list:
    """--seeds "0,1,2" -> [0, 1, 2] (order kept, a repeat kept: it runs twice).
    Each a whole number from 0 to 4294967295 (llama.cpp seeds are uint32)."""
    out = []
    for item in str(text).split(","):
        item = item.strip()
        try:
            seed = int(item)
        except ValueError:
            seed = None
        if seed is None or not 0 <= seed <= SEED_MAX:
            raise ValueError(f"a seed is a whole number from 0 to {SEED_MAX} (--seeds: comma separated), "
                             f"not {item!r}")
        out.append(seed)
    return out


def run_plan(repeat: int, seeds=None) -> list:
    """The batch's runs in order: (slot, seed, run folder suffix). Without seeds,
    slot i's folder suffix is "i" as before; with seeds, each slot runs once per
    seed ("<slot>_seed<N>", "_<k>" added for a seed's k-th run in the slot)."""
    plan = []
    for slot in range(1, repeat + 1):
        if not seeds:
            plan.append((slot, None, f"{slot:02d}"))
            continue
        seen = {}
        for seed in seeds:
            seen[seed] = seen.get(seed, 0) + 1
            k = seen[seed]
            plan.append((slot, seed, f"{slot:02d}_seed{seed}" + (f"_{k}" if k > 1 else "")))
    return plan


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
    seeding = parser.add_mutually_exclusive_group()
    seeding.add_argument("--seed", type=int, default=None,
                         help=f"Mei's sampling seed for every run ({SEED_VAR}; real mode)")
    seeding.add_argument("--seeds", default=None, metavar="N,N,...",
                         help="run each --repeat slot once per seed (real mode)")
    args = parser.parse_args()
    try:
        mei_env = parse_mei_env(args.mei_env)
        seeds = parse_seeds(args.seeds) if args.seeds is not None else (
            parse_seeds(str(args.seed)) if args.seed is not None else None)
    except ValueError as e:
        parser.error(str(e))
    if seeds and args.mode == "mock":
        parser.error("--seed/--seeds need --mode real: a mock run loads no model")
    if SEED_VAR in mei_env:
        parser.error(f"use --seed/--seeds, not --mei-env {SEED_VAR}")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    results, run_dirs = [], []
    plan = run_plan(args.repeat, seeds)
    for n, (i, seed, suffix) in enumerate(plan, 1):
        run_dir = args.out / f"{stamp}_{args.task}_{suffix}"
        extra = {k: v for k, v in (("mode", args.mode), ("env", args.env), ("trace", args.trace),
                                   ("sandbox_root", args.sandbox), ("mei_env", mei_env or None),
                                   ("seed", seed)) if v is not None}
        spec = TASKS[args.task](run_dir, timeout_s=args.timeout, memory=args.memory,
                                grammar=args.grammar, slot=i, **extra)
        print(f"[harness] {args.task} #{i}/{args.repeat}" + (f" seed {seed} ({n}/{len(plan)})" if seeds else "")
              + f" -> {run_dir}")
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
        # Phase 1b-09: the seeds this batch requested (--seed/--seeds), in order.
        "seeds": seeds,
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
