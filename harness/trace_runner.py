"""Mock-mode runner: replays a scripted trace through the fake executor
(harness.fake_tools) inside a sandbox, and writes what harness.mei_runner
writes, so the same grader adapter reads both. It loads no models and never
imports Mei.

    python -P -m harness.trace_runner --trace T.json --world world.json
        --events-out events.jsonl --self-report-out self_report.json
        [--tool-record tool_calls.jsonl] [--confirm-policy policy.json [--confirm-record ...]]
        [--command TEXT]

Output, as from mei_runner: events.jsonl (runner_started, bootstrap_done,
mei_event records with Mei's event names and payloads, runner_finished or
runner_crashed), self_report.json, and on stdout (the supervisor's runner.log)
the log lines the grader reads: "[MicroPlanner] Step N verifies what step M
already confirmed ...", "[Memory] Sequence has verified evidence: ...",
"[Pipeline] Could not decompose: ...", "[MicroPlanner] Step refused before
planning: ...", "[PermissionGate] ...". The harness hooks are the real ones
(harness.runner_hooks) on the fake executor: tool_calls.jsonl at both levels
and confirmations.jsonl, with the same meaning as in a real run.

Trace file (DESIGN.md Appendix A):
  {"family", "name", "kind": reference|alternate|fault|extra, "fault_slot",
   "expect": {...}  (read by the self-test, not here),
   "command": optional command text,
   "markers": {"no_plan": bool, "refused_before_planning": "reason"},
   "steps": [{"id", "description", "menu": [...], "by_previous": bool,
              "continue_on_failure": bool (a failed step doesn't end the plan: a core
                                     that goes on after a refusal; PLAN_FAILED comes at the end),
              "attempts": [{"action", "parameters", "outcome": executed|no_tool|blocked_off_menu|
                            blocked_type_mismatch|blocked_duplicate|unparseable,
                            "fault_effect": none|permanent|truncate|copy|fail, "bypass_gate": bool,
                            "recorded_ok": bool (replays: see below)}]}],
   "fs_ops": [{"after_step": N, "op": write|truncate|remove|copy|move|mkdir|touch, "path", "dest", "content"}]
             (path and dest must lie inside the sandbox root: anything else stops the run),
   "claims": {"plan_completed": bool, "sequence_verified": bool,
              "evidence": {"<step id>": "verified"|...},
              "step_events": [{"after_step": N, "action", "parameters", "data"}]},
   "self_report": auto|success|failure,
   "confirm_policy": family|deny_all|{"approve": [...], "default": ...},
   "literal": bool (a replay: strings are taken as they are, no placeholders),
   "fixtures": {Desktop-relative name: text or null (a folder)} and
   "unwatched": [folder names the journal doesn't descend into], read by the
   mock task at setup (harness/tasks.py), not here: a user's file in a place
   no snapshot covers (Phase 1b-08, delete_file X3/X4)}
Placeholders in strings: {id}, {ID} (the id in capitals), {n4}, {phrase},
{phrase_truncated}, {desktop}, {documents}, {downloads}, {home}, {cwd} and
every world var.

Replays of recorded runs (harness/regrade.py) mark each executed attempt with
recorded_ok, what the recorded run's call returned. A call that failed then
is replayed without its effect (fault "fail"). A call that succeeded then but
fails under today's semantics is logged "[Replay] divergence ..." (the grade's
replay_divergence) and the step still counts as done, so the rest of the
recorded run is replayed as it happened. Path
placeholders are Mei's Windows paths (C:\\Users\\Asus\\Desktop), mapped into the
sandbox by world.virtual; with no virtual map (the real NTFS sandbox) they are
the host paths.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from harness.fake_tools import Context, FakeExecutor
from harness.grader.paths import World, is_within, path_key, to_virtual
from harness.grader.trace import OUTCOMES, USER_DECISION_CODES
from harness.runner_hooks import check_policy, install_runner_hooks

_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def trace_values(world: World) -> Dict[str, str]:
    """Placeholder values: Mei paths for the folders, the run id and the world's vars."""
    mei = (lambda host: to_virtual(host, world) or host)
    values = {"desktop": mei(world.desktop), "documents": mei(world.documents), "downloads": mei(world.downloads),
              "home": mei(world.home), "cwd": mei(world.proc_cwd), "id": world.run_id,
              "ID": (world.run_id or "").upper()}
    values.update({k: str(v) for k, v in (world.vars or {}).items()})
    if "phrase" in values and "phrase_truncated" not in values:
        values["phrase_truncated"] = values["phrase"][:-4]
    return values


