"""1a.7: the planner's next prompt shows the real verdict on the last step.

- "Verified: yes" / "Verified: unverified (leaned no|yes, <confidence>; <reason>)";
  no line when nothing was checked. It used to be "Verified: True(confidence:
  1.0,...)" for every app/window/web/file step, whatever the tool's verifier said.
- A long reason loses the middle of its quoted parts, never its verdict words.
- The tool verifier's dict (result.data["verification"]) reaches that line and
  no longer appears, cut off or contradicting it, under "Result data".

Runs on any OS: config.Observation, evaluator.py, observation.py,
prompt_builder.py and microplanner.py are the real code, loaded from their
files with stand-ins for the Windows-only modules.
"""
import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from Mei.core.config import ActionResult, Observation, VerifyResult
from Mei.core.task import IntentSequence, IntentStep

REPO = Path(__file__).resolve().parent.parent


def _pkg(name):
    m = types.ModuleType(name); m.__path__ = []
    return m


def _mod(name, **attrs):
    m = types.ModuleType(name)
    m.__dict__.update(attrs)
    return m


def _load(monkeypatch, name, relpath, stubs=None):
    for key, value in (stubs or {}).items():
        monkeypatch.setitem(sys.modules, key, value)
    spec = importlib.util.spec_from_file_location(name, REPO / relpath)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, mod)
    spec.loader.exec_module(mod)
    return mod


def verdict_lines(obs):
    return [l for l in obs.to_prompt_str().splitlines() if l.startswith("Verified")]


# ── Observation.to_prompt_str ────────────────────────────────────────────────

def test_weak_negative_reads_unverified():
    obs = Observation(success=True, verified=False, verify_confidence=0.6, verify_leaned=False,
                      verify_reason="process running, no window")
    assert verdict_lines(obs) == ["Verified: unverified (leaned no, confidence 0.60; process running, no window)"]
    assert "Verified: True" not in obs.to_prompt_str() and "confidence: 1.0" not in obs.to_prompt_str()


def test_unverified_says_which_way_it_leaned():
    weak_yes = Observation(success=True, verified=False, verify_confidence=0.7, verify_leaned=True,
                           verify_reason="Element found")
    assert verdict_lines(weak_yes) == ["Verified: unverified (leaned yes, confidence 0.70; Element found)"]
    raised = Observation(success=True, verified=False, verify_confidence=0.0, verify_reason="verifier raised")
    assert verdict_lines(raised) == ["Verified: unverified (confidence 0.00; verifier raised)"], "no direction known"
    assert verdict_lines(Observation(success=True, verified=False, verify_leaned=False)) == [
        "Verified: unverified (leaned no)"]
    strong = Observation(success=True, verified=True, verify_confidence=0.95, verify_leaned=True, verify_reason="ok")
    assert verdict_lines(strong) == ["Verified: yes (confidence 0.95; ok)"]


def test_positive_shows_the_real_confidence():
    obs = Observation(success=True, verified=True, verify_confidence=0.85, verify_reason="Window exists")
    assert verdict_lines(obs) == ["Verified: yes (confidence 0.85; Window exists)"]


def test_step_check_has_no_score():
    obs = Observation(success=True, verified=True, verify_confidence=None, verify_reason=r"'C:\Users\x' exists")
    assert verdict_lines(obs) == [r"Verified: yes ('C:\Users\x' exists)"]
    assert verdict_lines(Observation(success=True, verified=True)) == ["Verified: yes"]


def test_nothing_checked_no_line():
    assert verdict_lines(Observation(success=True, result_data={"x": 1})) == []


def test_reason_is_capped():
    obs = Observation(success=True, verified=False, verify_confidence=0.6, verify_reason="r" * 500)
    (line,) = verdict_lines(obs)
    assert line == "Verified: unverified (confidence 0.60; " + "r" * 59 + "\u2026" + "r" * 60 + ")"


def _reason(line):
    return line[line.index("(") + 1:-1]


def test_a_long_reason_never_loses_its_verdict():
    long_path = "C:\\Users\\Asus\\" + "deep\\" * 40 + "mei_x"
    (line,) = verdict_lines(Observation(success=True, verified=True, verify_reason=f"'{long_path}' is a folder"))
    assert line.startswith("Verified: yes ('C:\\Users\\Asus\\") and line.endswith("\\mei_x' is a folder)")
    assert len(_reason(line)) == 120 and "\u2026" in line and line.count("'") == 2
    title, target = "A very long browser tab title " * 8, "an equally long target name " * 3
    (line,) = verdict_lines(Observation(success=True, verified=True,
                                        verify_reason=f"Foreground window '{title}' matches '{target}'"))
    assert line.startswith("Verified: yes (Foreground window 'A very") and "' matches '" in line
    assert line.endswith("name ')") and len(_reason(line)) <= 120
    (line,) = verdict_lines(Observation(success=True, verified=True, verify_reason=f"'{long_path}' exists"))
    assert line.endswith("mei_x' exists)") and len(_reason(line)) == 120
    short = "Process 'notepad' is running but no window was found"
    assert verdict_lines(Observation(success=True, verified=False, verify_reason=short)) == [
        f"Verified: unverified ({short})"]


