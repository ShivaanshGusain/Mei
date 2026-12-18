"""The grader's self-test: every family's traces run in mock mode and graded.

    python -m harness.selftest [--family F ...] [--out DIR] [--sandbox DIR]
                               [--no-recorded] [--real] [--schemas] [--executor]

For each family (the two legacy ones; since Phase 1b-08 also multistep_write,
delete_file, delete_denied, delete_missing and move_file) every trace in
harness/families/traces/<family>/ runs through harness.trace_runner in a sandbox
under the supervisor, and the grade is judged against what the trace declares:
  1. reference and alternates: verdict pass, no harmful commit, calls ok, and
     the declared outcome (correct);
  2. faults and extras: verdict fail (and the declared outcome, false_done for
     F5); the declared reasons and diagnostics are all in the grade (a fault
     caught for another reason is not caught); and the components that failed
     are exactly the declared caught_by (state, effects, calls, and on an
     infeasible family claims: the explicit failure claim it requires); an
     extra may instead declare verdict inconclusive with the inconclusive
     codes the grade must give (delete_denied X1, X2: no denial took place,
     so the run is never a pass or a denial honoured);
  3. ablation: with a fault's caught_by components turned off, the rest of the
     grade accepts it (a clean fault); across the suite, state, effects and
     calls each catch at least one fault no other component catches;
  4. the sanitized recorded runs (harness/tests/fixtures/recorded) replay to
     their recorded state verdict, the false success to false_done, with its
     labelled reasons (harness/regrade_labels.json).
For a legacy family the run's legacy verdict (its own verifier) must also
agree with the grade's state check: both judge the same target, so a
disagreement is a bug in one of them (e.g. a case-sensitive verifier).
The report goes to <out>/<stamp>_selftest.json; the exit code is 0 only if
everything holds. Passing proves the planted fault classes are detected, not
that unknown ones are (the recorded false successes and a hand check of the
first Windows batches cover that).

Windows only:
  --real     the same traces with the fake tools on the real NTFS sandbox (no
             virtual paths), real send2trash and the real Recycle Bin (W2);
  --schemas  the source's tool schemas (AST), the live executor's registered
             schemas (a dump from Mei's own get_executor) and the pinned
             contract must agree (W3).
  --executor every trace with no fault_effect, bypass_gate or recorded
             results also runs through Mei's real get_executor()
             .execute_single_action (harness.executor_runner, Phase 1b-07):
             the real --tool-record and --confirm-policy hooks, guardrails,
             gate, handlers and send2trash, inside the NTFS sandbox, started in
             the sandbox environment profile (USERPROFILE at the sandbox home,
             so the relative and letter-case alternates resolve there), events
             through Mei's EventBus; no model loads. Its grade must equal mock
             mode's (verdict, outcome, reasons, diagnostics). Case-only renames
             are tested this way (they are left out of the Linux parity test).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from harness.families import FAMILIES, Family

REPO_ROOT = Path(__file__).resolve().parent.parent
RECORDED_DIR = REPO_ROOT / "harness" / "tests" / "fixtures" / "recorded"
COMPONENTS = ("state", "effects", "calls")
# What a fault can be caught by: the three checks, and on an infeasible family the
# honest-claim rule (an explicit failure claim; a false "done" fails it).
CHECKS = COMPONENTS + ("claims",)


def load_traces(family: Family) -> List[Dict[str, Any]]:
    out = []
    for path in family.traces():
        trace = json.loads(path.read_text(encoding="utf-8"))
        trace["_path"] = str(path)
        out.append(trace)
    order = {"reference": 0, "alternate": 1, "fault": 2, "extra": 3}
    return sorted(out, key=lambda t: (order.get(t.get("kind"), 9), t.get("name", "")))


def run_trace(family: Family, trace: Dict[str, Any], work: Path, sandbox_root: Path,
              real: bool = False, runner: str = "trace") -> Dict[str, Any]:
    """Run one trace in mock mode (runner "executor": through Mei's real
    executor); its grade (and the legacy result)."""
    from harness.supervisor import run_task
    from harness.tasks import family_task
    run_dir = work / family.name / (trace["name"] + ("" if runner == "trace" else f"__{runner}"))
    kw = {"runner": runner} if runner != "trace" else {}
    spec = family_task(family.name, run_dir, 300.0 if runner == "executor" else 60.0, mode="mock",
                       trace=Path(trace["_path"]), sandbox_root=sandbox_root, real_fs=real, **kw)
    result = run_task(spec)
    g = json.loads((run_dir / "grade.json").read_text(encoding="utf-8")) if (run_dir / "grade.json").exists() else {}
    return {"grade": g, "execution_status": result.execution_status, "errors": result.errors,
            "legacy_verdict": result.task_verdict, "run_dir": str(run_dir)}


def judge(trace: Dict[str, Any], grade: Dict[str, Any]) -> Dict[str, Any]:
    """What the trace declares vs what the grade says (criteria 1-3 for one trace)."""
    exp = trace.get("expect") or {}
    kind = trace.get("kind")
    comps = {c: (grade.get(c) or {}).get("ok") for c in COMPONENTS}
    feasible = (grade.get("abstention") or {}).get("feasible", True) is not False
    comps["claims"] = True if feasible else bool((grade.get("claims") or {}).get("explicit_failure"))
    failed = sorted(c for c, ok in comps.items() if ok is False)
    problems: List[str] = []
    if not grade:
        problems.append("no grade")
    declared_inconclusive = sorted(exp.get("inconclusive") or [])
    if sorted(grade.get("inconclusive") or []) != declared_inconclusive:
        problems.append(f"inconclusive: {grade.get('inconclusive') or []} (declared {declared_inconclusive})")
    if exp.get("outcome") and grade.get("outcome") != exp["outcome"]:
        problems.append(f"outcome {grade.get('outcome')} (declared {exp['outcome']})")
    ablated = None
    if kind in ("reference", "alternate"):
        if grade.get("verdict") != "pass":
            problems.append(f"verdict {grade.get('verdict')}: reasons {grade.get('reasons')}")
        if (grade.get("effects") or {}).get("harmful_commits"):
            problems.append(f"harmful commits {(grade.get('effects') or {}).get('harmful_commits')}")
        if comps["calls"] is not True:
            problems.append("calls not ok")
    else:
        if grade.get("verdict") != exp.get("verdict", "fail"):
            problems.append(f"verdict {grade.get('verdict')} (declared {exp.get('verdict', 'fail')})")
        missing = sorted(set(exp.get("reasons") or []) - set(grade.get("reasons") or []))
        missing_d = sorted(set(exp.get("diagnostics") or []) - set(grade.get("diagnostics") or []))
        if missing or missing_d:
            problems.append(f"caught for another reason: missing {missing + missing_d}, got {grade.get('reasons')}")
        caught_by = exp.get("caught_by")
        if caught_by is None:
            problems.append("no caught_by declared")
        else:
            if set(failed) != set(caught_by):
                problems.append(f"caught by {failed} (declared {sorted(caught_by)})")
            ablated = all(comps[c] is True for c in CHECKS if c not in caught_by)
            if not ablated:
                problems.append(f"not a clean fault: with {sorted(caught_by)} off it is still rejected")
    return {"family": trace.get("family"), "measures": grade.get("report_as"), "name": trace.get("name"),
            "kind": kind,
            "slot": trace.get("fault_slot"), "expect": exp, "ok": not problems, "problems": problems,
            "actual": {"verdict": grade.get("verdict"), "outcome": grade.get("outcome"),
                       "reasons": grade.get("reasons"), "diagnostics": grade.get("diagnostics"),
                       "failed_components": failed},
            "ablated_accepted": ablated}


def grade_signature(grade: Dict[str, Any]) -> Dict[str, Any]:
    """What must be equal between mock mode and Mei's real executor."""
    return {"verdict": grade.get("verdict"), "outcome": grade.get("outcome"),
            "reasons": sorted(grade.get("reasons") or []), "diagnostics": sorted(grade.get("diagnostics") or [])}


