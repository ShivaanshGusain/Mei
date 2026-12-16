"""1a.2 review fixes: what happens downstream of the menu when the shell is off.

- A 'system' step that carries a shell command fails before the planner is
  asked. Its menu has no shell tool, and an unrelated tool that ran (e.g.
  change_directory for 'run npm install in X') would pass, because verify_step
  has no check for 'system' steps. The no_tool retry text does push the model
  that way: in the recorded per_tool harness runs, 4 of the 6 steps whose first
  answer was no_tool ran an unrelated tool on the retry and passed ('Navigate
  to User Desktop' -> create_file_or_folder).
- The training exporter skips goals that use a switched-off tool, which is
  missing from the rebuilt menu (like the retired create tool, 1a.8).

Runs on any OS: microplanner.py is loaded from its file with stand-in modules
(as in tests/test_create_split.py); the planner loop, evaluator and
tool_policy are the real code.
"""
import importlib.util
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from Mei.core.config import ActionResult
from Mei.core.task import IntentSequence, IntentStep
from Mei.security.tool_policy import shell_enabled

REPO = Path(__file__).resolve().parent.parent


def _pkg(name):
    m = types.ModuleType(name)
    m.__path__ = []
    return m


def _mod(name, **attrs):
    m = types.ModuleType(name)
    m.__dict__.update(attrs)
    return m


def _load(monkeypatch, name, relpath, stubs):
    for key, value in stubs.items():
        monkeypatch.setitem(sys.modules, key, value)
    spec = importlib.util.spec_from_file_location(name, REPO / relpath)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, mod)
    spec.loader.exec_module(mod)
    return mod


class Ctx:
    """Stand-in for ExecutionContext (the real one imports win32)."""
    def __init__(self):
        self.vars = {}
        self.current_window = None

    def get_variable(self, key, default=None):
        return self.vars.get(key, default)

    def set_variable(self, key, value):
        self.vars[key] = value

    def elapsed_time_ms(self):
        return 0.0


class FakeLLM:
    last_tool_call_mode = "per_tool"
    last_tool_call_error = None

    def __init__(self, calls):
        self.calls = list(calls)
        self.asked = 0

    def chat_tool_call(self, **kw):
        self.asked += 1
        return self.calls.pop(0)


class FakeExecutor:
    """Every tool 'succeeds', as change_directory on an existing folder would."""
    def __init__(self):
        self.ran = []

    def get_tool(self, name):
        return SimpleNamespace(schema={})

    def execute_single_action(self, action, params, context=None):
        self.ran.append((action, dict(params)))
        return ActionResult(success=True, data={}, method_used="fake")


MENU_OFF = ["get_cwd", "change_directory", "list_files", "open_folder", "scroll"]
MENU_ON = ["run_shell_command", "start_background_process", "get_cwd", "change_directory", "scroll"]


@pytest.fixture
def microplanner(monkeypatch):
    evaluator = _load(monkeypatch, "Mei.cognition.planning.evaluator", "Mei/cognition/planning/evaluator.py", {
        "Mei.cognition.planning": _pkg("Mei.cognition.planning"),
        "Mei.action": _pkg("Mei.action"),
        "Mei.action.context": _mod("Mei.action.context", ExecutionContext=object),
    })
    menu = lambda step, ctx: ("PROMPT", MENU_ON if shell_enabled() else MENU_OFF)
    mod = _load(monkeypatch, "Mei.cognition.planning.microplanner", "Mei/cognition/planning/microplanner.py", {
        "Mei.cognition.planning.evaluator": evaluator,
        "Mei.cognition.llm.engine": _mod("Mei.cognition.llm.engine", get_llm_engine=lambda role: None),
        "Mei.cognition.planning.prompt_builder": _mod("Mei.cognition.planning.prompt_builder",
                                                      build_step_prompt=menu),
        "Mei.action.executor": _mod("Mei.action.executor", get_executor=lambda: None),
        "Mei.core.state": _mod("Mei.core.state", get_state_machine=lambda: SimpleNamespace(set_state=lambda s: True),
                               AgentState=SimpleNamespace(EXECUTING="EXECUTING", IDLE="IDLE", ERROR="ERROR")),
        "Mei.cognition.observation": _mod("Mei.cognition.observation", get_observation_builder=lambda: 1 / 0),
        "Mei.memory.graph": _pkg("Mei.memory.graph"),
    })
    mod.events = []
    monkeypatch.setattr(mod, "emit", lambda event, **data: mod.events.append((event.name, data)))
    return mod


def _run(mod, step, calls):
    planner = mod.MicroPlanner()
    planner._llm, planner._executor = FakeLLM(calls), FakeExecutor()
    planner._commit_to_graph = lambda *a: mod.events.append(("COMMITTED", {}))
    ok = planner.execute_sequence(IntentSequence(raw_command="run npm install in C:/proj", steps=[step]), Ctx())
    return ok, planner


def npm_step(**kw):
    fields = dict(step_id=1, description="Run npm install in the project folder",
                  expected_output="Dependencies are installed", domain="system",
                  parameters={"command": "npm install", "cwd": "C:/proj"})
    fields.update(kw)
    return IntentStep(**fields)


CD = {"action": "change_directory", "parameters": {"path": "C:/proj"}}
NO_TOOL = {"action": "no_tool", "parameters": {"reason": "no shell tool"}}