def test_result_data_drops_the_verification_dict():
    v = {"verified": False, "confidence": 0.6, "reason": "process running, no window"}
    obs = Observation(success=True, result_data={"verification": v, "a": 1, "b": 2, "c": 3, "d": 4})
    data_line = [l for l in obs.to_prompt_str().splitlines() if l.startswith("Result data")]
    assert data_line == ["Result data: {'a': 1, 'b': 2, 'c': 3}"]
    only_v = Observation(success=True, result_data={"verification": v})
    assert not any(l.startswith("Result data") for l in only_v.to_prompt_str().splitlines())


# ── evaluator.observation_verdict ────────────────────────────────────────────

@pytest.fixture
def evaluator(monkeypatch):
    return _load(monkeypatch, "Mei.cognition.planning.evaluator", "Mei/cognition/planning/evaluator.py", {
        "Mei.cognition.planning": _pkg("Mei.cognition.planning"),
        "Mei.action": _pkg("Mei.action"),
        "Mei.action.context": _mod("Mei.action.context", ExecutionContext=object),
    })


def test_observation_verdict(evaluator):
    verdict = evaluator.observation_verdict
    assert verdict(None) is None and verdict({"level": "none"}) is None and verdict("verified") is None
    assert verdict({"level": "weak", "confidence": 0.6, "reason": "no window"}) == VerifyResult(
        verified=False, confidence=0.6, reason="no window")
    assert verdict({"level": "weak", "confidence": 0.6, "reason": "no window", "leaned": False}) == VerifyResult(
        verified=False, confidence=0.6, reason="no window", leaned=False)
    assert verdict({"level": "weak", "confidence": 0.7, "reason": "found", "leaned": True}).leaned is True
    assert verdict({"level": "weak", "confidence": 0.0, "reason": "raised", "leaned": None}).leaned is None
    assert verdict({"level": "verified", "confidence": 0.95, "reason": "ok", "leaned": True}).leaned is None
    assert verdict({"level": "verified", "confidence": None, "reason": "'C:/x' exists"}) == VerifyResult(
        verified=True, confidence=None, reason="'C:/x' exists")
    assert verdict({"level": "verified", "confidence": 0.95, "reason": ""}).reason is None


# ── end to end: verifier -> evidence -> observation -> prompt ────────────────

@pytest.fixture
def observation(monkeypatch):
    """The real ObservationBuilder, with the Windows managers stubbed."""
    fg = SimpleNamespace(title="Untitled - Notepad", process_name="notepad.exe")
    return _load(monkeypatch, "Mei.cognition.observation", "Mei/cognition/observation.py", {
        "Mei.perception": _pkg("Mei.perception"),
        "Mei.perception.System": _pkg("Mei.perception.System"),
        "Mei.perception.System.windows": _mod("Mei.perception.System.windows", get_window_manager=lambda: SimpleNamespace(
            get_foreground_window=lambda: fg, get_all_windows=lambda: [])),
        "Mei.perception.System.process": _mod("Mei.perception.System.process", get_process_manager=lambda: SimpleNamespace(
            is_running=lambda name: True)),
        "Mei.perception.System.accessibility": _mod("Mei.perception.System.accessibility",
                                                    get_accessibility_manager=lambda: SimpleNamespace(
                                                        get_focused_element=lambda: None)),
    })


@pytest.fixture
def pb(monkeypatch, tmp_path):
    guard = SimpleNamespace(rules=SimpleNamespace(allowed_write_roots=[tmp_path]))
    return _load(monkeypatch, "Mei.cognition.planning.prompt_builder", "Mei/cognition/planning/prompt_builder.py", {
        "Mei.cognition.planning": _pkg("Mei.cognition.planning"),
        "Mei.action": _pkg("Mei.action"),
        "Mei.action.context": _mod("Mei.action.context", ExecutionContext=object),
        "Mei.memory.graph.preference": _mod("Mei.memory.graph.preference", get_preferences_for_prompt=lambda: ""),
        "Mei.security.guardrails_manager": _mod("Mei.security.guardrails_manager", get_guardrails=lambda: guard),
    })


def test_weak_launch_reaches_the_next_prompt(evaluator, observation, pb):
    spec = importlib.util.spec_from_file_location("mei_verification_1a7", REPO / "Mei" / "action" / "verification.py")
    verification = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verification)
    weak = lambda params, context, result: VerifyResult(False, 0.6, "Process 'notepad' is running but no window was found")
    result = verification.apply_tool_verification(weak, {}, None, ActionResult(
        success=True, data={"app_name": "notepad", "pid": 1}, method_used="subprocess"))
    assert result.success is True, "a weak negative does not block (Phase 0 policy unchanged)"
    evidence = evaluator.step_evidence(result, False, "Success")
    obs = observation.ObservationBuilder().build(action="launch_app", parameters={"app_name": "notepad"},
                                                 result=result, verify_result=evaluator.observation_verdict(evidence),
                                                 target_app="notepad")
    block = pb._format_last_observation(obs)
    assert block.startswith("\nLAST OBSERVATION:")
    assert ("  Verified: unverified (leaned no, confidence 0.60; "
            "Process 'notepad' is running but no window was found)") in block
    assert "verification" not in block and "Result data: {'app_name': 'notepad', 'pid': 1}" in block