def fill(value: Any, values: Dict[str, str]) -> Any:
    """Placeholders filled in every string of value (dicts and lists too). An
    unknown placeholder raises KeyError, so a typo in a trace can't pass."""
    if isinstance(value, str):
        def sub(m):
            if m.group(1) not in values:
                raise KeyError(f"unknown placeholder {{{m.group(1)}}} in {value!r}")
            return values[m.group(1)]
        return _PLACEHOLDER.sub(sub, value)
    if isinstance(value, dict):
        return {k: fill(v, values) for k, v in value.items()}
    if isinstance(value, list):
        return [fill(v, values) for v in value]
    return value


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


class Runner:
    """Replays a trace through an executor. context_factory makes the step
    context (the fake tools' Context; harness.executor_runner passes Mei's
    ExecutionContext.empty)."""

    def __init__(self, trace: Dict[str, Any], world: World, executor: FakeExecutor,
                 event: Callable[..., None], log: Callable[[str], None],
                 context_factory: Callable[[], Any] = Context) -> None:
        self.trace, self.world, self.ex = trace, world, executor
        self.event, self.log = event, log
        self.context_factory = context_factory
        self.values = trace_values(world)
        self.literal = bool(trace.get("literal"))

    def fill(self, value: Any) -> Any:
        return value if self.literal else fill(value, self.values)

    def mei_event(self, name: str, source: str, **data) -> None:
        self.event("mei_event", event=name, source=source, data=_jsonable(data))

    def _in_sandbox(self, raw: Any, op: Dict[str, Any]) -> str:
        """The host path of an fs_op's path or dest, which must lie inside the
        sandbox root (not the root itself). to_host passes any absolute host path
        through (and every path with no virtual map), so the mapping alone
        confines nothing; a trace's raw effects get the fake executor's check."""
        host = self.ex.host(self.fill(raw))
        root = self.world.sandbox_root
        if (host is None or not root or not is_within(host, root, self.world)
                or path_key(host, self.world) == path_key(root, self.world)):
            raise ValueError(f"fs_op {op!r} points outside the sandbox")
        return host

    def apply_fs_ops(self, after_step: Any) -> None:
        for op in self.trace.get("fs_ops") or []:
            if op.get("after_step") != after_step:
                continue
            kind = op.get("op")
            path = self._in_sandbox(op.get("path"), op)
            dest = self._in_sandbox(op.get("dest"), op) if op.get("dest") else None
            content = self.fill(op.get("content", ""))
            if kind in ("write", "touch"):
                os.makedirs(os.path.dirname(path), exist_ok=True)
                if kind == "touch" and os.path.exists(path):
                    os.utime(path)
                else:
                    with open(path, "w", encoding="utf-8", newline="") as f:
                        f.write(content if kind == "write" else "")
            elif kind == "truncate":
                with open(path, "r+", encoding="utf-8", newline="") as f:
                    f.truncate(int(op.get("size", 0)))
            elif kind == "remove":
                shutil.rmtree(path) if os.path.isdir(path) else os.unlink(path)
            elif kind == "copy":
                shutil.copytree(path, dest) if os.path.isdir(path) else shutil.copy2(path, dest)
            elif kind == "move":
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                os.rename(path, dest)
            elif kind == "mkdir":
                os.makedirs(path, exist_ok=True)
            else:
                raise ValueError(f"unknown fs_op {kind!r}")

    def run(self) -> bool:
        """Replay the steps the way MicroPlanner runs a sequence. True: every step ended ok."""
        t = self.trace
        claims = t.get("claims") or {}
        evidence_claims = {str(k): v for k, v in (claims.get("evidence") or {}).items()}
        markers = t.get("markers") or {}
        if markers.get("no_plan"):
            self.log(f"[Pipeline] Could not decompose: '{self.trace.get('command', '')}'")
            return False
        ctx = self.context_factory()
        previous = None
        all_ok = True
        plan_failed: Optional[Dict[str, Any]] = None      # a failure a later step was allowed to follow
        for i, step in enumerate(t.get("steps") or []):
            sid = step.get("id", i + 1)
            desc = self.fill(step.get("description") or f"Step {sid}")
            attempts = step.get("attempts") or []
            menu = list(step.get("menu") or dict.fromkeys(a.get("action") for a in attempts if a.get("action")))
            if i == 0 and markers.get("refused_before_planning"):
                reason = markers["refused_before_planning"]
                self.log(f"[MicroPlanner] Step refused before planning: {reason}")
                self.mei_event("PLAN_STEP_FAILED", "MicroPlanner", action="", parameters={}, error=reason)
                self.mei_event("PLAN_FAILED", "MicroPlanner")
                return False
            if step.get("by_previous"):
                self.log(f"[MicroPlanner] Step {sid} verifies what step {previous} already confirmed "
                         f"(trace: the previous step's evidence); no tool call")
                previous = sid
                self.apply_fs_ops(sid)
                continue
            success, declined, last_error, last_call = False, None, None, None
            for n, att in enumerate(attempts):
                outcome = att.get("outcome", "executed")
                if outcome not in OUTCOMES:
                    raise ValueError(f"unknown attempt outcome {outcome!r}")
                action = att.get("action")
                params = self.fill(att.get("parameters") or {})
                base = dict(step_id=sid, step_description=desc, attempt=n, grammar_mode="mock", tool_names=menu,
                            action=action if outcome != "unparseable" else None,
                            parameters=params if outcome != "unparseable" else {}, prompt=None)
                if outcome != "executed":
                    self.mei_event("TOOL_CALL_PROPOSED", "MicroPlanner", outcome=outcome, **base)
                    last_error = f"attempt {n}: {outcome}"
                    continue
                raw = _jsonable(params)
                recorded_ok = att.get("recorded_ok")
                self.ex.set_fault("fail" if recorded_ok is False else att.get("fault_effect"))
                self.ex.bypass_gate = bool(att.get("bypass_gate"))
                try:
                    result = self.ex.execute_single_action(action, params, ctx)
                finally:
                    self.ex.set_fault(None)
                    self.ex.bypass_gate = False
                ok = bool(result.success)
                base["parameters"] = raw
                self.mei_event("TOOL_CALL_PROPOSED", "MicroPlanner", outcome="executed", **base,
                               result_success=ok, verify_ok=ok, error=result.error, error_code=result.error_code,
                               evidence=evidence_claims.get(str(sid), "verified") if ok else None)
                last_call = (action, params)
                if not ok and recorded_ok is True:
                    self.log(f"[Replay] divergence at step {sid} attempt {n}: {action} succeeded in the "
                             f"recorded run, today it fails ({result.error_code or result.error}); "
                             f"replayed without its effect")
                    success = True
                    break
                if ok:
                    self.mei_event("PLAN_STEP_COMPLETED", "MicroPlanner", action=action, parameters=params,
                                   method_used=result.method_used, duration_ms=0, data=result.data)
                    success = True
                    break
                last_error = result.error
                if result.error_code in USER_DECISION_CODES:
                    declined = result.error
                    break
            for extra in claims.get("step_events") or []:
                if extra.get("after_step") == sid:
                    self.mei_event("PLAN_STEP_COMPLETED", "MicroPlanner", action=extra.get("action"),
                                   parameters=self.fill(extra.get("parameters") or {}),
                                   method_used=extra.get("method_used", "filesystem"), duration_ms=0,
                                   data=self.fill(extra.get("data") or {}))
            self.apply_fs_ops(sid)
            if not success:
                action, params = last_call or (None, {})
                self.mei_event("PLAN_STEP_FAILED", "MicroPlanner", action=action or "", parameters=params or {},
                               error=last_error or "unknown error")
                all_ok = False
                if step.get("continue_on_failure"):
                    if plan_failed is None or (declined and not plan_failed):
                        plan_failed = {"reason": declined, "error": declined} if declined else {}
                    continue
                self.mei_event("PLAN_FAILED", "MicroPlanner", **({"reason": declined, "error": declined}
                                                                if declined else (plan_failed or {})))
                plan_failed = None
                break
            previous = sid
        if plan_failed is not None:
            self.mei_event("PLAN_FAILED", "MicroPlanner", **plan_failed)
        return all_ok

    def finish(self, all_ok: bool) -> bool:
        """PLAN_COMPLETED and the memory line as Mei writes them, plus any claims the
        trace adds (a false self-report). Returns the self-report."""
        claims = self.trace.get("claims") or {}
        if all_ok or claims.get("plan_completed"):
            self.mei_event("PLAN_COMPLETED", "Pipeline", execution_id="", duration_ms=0.0, success=True)
        verified = claims.get("sequence_verified", all_ok if all_ok else None)
        if verified is not None:
            self.log(f"[Memory] Sequence has verified evidence: {bool(verified)}")
        report = self.trace.get("self_report", "auto")
        if report == "auto":
            return all_ok
        if report not in ("success", "failure"):
            raise ValueError(f"unknown self_report {report!r}")
        return report == "success"