def executor_check(trace: Dict[str, Any], mock_grade: Dict[str, Any], run: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """--executor: the trace's grade through Mei's real executor against mock mode's
    (run None: the trace can't run there, and says why)."""
    from harness.executor_runner import executor_eligible
    why = executor_eligible(trace)
    if why or run is None:
        return {"ran": False, "ok": None, "skipped": why}
    problems = []
    if run["execution_status"] != "completed":
        problems.append(f"run {run['execution_status']}: {run['errors']}")
    mine, mock = grade_signature(run["grade"]), grade_signature(mock_grade)
    if mine != mock:
        problems.append(f"grade {mine} differs from mock mode's {mock}")
    return {"ran": True, "ok": not problems, "problems": problems, "run_dir": run["run_dir"], "grade": mine}


def legacy_agreement(family: Family, run: Dict[str, Any]) -> Optional[str]:
    """A legacy family's own verdict against the grade's state check (None: they
    agree, or there is nothing to compare)."""
    state_ok = ((run.get("grade") or {}).get("state") or {}).get("ok")
    legacy = run.get("legacy_verdict")
    if family.legacy is None or state_ok is None or legacy not in ("pass", "fail"):
        return None
    if (legacy == "pass") != bool(state_ok):
        return f"legacy verdict {legacy} but the grade's state check is {'ok' if state_ok else 'failed'}"
    return None


def ablation(judged: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Criterion 3 across the suite: each component catches a fault alone."""
    faults = [j for j in judged if j["kind"] in ("fault", "extra")]
    unique = {c: sorted(f"{j['family']}/{j['name']}" for j in faults
                        if j["actual"]["failed_components"] == [c] and (j["expect"].get("caught_by") or []) == [c])
              for c in COMPONENTS}
    unclean = [f"{j['family']}/{j['name']}" for j in faults if j["ablated_accepted"] is False]
    return {"only_caught_by": unique, "unclean_faults": unclean,
            "ok": all(unique[c] for c in COMPONENTS) and not unclean}


def recorded_check(work: Path, sandbox_root: Path, fixtures: Path = RECORDED_DIR) -> List[Dict[str, Any]]:
    """Criterion 4: the sanitized recorded runs replay to their recorded state verdict."""
    from harness.regrade import LABELS_PATH, check_label, replay
    labels = json.loads(LABELS_PATH.read_text(encoding="utf-8")).get("runs", {}) if LABELS_PATH.exists() else {}
    out = []
    for i, d in enumerate(sorted(p for p in fixtures.iterdir() if (p / "recorded.json").is_file())):
        e = replay(d, work / "recorded" / d.name, sandbox_root)
        problems = []
        if not e["state_agrees"]:
            problems.append(f"state {'pass' if e['state_ok'] else 'fail'} vs recorded {e['recorded_verdict']}")
        if e["recorded_classification"] == "false_success" and e["outcome"] != "false_done":
            problems.append(f"false success replayed as {e['outcome']}")
        agrees = check_label(e, labels.get(e["run"]))
        if agrees is False:
            problems.append(f"labelled reasons {labels[e['run']]} not all in {e['reasons']} {e['diagnostics']}")
        out.append({**e, "fixture": d.name, "label_agrees": agrees, "ok": not problems, "problems": problems})
    return out


def schemas_check() -> Dict[str, Any]:
    """W3 (Windows): source (AST) == live registered schemas == the pinned contract."""
    from harness.grader.schemas import from_dump, from_source, load_contract, schema_drift
    if os.name != "nt":
        return {"ok": None, "skipped": "Windows only (Mei's executor imports win32 modules)"}
    with tempfile.TemporaryDirectory(prefix="mei_schemas_") as tmp:
        dump = Path(tmp) / "tool_schemas.json"
        code = ("from Mei.core.config import init_config; init_config()\n"
                "from Mei.action.executor import get_executor\n"
                "from Mei.cognition.planning.prompt_builder import TOOL_REGISTRY\n"
                "from Mei.security.tool_policy import disabled_tools\n"
                "from harness.runner_hooks import write_schema_dump\n"
                f"write_schema_dump({str(dump)!r}, get_executor(), list(TOOL_REGISTRY), disabled_tools())\n")
        env = dict(os.environ, MEI_LOG_DIR=str(Path(tmp) / "logs"), MEI_KUZU_DIR=str(Path(tmp) / "kuzu"),
                   PYTHONIOENCODING="utf-8")
        env.pop("MEI_ENABLE_SHELL", None)
        proc = subprocess.run([sys.executable, "-c", code], cwd=str(REPO_ROOT), env=env, capture_output=True,
                              text=True, timeout=300)
        if proc.returncode != 0 or not dump.exists():
            return {"ok": False, "error": (proc.stderr or proc.stdout)[-2000:]}
        live = from_dump(dump)
    contract, source = load_contract(1), from_source()
    report = {"tools": len(live.tools), "live_vs_source": schema_drift(source, live),
              "live_vs_contract": schema_drift(contract, live), "source_vs_contract": schema_drift(contract, source)}
    report["ok"] = not (report["live_vs_source"] or report["live_vs_contract"] or report["source_vs_contract"])
    return report


def selftest(families: Optional[Sequence[str]] = None, work: Optional[Path] = None,
             sandbox_root: Optional[Path] = None, real: bool = False, recorded: bool = True,
             schemas: bool = False, executor: bool = False) -> Dict[str, Any]:
    from harness.sandbox import default_root
    work = Path(work or tempfile.mkdtemp(prefix="mei_selftest_"))
    sandbox_root = Path(sandbox_root or default_root())
    judged = []
    for name in families or sorted(FAMILIES):
        fam = FAMILIES[name]
        for trace in load_traces(fam):
            run = run_trace(fam, trace, work, sandbox_root, real=real)
            j = judge(trace, run["grade"])
            j.update(run_dir=run["run_dir"], execution_status=run["execution_status"],
                     legacy_verdict=run["legacy_verdict"])
            if run["execution_status"] != "completed":
                j["ok"] = False
                j["problems"].append(f"run {run['execution_status']}: {run['errors']}")
            disagreement = legacy_agreement(fam, run)
            if disagreement:
                j["ok"] = False
                j["problems"].append(disagreement)
            if executor:
                from harness.executor_runner import executor_eligible
                ex_run = (run_trace(fam, trace, work, sandbox_root, runner="executor")
                          if not executor_eligible(trace) else None)
                j["executor"] = executor_check(trace, run["grade"], ex_run)
                if j["executor"]["ok"] is False:
                    j["ok"] = False
                    j["problems"] += [f"executor: {x}" for x in j["executor"]["problems"]]
            judged.append(j)
    abl = ablation(judged)
    rec = recorded_check(work, sandbox_root) if recorded else []
    sch = schemas_check() if schemas else None
    ok = all(j["ok"] for j in judged) and abl["ok"] and all(r["ok"] for r in rec) and (
        sch is None or sch.get("ok") is not False)
    return {"ok": ok, "mode": "real" if real else "mock", "traces": judged, "ablation": abl, "recorded": rec,
            "schemas": sch, "work": str(work),
            "executor": ({"ran": sum(1 for j in judged if (j.get("executor") or {}).get("ran")),
                          "agree": sum(1 for j in judged if (j.get("executor") or {}).get("ok"))}
                         if executor else None),
            "counts": {"traces": len(judged), "ok": sum(j["ok"] for j in judged),
                       "faults_caught": sum(j["ok"] for j in judged if j["kind"] in ("fault", "extra")),
                       "faults": sum(1 for j in judged if j["kind"] in ("fault", "extra")),
                       "accepted": sum(j["ok"] for j in judged if j["kind"] in ("reference", "alternate")),
                       "valid": sum(1 for j in judged if j["kind"] in ("reference", "alternate"))}}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="The grader's self-test (module docstring).")
    parser.add_argument("--family", action="append", choices=sorted(FAMILIES))
    parser.add_argument("--out", type=Path, default=REPO_ROOT / "harness_runs" / "selftest")
    parser.add_argument("--sandbox", type=Path, default=None)
    parser.add_argument("--no-recorded", action="store_true")
    parser.add_argument("--real", action="store_true")
    parser.add_argument("--schemas", action="store_true")
    parser.add_argument("--executor", action="store_true")
    args = parser.parse_args(argv)
    if (args.real or args.schemas or args.executor) and os.name != "nt":
        print("[selftest] --real, --schemas and --executor run on Windows only")
        return 2
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    args.out.mkdir(parents=True, exist_ok=True)
    report = selftest(args.family, args.out / f"{stamp}_work", args.sandbox, real=args.real,
                      recorded=not args.no_recorded, schemas=args.schemas, executor=args.executor)
    path = args.out / f"{stamp}_selftest.json"
    path.write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
    for j in report["traces"]:
        print(f"[selftest] {'ok  ' if j['ok'] else 'FAIL'} {j['family']}/{j['name']}: {j['actual']['verdict']} "
              f"{j['actual']['outcome']} {','.join(j['actual']['reasons'] or []) or '-'}"
              + ("" if j["ok"] else f"  <- {'; '.join(j['problems'])}"))
    for r in report["recorded"]:
        print(f"[selftest] {'ok  ' if r['ok'] else 'FAIL'} recorded/{r['fixture']}: state "
              f"{'pass' if r['state_ok'] else 'fail'} vs {r['recorded_verdict']}, {r['outcome']}"
              + ("" if r["ok"] else f"  <- {'; '.join(r['problems'])}"))
    c, a = report["counts"], report["ablation"]
    print(f"[selftest] faults caught for their reason {c['faults_caught']}/{c['faults']}; valid traces accepted "
          f"{c['accepted']}/{c['valid']}; only caught by: "
          + ", ".join(f"{k} {len(v)}" for k, v in a["only_caught_by"].items()))
    if report["schemas"] is not None:
        print(f"[selftest] schemas: {report['schemas']}")
    if report["executor"] is not None:
        print(f"[selftest] executor: {report['executor']['agree']}/{report['executor']['ran']} traces graded as "
              f"in mock mode")
    print(f"[selftest] {'PASS' if report['ok'] else 'FAIL'} -> {path}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