# ── the real microplanner builds the observation from the evidence ───────────

class ScriptedExecutor:
    def __init__(self, results):
        self.results = results

    def get_tool(self, name):
        return SimpleNamespace(schema={})

    def execute_single_action(self, action, params, context=None):
        if action == "create_folder":
            Path(params["path"]).mkdir()
            return ActionResult(success=True, data={"path": params["path"]}, method_used="filesystem")
        return self.results[action]()


class FakeLLM:
    last_tool_call_mode = "per_tool"
    last_tool_call_error = None

    def __init__(self, calls):
        self.calls = list(calls)

    def chat_tool_call(self, **kw):
        return self.calls.pop(0)


class Ctx:
    def __init__(self):
        self.vars = {}
        self.current_window = SimpleNamespace(title="Untitled - Notepad")

    def get_variable(self, key, default=None):
        return self.vars.get(key, default)

    def set_variable(self, key, value):
        self.vars[key] = value

    def elapsed_time_ms(self):
        return 0.0


@pytest.fixture
def mp(monkeypatch, evaluator, observation):
    mod = _load(monkeypatch, "Mei.cognition.planning.microplanner", "Mei/cognition/planning/microplanner.py", {
        "Mei.cognition.llm.engine": _mod("Mei.cognition.llm.engine", get_llm_engine=lambda role: None),
        "Mei.cognition.planning.prompt_builder": _mod("Mei.cognition.planning.prompt_builder", build_step_prompt=(
            lambda s, c: ("PROMPT", ["create_folder", "launch_app", "type_text"]))),
        "Mei.action.executor": _mod("Mei.action.executor", get_executor=lambda: None),
        "Mei.core.state": _mod("Mei.core.state", get_state_machine=lambda: SimpleNamespace(set_state=lambda s: True),
                               AgentState=SimpleNamespace(EXECUTING="EXECUTING", IDLE="IDLE", ERROR="ERROR")),
        "Mei.memory": _pkg("Mei.memory"),
        "Mei.memory.graph": _pkg("Mei.memory.graph"),
    })
    monkeypatch.setattr(mod, "emit", lambda event, **data: None)
    monkeypatch.setattr(mod.MicroPlanner, "_commit_to_graph", lambda self, *a: None)
    return mod


def _last_verdict(mp, step, call, result=None):
    planner = mp.MicroPlanner()
    planner._llm = FakeLLM([call])
    planner._executor = ScriptedExecutor({call["action"]: result})
    ctx = Ctx()
    assert planner.execute_sequence(IntentSequence(raw_command="x", steps=[step]), ctx) is True
    return verdict_lines(ctx.vars["last_observation"])


@pytest.mark.parametrize("verified, confidence, want", [
    (False, 0.6, "Verified: unverified (leaned no, confidence 0.60; process running, no window)"),
    (True, 0.7, "Verified: unverified (leaned yes, confidence 0.70; process running, no window)"),
])
def test_weak_tool_verdict_is_shown_as_unverified(mp, verified, confidence, want):
    weak = {"verification": {"verified": verified, "confidence": confidence, "reason": "process running, no window"}}
    step = IntentStep(step_id=1, description="Open Notepad", expected_output="", domain="app")
    lines = _last_verdict(mp, step, {"action": "launch_app", "parameters": {"app_name": "notepad"}},
                          lambda: ActionResult(success=True, data=dict(weak), method_used="subprocess"))
    assert lines == [want]


def test_step_check_is_shown_with_what_was_seen(mp, tmp_path):
    step = IntentStep(step_id=1, description="Create a new folder named mei_x", expected_output="", domain="file")
    lines = _last_verdict(mp, step, {"action": "create_folder", "parameters": {"path": str(tmp_path / "mei_x")}})
    # Whatever the temp path's length: a long one loses its middle, never the verdict.
    (line,) = lines
    assert line.startswith("Verified: yes ('") and line.endswith("mei_x' is a folder)"), line
    assert len(_reason(line)) <= 120
    if len(str(tmp_path / "mei_x")) <= 120 - len("'' is a folder"):
        assert line == f"Verified: yes ('{tmp_path / 'mei_x'}' is a folder)"


@pytest.mark.parametrize("domain", ["app", "input"])
def test_unchecked_step_has_no_verdict_line(mp, domain):
    # app: "some window is current" is no check; it used to read "Verified: True(confidence: 1.0, ...)".
    step = IntentStep(step_id=1, description="Type hello", expected_output="", domain=domain)
    lines = _last_verdict(mp, step, {"action": "type_text", "parameters": {"text": "hello"}},
                          lambda: ActionResult(success=True, data={}, method_used="sendinput"))
    assert lines == []
