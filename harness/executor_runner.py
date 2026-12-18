"""selftest --executor (Windows, no models): a trace's attempts through Mei's
real executor, in the sandbox profile.

    python -P -m harness.executor_runner --trace T.json --world world.json
        --events-out events.jsonl --self-report-out self_report.json
        --config <repo>/config.yaml [--kuzu-dir DIR] [--tool-record tool_calls.jsonl]
        [--confirm-policy policy.json [--confirm-record ...]] [--command TEXT]

Started as a sandbox runner is (harness/sandbox.py: USERPROFILE at the sandbox
home, an allowlisted environment, python -P in <sandbox>/cwd), it boots Mei as
harness.mei_runner does up to the executor: init_config(--config), the
memory directory (--kuzu-dir, as --memory fresh), the event-bus recorder,
get_executor(), and the real hooks (harness.runner_hooks: tool_calls.jsonl at
both levels, the scripted confirmer through Mei's set_confirmer). It then
replays the trace with harness.trace_runner.Runner, the trace standing in for
the planner: each executed attempt goes to Mei's real
PlanExecutor.execute_single_action with a real ExecutionContext (policy, the
model-consent strip, the path rewrite, the guardrails, validation, the
permission gate, the handlers, send2trash), and the runner's own events
(TOOL_CALL_PROPOSED, PLAN_STEP_*, PLAN_COMPLETED / PLAN_FAILED) are emitted
through Mei's EventBus, so events.jsonl is written by the same subscriber as
in a real run. No model loads.

Mei's tools don't lie on request: a trace with a fault_effect, a bypass_gate
or recorded results (a replay) can't run here and is refused before anything
starts (executor_eligible). The self-test runs every other trace this way and
requires the grade to equal mock mode's (harness/selftest.py --executor).

The replay core (run_trace) takes the executor, the event emitter and the
context factory, so the Linux tests drive it with Mei's real PlanExecutor
(loaded with stand-ins for its Windows-only imports) and the fake tools.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from harness.grader.paths import World, to_host
from harness.trace_runner import Runner, _jsonable, confirm_policy_for, fill, trace_values


def executor_eligible(trace: Dict[str, Any]) -> List[str]:
    """Why a trace can't run on Mei's real executor ([] when it can)."""
    why = []
    for step in trace.get("steps") or []:
        for att in step.get("attempts") or []:
            if att.get("fault_effect") not in (None, ""):
                why.append(f"step {step.get('id')}: fault_effect {att['fault_effect']}")
            if att.get("bypass_gate"):
                why.append(f"step {step.get('id')}: bypass_gate")
            if "recorded_ok" in att:
                why.append(f"step {step.get('id')}: a recorded replay")
    return why


class ExecutorAdapter:
    """What trace_runner.Runner asks of an executor, over Mei's PlanExecutor."""

    def __init__(self, executor: Any, world: World) -> None:
        self.executor, self.world = executor, world

    @property
    def bypass_gate(self) -> bool:
        return False

    @bypass_gate.setter
    def bypass_gate(self, value: bool) -> None:
        if value:
            raise ValueError("Mei's real executor can't skip its gate (bypass_gate)")

    def set_fault(self, fault: Optional[str]) -> None:
        if fault is not None:
            raise ValueError(f"Mei's real tools can't be made to lie (fault_effect {fault})")

    def execute_single_action(self, action: str, parameters: Dict[str, Any], context: Any = None):
        return self.executor.execute_single_action(action, parameters, context)

    def host(self, mei: Any) -> Optional[str]:
        return to_host(mei, self.world)


class BusRunner(Runner):
    """Runner whose events go through an emitter (Mei's EventBus in a real run)."""

    def __init__(self, trace, world, executor, emit_event: Callable[[str, str, Dict[str, Any]], None], log,
                 context_factory) -> None:
        super().__init__(trace, world, executor, event=lambda *a, **k: None, log=log,
                         context_factory=context_factory)
        self.emit_event = emit_event

    def mei_event(self, name: str, source: str, **data) -> None:
        self.emit_event(name, source, _jsonable(data))


