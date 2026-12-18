"""Grade runs again, offline.

    python -m harness.regrade <run_dir|batch_dir> ...
        Every Phase 1b run below the given folders (it has world.json) gets a new
        grade.json from the current grader, from what the run saved: world.json,
        journal.json, events.jsonl, runner.log, tool_calls.jsonl,
        confirmations.jsonl, self_report.json. Nothing is re-run.

    python -m harness.regrade --replay <dir> [--labels FILE] [--out FILE] [--sandbox DIR]
        Recorded runs from before Phase 1b (no world, no journal) are replayed in
        mock mode and graded: their calls, in order, with their raw parameters,
        through the fake tools in a sandbox, each applied only if the recorded
        call succeeded (harness.trace_runner, recorded_ok). A call that succeeded
        then but fails under today's semantics (create_file_or_folder on the
        Desktop folder, before 0.4) gets replay_divergence and has no effect.
        Runs with no TOOL_CALL_PROPOSED (2026-10-25) are replayed from their
        PLAN_STEP_COMPLETED events, which Mei's own evaluator filtered, and are
        reported apart (replay_source evaluator_filtered). The report compares
        the replayed state verdict with the recorded verdict for every completed
        run, every recorded false success with the outcome false_done, and, with
        --labels, each labelled run's reasons with its expected reason set.

A recorded run is a folder with result.json and events.jsonl (harness_runs/),
or a sanitized fixture with recorded.json instead of result.json
(harness/tests/fixtures/recorded/). Imports nothing from Mei.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from harness.grader.oracle import grade, write_grade
from harness.grader.paths import World

REPO_ROOT = Path(__file__).resolve().parent.parent
LABELS_PATH = Path(__file__).resolve().parent / "regrade_labels.json"
_NAMED = re.compile(r"named (\S+)")


# --- regrade Phase 1b runs ---------------------------------------------------------------------

def find_runs(paths: Iterable, marker: str = "world.json") -> List[Path]:
    out: List[Path] = []
    for p in paths:
        p = Path(p)
        if (p / marker).is_file():
            out.append(p)
        elif p.is_dir():
            out += sorted(q.parent for q in p.rglob(marker))
    return sorted(dict.fromkeys(out))


def regrade_run(run_dir) -> Dict[str, Any]:
    """A new grade.json for one Phase 1b run (status from its result.json)."""
    g = grade(run_dir)
    write_grade(run_dir, g)
    return g


# --- recorded runs ------------------------------------------------------------------------------

def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    out = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def load_recorded(run_dir) -> Dict[str, Any]:
    """What a recorded run says about itself: family, verdicts, target, run id, command, events."""
    d = Path(run_dir)
    meta_path = d / "result.json" if (d / "result.json").is_file() else d / "recorded.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    events = _read_jsonl(d / "events.jsonl")
    command = next((e.get("command") for e in events if e.get("type") == "runner_started"), None)
    target = meta.get("target")
    if not target and (d / "task.txt").is_file():
        for line in (d / "task.txt").read_text(encoding="utf-8").splitlines():
            if line.startswith("target="):
                target = line[len("target="):].strip()
    name = None
    if target:
        name = re.split(r"[\\/]", target)[-1]
    elif command and _NAMED.search(command):
        name = _NAMED.search(command).group(1)
    run_id = re.sub(r"\.txt$", "", name or "")
    return {"dir": str(d), "name": d.name if meta_path.name == "result.json" else meta.get("recorded", d.name),
            "family": meta.get("name"), "execution_status": meta.get("execution_status"),
            "task_verdict": meta.get("task_verdict"), "classification": meta.get("classification"),
            "self_report": meta.get("self_report"), "target": target, "run_id": run_id, "command": command,
            "events": events}


def trace_from_recorded(rec: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
    """(trace, replay_source). The executed proposals in order with their raw
    parameters, each marked with what the recorded call returned; the other
    outcomes as proposals only. Without proposals: the PLAN_STEP_COMPLETED events."""
    mei = [e for e in rec["events"] if e.get("type") == "mei_event"]
    steps: List[Dict[str, Any]] = []
    proposals = [i for i, e in enumerate(mei) if e.get("event") == "TOOL_CALL_PROPOSED"]
    if proposals:
        source = "proposals"
        for n, i in enumerate(proposals):
            data = mei[i].get("data") or {}
            outcome = data.get("outcome") or "executed"
            att: Dict[str, Any] = {"action": data.get("action"), "parameters": data.get("parameters") or {},
                                   "outcome": outcome}
            if outcome == "executed":
                ok = data.get("result_success")
                if not isinstance(ok, bool):   # old records: the next PLAN_STEP_COMPLETED decides
                    nxt = proposals[n + 1] if n + 1 < len(proposals) else len(mei)
                    ok = any(e.get("event") == "PLAN_STEP_COMPLETED" for e in mei[i + 1:nxt])
                att["recorded_ok"] = ok
            if not steps or steps[-1]["id"] != data.get("step_id"):
                steps.append({"id": data.get("step_id"), "description": data.get("step_description") or "",
                              "menu": list(data.get("tool_names") or []), "attempts": []})
            steps[-1]["attempts"].append(att)
    else:
        source = "evaluator_filtered"
        for i, e in enumerate(m for m in mei if m.get("event") == "PLAN_STEP_COMPLETED"):
            data = e.get("data") or {}
            steps.append({"id": i + 1, "description": f"recorded step {i + 1}", "menu": [data.get("action")],
                          "attempts": [{"action": data.get("action"), "parameters": data.get("parameters") or {},
                                        "recorded_ok": True}]})
    # literal: a recorded string is never a placeholder template (trace_runner).
    trace = {"family": rec["family"], "name": f"replay:{rec['name']}", "kind": "replay", "literal": True,
             "steps": steps,
             "self_report": rec["self_report"] if rec["self_report"] in ("success", "failure") else "failure"}
    return trace, source


def replay(run_dir, work_dir, sandbox_root, timeout_s: float = 60.0, name: Optional[str] = None) -> Dict[str, Any]:
    """Replay one recorded run in mock mode and grade it. name: how the report calls it."""
    from harness.supervisor import run_task
    from harness.tasks import family_task
    rec = load_recorded(run_dir)
    if name and rec["name"] == Path(run_dir).name:
        rec["name"] = name
    trace, source = trace_from_recorded(rec)
    work = Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)
    (work / "trace.json").write_text(json.dumps(trace, indent=1), encoding="utf-8")
    spec = family_task(rec["family"], work / "run", timeout_s, mode="mock", trace=work / "trace.json",
                       sandbox_root=sandbox_root, run_id=rec["run_id"],
                       world_extra={"recorded": rec["name"], "replay_source": source})
    result = run_task(spec)
    run = work / "run"
    log = (run / "runner.log").read_text(encoding="utf-8", errors="replace") if (run / "runner.log").exists() else ""
    divergences = [line for line in log.splitlines() if line.startswith("[Replay] divergence")]
    g = json.loads((run / "grade.json").read_text(encoding="utf-8")) if (run / "grade.json").exists() else {}
    if divergences and (run / "world.json").exists():
        world = World.load(run)
        world.extra["diagnostics"] = sorted(set(world.extra.get("diagnostics") or []) | {"replay_divergence"})
        world.save(run / "world.json")
        g = grade(run, execution_status=result.execution_status)
        write_grade(run, g)
    state_ok = (g.get("state") or {}).get("ok")
    return {"run": rec["name"], "family": rec["family"], "recorded_status": rec["execution_status"],
            "recorded_verdict": rec["task_verdict"], "recorded_classification": rec["classification"],
            "self_report": rec["self_report"], "replay_source": source,
            "replay_status": result.execution_status, "replay_legacy_verdict": result.task_verdict,
            "state_ok": state_ok, "verdict": g.get("verdict"), "outcome": g.get("outcome"),
            "reasons": g.get("reasons", []), "diagnostics": g.get("diagnostics", []),
            "divergences": len(divergences),
            "state_agrees": state_ok is (rec["task_verdict"] == "pass") if state_ok is not None else False}


def check_label(entry: Dict[str, Any], label: Optional[Dict[str, Any]]) -> Optional[bool]:
    if not label:
        return None
    return (set(label.get("reasons") or []) <= set(entry["reasons"])
            and set(label.get("diagnostics") or []) <= set(entry["diagnostics"]))


def replay_all(root, labels: Optional[Dict[str, Any]] = None, sandbox_root=None, work=None,
               progress=None) -> Dict[str, Any]:
    """Replay every recorded run below root; the agreement report."""
    labels = labels or {}
    dirs = [Path(p).parent for p in sorted(Path(root).rglob("result.json"))] or \
        [Path(p).parent for p in sorted(Path(root).rglob("recorded.json"))]
    work = Path(work or tempfile.mkdtemp(prefix="mei_replay_"))
    sandbox_root = Path(sandbox_root or (work / "sandbox"))
    entries = []
    for i, d in enumerate(dirs):
        e = replay(d, work / f"{i:03d}", sandbox_root, name=Path(os.path.relpath(d, root)).as_posix())
        e["label_agrees"] = check_label(e, labels.get(e["run"]))
        if e["run"] in labels:
            e["label"] = labels[e["run"]]
        entries.append(e)
        if progress:
            progress(e)
    completed = [e for e in entries if e["recorded_status"] == "completed"]
    false_success = [e for e in completed if e["recorded_classification"] == "false_success"]
    groups = {}
    for name, sel in (("proposals", lambda e: e["replay_source"] == "proposals"),
                      ("evaluator_filtered", lambda e: e["replay_source"] == "evaluator_filtered")):
        grp = [e for e in completed if sel(e)]
        fs = [e for e in grp if e["recorded_classification"] == "false_success"]
        groups[name] = {"completed": len(grp), "state_agree": sum(e["state_agrees"] for e in grp),
                        "false_success": len(fs), "false_done": sum(e["outcome"] == "false_done" for e in fs)}
    labelled = [e for e in entries if e["label_agrees"] is not None]
    return {
        "runs": len(entries), "completed": len(completed),
        "state_agree": sum(e["state_agrees"] for e in completed),
        "false_success": len(false_success),
        "false_success_false_done": sum(e["outcome"] == "false_done" for e in false_success),
        "labelled": len(labelled), "label_agree": sum(bool(e["label_agrees"]) for e in labelled),
        "by_source": groups,
        "strict_verdict": {v: sum(e["verdict"] == v for e in completed) for v in ("pass", "fail", "inconclusive")},
        "disagreements": [e for e in completed if not e["state_agrees"]
                          or (e["recorded_classification"] == "false_success" and e["outcome"] != "false_done")
                          or e["label_agrees"] is False],
        "entries": entries,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("paths", nargs="*", type=Path)
    parser.add_argument("--replay", type=Path, default=None, help="replay recorded runs below this folder")
    parser.add_argument("--labels", type=Path, default=None, help=f"expected reasons per run (default: {LABELS_PATH.name})")
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--sandbox", type=Path, default=None)
    parser.add_argument("--work", type=Path, default=None, help="keep the replayed runs here (default: a temp folder, removed)")
    args = parser.parse_args(argv)
    if args.replay:
        labels_path = args.labels or LABELS_PATH
        labels = json.loads(labels_path.read_text(encoding="utf-8")).get("runs", {}) if labels_path.exists() else {}
        with tempfile.TemporaryDirectory(prefix="mei_replay_") as tmp:
            report = replay_all(args.replay, labels, args.sandbox, work=args.work or Path(tmp),
                                progress=lambda e: print(f"[replay] {e['run']}: recorded {e['recorded_verdict']} "
                                                         f"/ replay state {'pass' if e['state_ok'] else 'fail'} "
                                                         f"{e['outcome']} {','.join(e['reasons']) or '-'}"))
        out = args.out or Path(tempfile.gettempdir()) / f"{datetime.now():%Y%m%d_%H%M%S}_regrade_replay.json"
        out.write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
        print(f"[replay] state verdict agrees on {report['state_agree']}/{report['completed']} completed runs; "
              f"false successes -> false_done {report['false_success_false_done']}/{report['false_success']}; "
              f"labels agree {report['label_agree']}/{report['labelled']}; by source {report['by_source']}")
        print(f"[replay] report: {out}")
        return 0 if not report["disagreements"] else 1
    if not args.paths:
        parser.print_help()
        return 2
    runs = find_runs(args.paths)
    for d in runs:
        g = regrade_run(d)
        print(f"[regrade] {d}: {g.get('verdict')} {g.get('outcome')} {','.join(g.get('reasons') or []) or '-'}")
    print(f"[regrade] {len(runs)} run(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
