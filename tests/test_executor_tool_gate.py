"""1a.2: PlanExecutor refuses tools switched off by policy (the shell tools
unless MEI_ENABLE_SHELL=1) before any path rewriting or validation. This is
the choke point for both the planner and Tier-1 memory replays.

Runs on any OS: Mei/action/executor.py is loaded from its file with stand-in
modules for the Windows-only imports (context, handlers, logger, observation);
the executor, toolspec, verification and tool_policy code is the real code.
"""
import importlib.util
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SHELL = ("run_shell_command", "start_background_process", "get_process_logs", "kill_process")


def _pkg(name, path=None):
    m = types.ModuleType(name)
    m.__path__ = [str(path)] if path else []
    return m


@pytest.fixture
def executor_mod(monkeypatch):
    # Mei.action's real __init__ imports the executor and Windows modules;
    # a stand-in package whose __path__ is the real folder still loads
    # .toolspec and .verification from their files.
    monkeypatch.setitem(sys.modules, "Mei.action", _pkg("Mei.action", REPO / "Mei" / "action"))
    ctx = types.ModuleType("Mei.action.context")

    class EC:
        @classmethod
        def empty(cls):
            return cls()

        def get_variable(self, key, default=None):
            return default

    ctx.ExecutionContext = EC
    monkeypatch.setitem(sys.modules, "Mei.action.context", ctx)
    handlers = types.ModuleType("Mei.action.handlers")
    handlers.register_all_tools = lambda ex: None
    monkeypatch.setitem(sys.modules, "Mei.action.handlers", handlers)
    monkeypatch.setitem(sys.modules, "Mei.action.debug", _pkg("Mei.action.debug"))
    logger = types.ModuleType("Mei.action.debug.logger")
    logger.get_execution_logger = lambda: None
    monkeypatch.setitem(sys.modules, "Mei.action.debug.logger", logger)
    obs = types.ModuleType("Mei.cognition.observation")
    obs.get_observation_builder = lambda: None
    monkeypatch.setitem(sys.modules, "Mei.cognition.observation", obs)
    for name in ("Mei.action.toolspec", "Mei.action.verification"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    spec = importlib.util.spec_from_file_location("Mei.action.executor", REPO / "Mei" / "action" / "executor.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    return mod


def _executor(mod, name, calls):
    ex = mod.PlanExecutor.__new__(mod.PlanExecutor)
    ex._tools = {}

    def impl(params, context):
        calls.append(("impl", dict(params)))
        return mod.ActionResult(success=True, data={"ran": name}, method_used="test")

    def validate(params):
        calls.append(("validate", dict(params)))
        return True, None

    ex.register(name, impl, "system", schema={}, validate_fn=validate)
    return ex


@pytest.mark.parametrize("name", SHELL)
def test_disabled_tool_refused_before_validation(executor_mod, monkeypatch, name):
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)
    calls = []
    ex = _executor(executor_mod, name, calls)
    # 'directory' is a path key: had the gate come after the path rewriting,
    # it would have been made absolute in place.
    params = {"command": "echo hi", "directory": "rel_dir"}
    r = ex.execute_single_action(name, params)
    assert r.success is False and r.error_code == "tool_disabled" and r.method_used == "policy"
    assert name in r.error and "MEI_ENABLE_SHELL=1" in r.error
    assert calls == [], "neither validate nor impl may run"
    assert params == {"command": "echo hi", "directory": "rel_dir"}


@pytest.mark.parametrize("value", ["true", "0", ""])
def test_only_exact_one_enables(executor_mod, monkeypatch, value):
    monkeypatch.setenv("MEI_ENABLE_SHELL", value)
    calls = []
    r = _executor(executor_mod, "run_shell_command", calls).execute_single_action(
        "run_shell_command", {"command": "echo hi"})
    assert r.error_code == "tool_disabled" and calls == []


def test_enabled_tool_runs(executor_mod, monkeypatch):
    monkeypatch.setenv("MEI_ENABLE_SHELL", "1")
    from Mei.security import permission
    calls = []
    ex = _executor(executor_mod, "run_shell_command", calls)
    # 1a.5: switched on is not enough; each command also needs the user's
    # approval, and with nobody to ask (no confirmer) it is refused.
    r = ex.execute_single_action("run_shell_command", {"command": "echo hi"})
    assert r.success is False and r.error_code == "needs_confirmation"
    assert [c[0] for c in calls] == ["validate"]
    calls.clear()
    monkeypatch.setattr(permission, "_confirmer", lambda request: permission.APPROVED)
    r = ex.execute_single_action("run_shell_command", {"command": "echo hi"})
    assert r.success is True and r.data["ran"] == "run_shell_command"
    assert [c[0] for c in calls] == ["validate", "impl"]


def test_other_tools_unaffected(executor_mod, monkeypatch):
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)
    calls = []
    r = _executor(executor_mod, "get_cwd", calls).execute_single_action("get_cwd", {})
    assert r.success is True and [c[0] for c in calls] == ["validate", "impl"]


def test_unregistered_tool_still_reports_no_handler(executor_mod, monkeypatch):
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)
    ex = executor_mod.PlanExecutor.__new__(executor_mod.PlanExecutor)
    ex._tools = {}
    r = ex.execute_single_action("run_shell_command", {"command": "x"})
    assert r.success is False and r.error.startswith("No handler") and r.error_code is None


def _init_executor(mod, monkeypatch, registered):
    planning = _pkg("Mei.cognition.planning")
    pb = types.ModuleType("Mei.cognition.planning.prompt_builder")
    pb.TOOL_REGISTRY = {}
    monkeypatch.setitem(sys.modules, "Mei.cognition.planning", planning)
    monkeypatch.setitem(sys.modules, "Mei.cognition.planning.prompt_builder", pb)
    sys.modules["Mei.action.handlers"].register_all_tools = lambda ex: [
        ex.register(n, lambda p, c: None, "system") for n in registered]
    monkeypatch.setattr(mod, "get_state_machine", lambda: None)
    monkeypatch.setattr(mod, "get_config", lambda: None)
    return mod.PlanExecutor(auto_subscribe=False)


def test_startup_names_the_switched_off_tools(executor_mod, monkeypatch, capsys):
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)
    ex = _init_executor(executor_mod, monkeypatch, list(SHELL) + ["get_cwd"])
    out = capsys.readouterr().out
    line = [l for l in out.splitlines() if l.startswith("[Executor] Off unless MEI_ENABLE_SHELL=1")]
    assert line == ["[Executor] Off unless MEI_ENABLE_SHELL=1: " + ", ".join(sorted(SHELL))]
    assert set(ex.list_actions()) >= set(SHELL), "the tools stay registered"


def test_startup_is_quiet_when_enabled(executor_mod, monkeypatch, capsys):
    monkeypatch.setenv("MEI_ENABLE_SHELL", "1")
    _init_executor(executor_mod, monkeypatch, list(SHELL))
    assert "Off unless" not in capsys.readouterr().out
