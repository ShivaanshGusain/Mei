"""Real Mei-runner subprocess: boots Mei like the TUI does, runs ONE command
through core.pipeline.process_user_command, and writes a self-report.

Invoked as: python -m harness.mei_runner --command <text> --events-out <path>
            --self-report-out <path> [--memory fresh|real] [--kuzu-dir <path>]
            [--dump-stacks-after <seconds>] [--config <path>] [--tool-record <path>]
            [--schema-dump <path>] [--confirm-policy <path> [--confirm-record <path>]]

The self-report is only Mei's own claim (process_user_command's return
value). The supervisor never trusts it on its own -- the task's verifier
decides the verdict.

--memory fresh (default) points Kùzu at an empty per-run database, so every
run takes the full Tier-3 path and runs are comparable; it also keeps test
goals out of data/kuzu_memory and avoids the file lock if the TUI is open.

--dump-stacks-after arms faulthandler to dump every thread's stack to the
runner log shortly before the supervisor's hard kill, so a timeout records
where Mei was stuck instead of just that it was.

Harness-only flags (Phase 1b; harness/runner_hooks.py). Without them the
runner does exactly what it did before:
  --config PATH          init_config(PATH) instead of init_config() (config.yaml
                         in the working folder);
  --tool-record PATH     tool_calls.jsonl: every executor call (refusals too) and
                         every tool that ran, with each path's state before and after;
  --schema-dump PATH     tool_schemas.json: every registered tool's schema, the
                         offered, hidden and disabled sets;
  --confirm-policy PATH  a scripted confirmer answers the permission gate from the
                         policy (exact tool and path, each approval used once);
                         every request goes to --confirm-record (default:
                         confirmations.jsonl next to --events-out). Without it no
                         confirmer is registered and gated calls are refused
                         (needs_confirmation), as before.
With any of them the runner also records harness_env: what Mei sees of the
machine (Path.home(), the three paths Phi's decompose prompt is given, the
working folder), so a batch shows whether its runs saw the same home
(Phase 1b-07, the sandbox profile moves it).
"""
from __future__ import annotations

import argparse
import faulthandler
import json
import os
import sys
import threading
import time
import traceback


def use_memory(config, memory: str, kuzu_dir) -> None:
    """--memory fresh: the run's own database at --kuzu-dir (required).
    MEI_KUZU_DIR outranks the config wherever the database is opened
    (Mei/core/config.py, kuzu_database_path), so it is set too: this explicit
    choice wins over a MEI_KUZU_DIR inherited from the caller."""
    if memory != "fresh":
        return
    if not kuzu_dir:
        raise SystemExit("--memory fresh requires --kuzu-dir")
    from Mei.core.config import KUZU_DIR_ENV
    config.kuzu.database_path = kuzu_dir
    os.environ[KUZU_DIR_ENV] = kuzu_dir


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--command", required=True)
    parser.add_argument("--events-out", required=True)
    parser.add_argument("--self-report-out", required=True)
    parser.add_argument("--memory", choices=["fresh", "real"], default="fresh")
    parser.add_argument("--kuzu-dir", default=None)
    parser.add_argument("--dump-stacks-after", type=float, default=None)
    # Phase 1b harness-only flags (module docstring); off by default.
    parser.add_argument("--config", default=None)
    parser.add_argument("--tool-record", default=None)
    parser.add_argument("--schema-dump", default=None)
    parser.add_argument("--confirm-policy", default=None)
    parser.add_argument("--confirm-record", default=None)
    return parser.parse_args(argv)


HARNESS_FLAGS = ("config", "tool_record", "schema_dump", "confirm_policy", "confirm_record")


def harness_hooks(args, executor) -> dict:
    """Install what the harness flags ask for on the (singleton) executor;
    nothing at all without them. Mei is imported only when a flag needs it."""
    if not (args.tool_record or args.schema_dump or args.confirm_policy):
        return {}
    from harness.runner_hooks import install_runner_hooks
    offered, disabled, set_confirmer = (), (), None
    if args.schema_dump:
        from Mei.cognition.planning.prompt_builder import TOOL_REGISTRY
        from Mei.security.tool_policy import disabled_tools
        offered, disabled = list(TOOL_REGISTRY), disabled_tools()
    if args.confirm_policy:
        from Mei.security.permission import set_confirmer
    record = args.confirm_record or os.path.join(os.path.dirname(os.path.abspath(args.events_out)),
                                                 "confirmations.jsonl")
    return install_runner_hooks(executor, tool_record=args.tool_record, schema_dump_path=args.schema_dump,
                                confirm_policy=args.confirm_policy, confirm_record=record,
                                set_confirmer=set_confirmer, offered=offered, disabled=disabled)


