"""Which registered tools Mei may offer the planner and run (Phase 1a.2).

The shell and background-process tools run arbitrary code. They are off
unless MEI_ENABLE_SHELL=1 is set (exact value; read on every call, like
MEI_TOOL_GRAMMAR and MEI_TOOL_VERIFY); when on, the 1a.5 permission gate
(permission.py) still asks the user before each command runs, and refuses
it when nobody can be asked. Off means: never on the planner's menu
(prompt_builder._retrieve_tools) and refused by
PlanExecutor.execute_single_action, which Tier-1 memory replays call with
stored tool names. A 'system' step that carries a shell command fails
before the planner is asked (shell_step_refusal, used by the microplanner).
The tools stay registered.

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


def shell_step_refusal(domain: str, parameters) -> Optional[str]:
    """None, or why a step can't run at all while the shell is off.

    A 'system' step that carries a shell command (parameters["command"], from
    the task breakdown or from a stored shell step that memory replays) needs
    run_shell_command. Its menu has no shell tool, and an unrelated tool that
    ran would still pass: check_step has no pass/fail check for 'system'
    steps. (It would not be confirmed: since 1a-f4 a path a tool reported
    confirms a step only if the tool also reports back everything else the
    step asked for, and no path tool reports a command.) The microplanner
    fails such a step before it asks the planner.
    """
    if shell_enabled() or domain != "system" or not isinstance(parameters, dict):
        return None
    command = parameters.get("command")
    if isinstance(command, (list, tuple)):
        command = " ".join(str(part) for part in command)
    if not isinstance(command, str) or not command.strip():
        return None
    return (f"This step needs the shell command '{command.strip()}', but run_shell_command is "
            f"turned off because it can run arbitrary code. The user can enable it by "
            f"starting Mei with {SHELL_ENV}=1.")
