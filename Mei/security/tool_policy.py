"""Which registered tools Mei may offer the planner and run (Phase 1a.2).

The shell and background-process tools run arbitrary code, and nothing asks
the user first. Until the 1a.5 permission gate covers them, they are off
unless MEI_ENABLE_SHELL=1 is set (exact value; read on every call, like
MEI_TOOL_GRAMMAR and MEI_TOOL_VERIFY). Off means: never on the planner's menu
(prompt_builder._retrieve_tools) and refused by
PlanExecutor.execute_single_action, which Tier-1 memory replays call with
stored tool names. The tools stay registered.

Pure (no Windows imports), so it can be unit-tested anywhere.
"""
import os
from typing import FrozenSet, Optional

SHELL_ENV = "MEI_ENABLE_SHELL"

SHELL_TOOLS: FrozenSet[str] = frozenset({
    "run_shell_command",
    "start_background_process",
    # These two only see processes started by start_background_process, so
    # they can do nothing while it is off, and on a menu they distract.
    "get_process_logs",
    "kill_process",
})


def shell_enabled() -> bool:
    return os.environ.get(SHELL_ENV, "").strip() == "1"


def disabled_tools() -> FrozenSet[str]:
    return frozenset() if shell_enabled() else SHELL_TOOLS


def is_tool_enabled(name: str) -> bool:
    return name not in disabled_tools()


def tool_disabled_message(name: str) -> Optional[str]:
    """None if the tool may run, else the error to return instead of running it."""
    if is_tool_enabled(name):
        return None
    return (f"'{name}' is turned off: shell and background-process tools are disabled by "
            f"default because they can run arbitrary code. The user can enable them by "
            f"starting Mei with {SHELL_ENV}=1. Use another tool, or report that this step "
            f"can't be done.")