def env_seen() -> dict:
    """What Mei's prompts show of this machine: Path.home() (the planner's USER
    HOME/DESKTOP/DOWNLOADS lines and the executor's home-folder rewrite read it)
    and the USER_HOME, USER_DESKTOP and USER_DOWNLOADS that Phi's decompose prompt
    is given, computed as Mei/cognition/intent/prompts.py get_decompose_prompt
    does (the Desktop, else OneDrive\\Desktop; forward slashes). A test checks
    the copy against Mei's function."""
    from pathlib import Path
    home = Path.home()
    desktop = home / "Desktop"
    if not desktop.exists():
        desktop = home / "OneDrive" / "Desktop"
    slash = (lambda p: str(p).replace("\\", "/"))
    return {"path_home": str(home), "cwd": os.getcwd(),
            "phi": {"USER_HOME": slash(home), "USER_DESKTOP": slash(desktop), "USER_DOWNLOADS": slash(home / "Downloads")}}


def main() -> None:
    os._exit(run(parse_args()))


def run(args) -> int:
    """Run one command; returns the exit code (main hard-exits with it)."""
    if args.dump_stacks_after:
        faulthandler.dump_traceback_later(args.dump_stacks_after, exit=False)

    events_lock = threading.Lock()

    def record(event_type: str, **payload) -> None:
        line = {"type": event_type, "t": time.time(), **payload}
        with events_lock, open(args.events_out, "a", encoding="utf-8") as f:
            f.write(json.dumps(line, default=str) + "\n")

    def write_self_report(data: dict) -> None:
        with open(args.self_report_out, "w", encoding="utf-8") as f:
            json.dump(data, f, default=str)

    record("runner_started", command=args.command, memory=args.memory)
    started = time.time()

    try:
        # Same bootstrap order as MeiTUI._bootstrap_agent.
        from Mei.core.config import init_config
        from Mei.core.events import EventType, emit, get_event_bus

        config = init_config(args.config) if args.config else init_config()
        use_memory(config, args.memory, args.kuzu_dir)

        get_event_bus().subscribe_all(
            lambda e: record("mei_event", event=e.type.name, source=e.source, data=e.data))

        from Mei.action.executor import get_executor
        from Mei.core.pipeline import process_user_command, start_pipeline
        from Mei.memory.graph import init_graph
        from Mei.memory.working import get_working_memory

        init_graph()
        working_memory = get_working_memory()
        executor = get_executor()
        hooks = harness_hooks(args, executor)
        if hooks:
            record("harness_hooks", installed=sorted(hooks))
            record("harness_env", **env_seen())
        emit(EventType.AGENT_STARTED, source="harness")
        start_pipeline()
        record("bootstrap_done", seconds=round(time.time() - started, 2))

        from Mei.action.context import ExecutionContext
        ctx = ExecutionContext.empty()
        sid = getattr(working_memory, "_session_id", None)
        if sid:
            ctx.set_variable("session_id", sid)

        command_started = time.time()
        ok = process_user_command(args.command, ctx)
        write_self_report({
            "self_report": "success" if ok else "failure",
            "returned": ok,
            "command_seconds": round(time.time() - command_started, 2),
            "total_seconds": round(time.time() - started, 2),
        })
        record("runner_finished", returned=ok)
        exit_code = 0
    except BaseException as exc:
        write_self_report({"self_report": "failure", "returned": None,
                           "error": f"{type(exc).__name__}: {exc}"})
        record("runner_crashed", error=traceback.format_exc())
        traceback.print_exc()
        exit_code = 1

    faulthandler.cancel_dump_traceback_later()
    sys.stdout.flush()
    sys.stderr.flush()
    # Hard exit (main): Mei leaves non-daemon threads behind (browser session,
    # model loaders) that would otherwise keep a finished run alive until timeout.
    return exit_code


if __name__ == "__main__":
    main()