def test_shell_step_fails_before_the_planner_when_off(microplanner, monkeypatch):
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)
    # The review's scenario: abstain, then the retry pushes an unrelated tool.
    ok, planner = _run(microplanner, npm_step(), [NO_TOOL, CD, CD])
    assert ok is False
    assert planner._llm.asked == 0 and planner._executor.ran == [], "nothing is asked or run"
    names = [n for n, _ in microplanner.events]
    assert "COMMITTED" not in names and "PLAN_FAILED" in names
    (failed,) = [d for n, d in microplanner.events if n == "PLAN_STEP_FAILED"]
    assert "npm install" in failed["error"] and "run_shell_command" in failed["error"]
    assert "MEI_ENABLE_SHELL=1" in failed["error"]


def test_stored_shell_step_replayed_by_memory_fails_too(microplanner, monkeypatch):
    # Tier 2 / heal build steps from stored actions: description, domain and the
    # stored parameters (pipeline._actions_to_intent_steps).
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)
    step = IntentStep(step_id=1, description="Run git status", expected_output="", domain="system",
                      target=None, parameters={"command": "git status"})
    ok, planner = _run(microplanner, step, [CD, CD, CD])
    assert ok is False and planner._llm.asked == 0 and planner._executor.ran == []


def test_shell_step_is_planned_as_before_when_on(microplanner, monkeypatch):
    monkeypatch.setenv("MEI_ENABLE_SHELL", "1")
    call = {"action": "run_shell_command", "parameters": {"command": "npm install"}}
    ok, planner = _run(microplanner, npm_step(), [call])
    assert ok is True and planner._llm.asked == 1
    assert planner._executor.ran == [("run_shell_command", {"command": "npm install"})]


def test_system_steps_without_a_command_are_planned_as_before(microplanner, monkeypatch):
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)
    # A fast path ('scroll down' has domain 'system') and a system-info step.
    scroll = IntentStep(step_id=1, description="scroll None", expected_output="", domain="system",
                        parameters={"direction": "down"})
    ok, planner = _run(microplanner, scroll, [{"action": "scroll", "parameters": {"direction": "down"}}])
    assert ok is True and planner._executor.ran == [("scroll", {"direction": "down"})]
    cwd = npm_step(description="Show the current folder", parameters={})
    ok, planner = _run(microplanner, cwd, [{"action": "get_cwd", "parameters": {}}])
    assert ok is True and planner._executor.ran == [("get_cwd", {})]


def test_a_command_outside_the_system_domain_is_planned_as_before(microplanner, monkeypatch):
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)
    # e.g. typing a command into a terminal window is an input step, not a shell call.
    step = npm_step(description="Type npm install", domain="input", parameters={"command": "npm install"})
    ok, planner = _run(microplanner, step, [{"action": "scroll", "parameters": {}}])
    assert ok is True and planner._llm.asked == 1


# ── exporter ──────────────────────────────────────────────────────────────────

def _export(monkeypatch, tmp_path):
    def row(aid, tool, params, desc, i, domain="system"):
        return {"action_id": aid, "tool_name": tool, "parameters_json": json.dumps(params),
                "step_description": desc, "step_domain": domain, "step_expected_output": "",
                "obs_success": True, "step_index": i,
                "result_data_json": json.dumps({"_evidence": {"level": "verified"}})}  # passes the 1a.6c gate
    chains = {
        "g_shell": [row("a1", "run_shell_command", {"command": "git status"}, "Run git status", 0),
                    row("a2", "list_files", {"path": "C:/x"}, "List the folder x", 1, "file")],
        "g_plain": [row("b1", "get_cwd", {}, "Show the current folder", 0),
                    row("b2", "list_files", {"path": "C:/y"}, "List the folder y", 1, "file")],
    }

    class Conn:
        def execute(self, query, params=None):
            if params is None:
                return [{"goal_id": g, "raw_command": f"command {g}"} for g in chains]
            return chains[params["gid"]]

    monkeypatch.setitem(sys.modules, "Mei.memory.graph", _pkg("Mei.memory.graph"))
    monkeypatch.setitem(sys.modules, "Mei.memory.graph.connection",
                        _mod("Mei.memory.graph.connection", get_kuzu_connection=lambda: Conn()))
    from Mei.tools import export_training_data as exporter
    monkeypatch.setattr(exporter, "_build_prompt_from_stored", lambda **kw: ("PROMPT", []))
    out = tmp_path / "dataset.jsonl"
    exporter.export_dataset(min_steps=2, output_path=str(out))
    return [json.loads(line)["metadata"] for line in out.read_text(encoding="utf-8").splitlines()]


def test_exporter_skips_goals_with_a_switched_off_tool(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)
    meta = _export(monkeypatch, tmp_path)
    assert [m["goal_id"] for m in meta] == ["g_plain", "g_plain"]
    assert "run_shell_command" not in [m["tool_name"] for m in meta]
    assert "Goals skipped (tool switched off, MEI_ENABLE_SHELL): 1" in capsys.readouterr().out


def test_exporter_keeps_shell_goals_when_on(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("MEI_ENABLE_SHELL", "1")
    meta = _export(monkeypatch, tmp_path)
    assert [m["goal_id"] for m in meta] == ["g_shell", "g_shell", "g_plain", "g_plain"]
    assert "Goals skipped (tool switched off, MEI_ENABLE_SHELL): 0" in capsys.readouterr().out