def run_trace(trace: Dict[str, Any], world: World, executor: Any, *,
              emit_event: Callable[[str, str, Dict[str, Any]], None], log: Callable[[str], None],
              context_factory: Callable[[], Any]) -> bool:
    """Replay the trace through the executor; the self-report (bool)."""
    why = executor_eligible(trace)
    if why:
        raise ValueError("this trace can't run on Mei's real executor: " + "; ".join(why))
    runner = BusRunner(trace, world, ExecutorAdapter(executor, world), emit_event, log, context_factory)
    return runner.finish(runner.run())


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--trace", required=True)
    parser.add_argument("--world", required=True)
    parser.add_argument("--events-out", required=True)
    parser.add_argument("--self-report-out", required=True)
    parser.add_argument("--config", default=None)
    parser.add_argument("--kuzu-dir", default=None)
    parser.add_argument("--tool-record", default=None)
    parser.add_argument("--confirm-policy", default=None)
    parser.add_argument("--confirm-record", default=None)
    parser.add_argument("--command", default=None)
    return parser.parse_args(argv)


def run(args) -> int:
    lock = threading.Lock()

    def record(event_type: str, **payload) -> None:
        line = {"type": event_type, "t": time.time(), **payload}
        with lock, open(args.events_out, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(line, default=str) + "\n")

    def write_self_report(data: dict) -> None:
        with open(args.self_report_out, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, default=str)

    started = time.time()
    try:
        trace = json.loads(Path(args.trace).read_text(encoding="utf-8"))
        world = World.load(args.world)
        command = args.command or fill(trace.get("command") or "", trace_values(world))
        trace["command"] = command
        why = executor_eligible(trace)
        if why:
            raise ValueError("this trace can't run on Mei's real executor: " + "; ".join(why))
    except Exception:
        record("runner_started", command=args.command or "", memory="fresh")
        write_self_report({"self_report": "failure", "returned": None, "error": "bad trace or world"})
        record("runner_crashed", error=traceback.format_exc())
        traceback.print_exc()
        return 1
    record("runner_started", command=command, memory="fresh")
    try:
        from Mei.core.config import init_config
        from Mei.core.events import EventType, emit, get_event_bus
        from harness.mei_runner import env_seen, use_memory

        config = init_config(args.config) if args.config else init_config()
        if args.kuzu_dir:
            use_memory(config, "fresh", args.kuzu_dir)
        get_event_bus().subscribe_all(
            lambda e: record("mei_event", event=e.type.name, source=e.source, data=e.data))

        from Mei.action.context import ExecutionContext
        from Mei.action.executor import get_executor
        from Mei.security.permission import set_confirmer
        from harness.runner_hooks import install_runner_hooks

        executor = get_executor()
        policy = confirm_policy_for(trace, args.confirm_policy, world)
        record_path = args.confirm_record or os.path.join(os.path.dirname(os.path.abspath(args.events_out)),
                                                          "confirmations.jsonl")
        hooks = install_runner_hooks(executor, tool_record=args.tool_record, confirm_policy=policy,
                                     confirm_record=record_path if policy is not None else None,
                                     set_confirmer=set_confirmer)
        record("harness_hooks", installed=sorted(hooks))
        record("harness_env", **env_seen())
        record("bootstrap_done", seconds=round(time.time() - started, 2))

        def emit_event(name: str, source: str, data: Dict[str, Any]) -> None:
            emit(EventType[name], source=source, **data)

        command_started = time.time()
        ok = run_trace(trace, world, executor, emit_event=emit_event, log=lambda line: print(line, flush=True),
                       context_factory=ExecutionContext.empty)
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
    # Hard exit, as mei_runner: Mei's handlers can leave non-daemon threads behind.
    os._exit(code)


if __name__ == "__main__":
    main()