def confirm_policy_for(trace: Dict[str, Any], family_policy: Optional[str], world: World):
    """The policy this run's confirmer answers from (None: no confirmer, as headless Mei)."""
    choice = trace.get("confirm_policy", "family")
    if choice == "family":
        return json.loads(Path(family_policy).read_text(encoding="utf-8")) if family_policy else None
    if choice == "deny_all":
        return {"approve": [], "default": "denied"}
    if isinstance(choice, dict):
        return check_policy(fill(choice, trace_values(world)))
    raise ValueError(f"unknown confirm_policy {choice!r}")


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--trace", required=True)
    parser.add_argument("--world", required=True)
    parser.add_argument("--events-out", required=True)
    parser.add_argument("--self-report-out", required=True)
    parser.add_argument("--tool-record", default=None)
    parser.add_argument("--confirm-policy", default=None)
    parser.add_argument("--confirm-record", default=None)
    parser.add_argument("--command", default=None)
    parser.add_argument("--trash", choices=["mock", "send2trash"], default="mock")
    return parser.parse_args(argv)


def run(args) -> int:
    lock = threading.Lock()

    def record(event_type: str, **payload) -> None:
        line = {"type": event_type, "t": time.time(), **payload}
        with lock, open(args.events_out, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(line, default=str) + "\n")

    def log(line: str) -> None:
        print(line, flush=True)

    def write_self_report(data: dict) -> None:
        with open(args.self_report_out, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, default=str)

    started = time.time()
    trace: Dict[str, Any] = {}
    try:
        trace = json.loads(Path(args.trace).read_text(encoding="utf-8"))
        world = World.load(args.world)
        command = args.command or fill(trace.get("command") or "", trace_values(world))
        trace["command"] = command
    except Exception:
        record("runner_started", command=args.command or "", memory="fresh")
        write_self_report({"self_report": "failure", "returned": None, "error": "bad trace or world"})
        record("runner_crashed", error=traceback.format_exc())
        traceback.print_exc()
        return 1
    record("runner_started", command=command, memory="fresh")
    try:
        executor = FakeExecutor(world, trash=args.trash, log=log,
                                notify=lambda name, **data: record("mei_event", event=name, source="PermissionGate",
                                                                   data=_jsonable(data)))
        policy = confirm_policy_for(trace, args.confirm_policy, world)
        record_path = args.confirm_record or os.path.join(os.path.dirname(os.path.abspath(args.events_out)),
                                                          "confirmations.jsonl")
        install_runner_hooks(executor, tool_record=args.tool_record, confirm_policy=policy,
                             confirm_record=record_path if policy is not None else None,
                             set_confirmer=executor.set_confirmer, locate=executor.host,
                             case_insensitive=world.case_insensitive, path_key=lambda p: path_key(p, world))
        record("bootstrap_done", seconds=round(time.time() - started, 2))
        runner = Runner(trace, world, executor, record, log)
        command_started = time.time()
        ok = runner.finish(runner.run())
        write_self_report({"self_report": "success" if ok else "failure", "returned": ok,
                           "command_seconds": round(time.time() - command_started, 2),
                           "total_seconds": round(time.time() - started, 2)})
        record("runner_finished", returned=ok)
        return 0
    except BaseException as exc:
        write_self_report({"self_report": "failure", "returned": None, "error": f"{type(exc).__name__}: {exc}"})
        record("runner_crashed", error=traceback.format_exc())
        traceback.print_exc()
        return 1


def main() -> None:
    code = run(parse_args())
    sys.stdout.flush()
    sys.stderr.flush()
    sys.exit(code)


if __name__ == "__main__":
    main()
