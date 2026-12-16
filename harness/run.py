"""Run real Mei tasks under the supervisor.

    python -m harness.run --task create_desktop_folder [--repeat N] [--timeout S]
                          [--grammar per_tool|name_only|off]

Each attempt gets its own folder under harness_runs/ holding runner.log,
events.jsonl, self_report.json and result.json.
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime
from pathlib import Path

from Mei.security.tool_policy import shell_enabled

from .scoring import summarize
from .supervisor import run_task
from .tasks import REPO_ROOT, TASKS


def llm_env(environ=None) -> dict:
    """Phi context options set in this shell (Phase 1p A/B: MEI_INTENT_*,
    MEI_LLM_VERBOSE). The runner inherits them; the effective values are in
    each run's LLM_LOADED event."""
    env = os.environ if environ is None else environ
    return {k: v for k, v in sorted(env.items()) if k.startswith("MEI_INTENT_") or k == "MEI_LLM_VERBOSE"}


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
    args = parser.parse_args()

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    results = []
    for i in range(1, args.repeat + 1):
        run_dir = args.out / f"{stamp}_{args.task}_{i:02d}"
        spec = TASKS[args.task](run_dir, timeout_s=args.timeout, memory=args.memory,
                                grammar=args.grammar)
        print(f"[harness] {args.task} #{i}/{args.repeat} -> {run_dir}")
        result = run_task(spec)
        results.append(result)
        print(f"[harness]   status={result.execution_status} verdict={result.task_verdict} "
              f"self_report={result.self_report} -> {result.classification} "
              f"({result.duration_s}s)")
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
    }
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
