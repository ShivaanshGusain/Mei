"""1a.6: what may raise a remembered goal's trust.

- check_step says whether a real inspection ran; verify_step's ok/fail
  decisions are unchanged.
- step_evidence: the tool verifier's verdict first, then a real step check,
  otherwise nothing.
- One rule for both outcomes: a success counts as verified only if every step
  was confirmed, and every failure counts.
- A new goal's verified_total_count counts only a verified first attempt.
- 1a-f4: a path the tool itself reported is checked in any step domain, so
  the same call is not verified or not by Phi's domain label (F4, F10);
  outside the file branch only when it is the step's own planned path and the
  tool reports back everything else the step asked for (F12: a
  change_directory done for "run git status in <folder>" confirms nothing).

Runs on any OS: evaluator.py, microplanner.py, episodic.py and procedural.py
are the real code, loaded from their files with stand-ins for the Windows-only
and model-loading modules (as in tests/test_create_split.py).
"""
import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from Mei.core.config import ActionResult
from Mei.core.task import IntentSequence, IntentStep

REPO = Path(__file__).resolve().parent.parent
MENU = ["create_folder", "type_text", "launch_app", "list_files"]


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


class Ctx:
    """Stand-in for ExecutionContext (the real one imports win32)."""
    def __init__(self, current_window=None, **variables):
        self.vars = dict(variables)
        self.current_window = current_window

    def get_variable(self, key, default=None):
        return self.vars.get(key, default)

    def set_variable(self, key, value):
        self.vars[key] = value

    def elapsed_time_ms(self):
        return 0.0


@pytest.fixture
def evaluator(monkeypatch):
    return _load(monkeypatch, "Mei.cognition.planning.evaluator", "Mei/cognition/planning/evaluator.py", {
        "Mei.cognition.planning": _pkg("Mei.cognition.planning"),
        "Mei.action": _pkg("Mei.action"),
        "Mei.action.context": _mod("Mei.action.context", ExecutionContext=object),
    })


def ok(**data):
    return ActionResult(success=True, data=dict(data), method_used="test")


def ns_step(domain="file", target=None, description="", parameters=None):
    return SimpleNamespace(domain=domain, target=target, description=description,
                           expected_output="", parameters=parameters or {})


# ── check_step: did a real inspection run? ───────────────────────────────────

def test_check_step_marks_real_checks(evaluator, tmp_path):
    there = tmp_path / "there.txt"; there.write_text("x", encoding="utf-8")
    folder = tmp_path / "made"; folder.mkdir()
    window = Ctx(current_window=object(), current_window_title="Untitled - Notepad",
                 current_url="https://www.youtube.com/results?q=x")
    cases = [  # (step, result, action, context, ok, checked, text in the reason)
        (ns_step(), ok(path=str(there)), "list_files", None, True, True, f"'{there}' exists"),
        (ns_step(), ok(path=str(tmp_path / "missing")), "list_files", None, False, True, "does not exist"),
        (ns_step(), ok(path=str(tmp_path / "gone"), method="recycle_bin"), "delete_path", None,
         True, True, "no longer exists"),
        (ns_step(), ok(destination=str(there)), "rename_or_move", None, True, True, f"'{there}' exists"),
        (ns_step(description="Create a new folder named made"), ok(path=str(folder)), "create_folder", None,
         True, True, "is a folder"),
        (ns_step(description="Create made"), ok(path=str(folder)), "create_file_or_folder", None,
         True, True, "exists"),
        (ns_step("window", target="notepad"), ok(), "focus_window", window, True, True, "matches 'notepad'"),
        (ns_step("window", target="calc"), ok(), "focus_window", window, False, True, "does not match"),
        (ns_step("web", target="youtube.com"), ok(), "web_navigate", window, True, True, "matches 'youtube.com'"),
        (ns_step("app"), ok(), "launch_app", Ctx(), False, True, "No active window"),
    ]
    for step, result, action, ctx, want_ok, want_checked, text in cases:
        got_ok, reason, checked = evaluator.check_step(step, result, ctx, action=action)
        assert (got_ok, checked) == (want_ok, want_checked), (action, reason)
        assert text in reason, (action, reason)
        assert evaluator.verify_step(step, result, ctx, action=action) == (got_ok, reason)


def test_trivial_passes_are_not_checks(evaluator, tmp_path):
    window = Ctx(current_window=object(), current_window_title="", current_url="")
    cases = [
        (ns_step("app"), ok(), "launch_app", window),   # a window left over from an earlier step
        (ns_step("window", target=None), ok(), "focus_window", window),   # replays have no target
        (ns_step("web", target=None), ok(), "web_navigate", window),
        (ns_step("web", target="youtube.com"), ok(), "web_navigate", window),   # no URL to compare
        (ns_step(), ok(method="recycle_bin"), "delete_path", None),
        (ns_step(), ok(), "list_files", None),   # no path anywhere
        (ns_step("input"), ok(), "type_text", None),
        (ns_step("utility"), ok(), "wait", None),
        (ns_step("unknown"), ok(), "hotkey", None),
    ]
    for step, result, action, ctx in cases:
        assert evaluator.check_step(step, result, ctx, action=action) == (True, "Success", False), action
        assert evaluator.verify_step(step, result, ctx, action=action) == (True, "Success")
    failed = ActionResult(success=False, error="boom")
    assert evaluator.check_step(ns_step(), failed, None) == (False, "boom", False)


def test_a_planned_path_is_no_evidence_for_a_tool_that_reported_none(evaluator, tmp_path):
    # "Save notes.txt" -> hotkey: notes.txt existing before the step is not a
    # confirmation (1a.6 review). ok/fail is unchanged; only `checked` differs.
    notes = tmp_path / "notes.txt"; notes.write_text("x", encoding="utf-8")
    save = ns_step(description="Save notes.txt", parameters={"path": str(notes)})
    by_target = ns_step(description="Save notes.txt", target=str(notes))
    for step in (save, by_target):
        for action, result in (("hotkey", ok(keys="ctrl+s")), ("type_text", ok(text="hi", chars=2)),
                               ("click", ok()), ("get_cwd", ok(cwd=str(tmp_path), exists=True))):
            got_ok, reason, checked = evaluator.check_step(step, result, None, action=action)
            assert (got_ok, checked) == (True, False), (action, reason)
            assert evaluator.step_evidence(result, checked, reason)["level"] == "none", action
            assert evaluator.verify_step(step, result, None, action=action) == (True, reason)
    # A planned path that is missing still fails the step, as before.
    missing = ns_step(parameters={"path": str(tmp_path / "nope.txt")})
    got_ok, reason, _ = evaluator.check_step(missing, ok(keys="ctrl+s"), None, action="hotkey")
    assert got_ok is False and "does not exist" in reason
    # A reported working folder that is gone is no evidence, and no failure either (as before).
    gone_cwd = ok(old_cwd="C:/", new_cwd=str(tmp_path / "gone"))
    assert evaluator.check_step(ns_step(), gone_cwd, None, action="change_directory") == (True, "Success", False)


def test_a_path_the_tool_reported_is_evidence(evaluator, tmp_path):
    notes = tmp_path / "notes.txt"; notes.write_text("x", encoding="utf-8")
    folder = tmp_path / "work"; folder.mkdir()
    moved = tmp_path / "moved.txt"; moved.write_text("x", encoding="utf-8")
    cases = [  # (step, result, action, text in the reason)
        (ns_step(description="Create a file named notes.txt", parameters={"path": str(notes)}),
         ok(path=str(notes), type="file"), "create_file", "is a file"),
        (ns_step(parameters={"path": str(notes)}), ok(source=str(notes), destination=str(moved)),
         "rename_or_move", f"'{moved}' exists"),
        # change_directory reports only new_cwd; open_folder reports path and new_cwd.
        (ns_step(parameters={"path": str(folder)}), ok(old_cwd="C:/", new_cwd=str(folder)),
         "change_directory", f"'{folder}' exists"),
        (ns_step(), ok(old_cwd="C:/", new_cwd=str(folder)), "change_directory", f"'{folder}' exists"),
        (ns_step(parameters={"path": str(folder)}),
         ok(path=str(folder), opened_in_explorer=True, old_cwd="C:/", new_cwd=str(folder)),
         "open_folder", f"'{folder}' exists"),
        (ns_step(), ok(path=str(notes), content="x"), "read_file", f"'{notes}' exists"),
    ]
    for step, result, action, text in cases:
        got_ok, reason, checked = evaluator.check_step(step, result, None, action=action)
        assert (got_ok, checked) == (True, True), (action, reason)
        assert text in reason, (action, reason)
        assert evaluator.step_evidence(result, checked, reason)["level"] == "verified", action


# ── step_evidence ────────────────────────────────────────────────────────────

def _v(verified, confidence, reason="r"):
    return {"verification": {"verified": verified, "confidence": confidence, "reason": reason}}


@pytest.mark.parametrize("data, checked, level, confidence, source", [
    (_v(True, 0.95), False, "verified", 0.95, "tool"),
    (_v(True, 0.85), False, "verified", 0.85, "tool"),       # inclusive, like the blocking policy
    (_v(True, 0.7), False, "weak", 0.7, "tool"),             # a low-confidence positive
    (_v(False, 0.6), False, "weak", 0.6, "tool"),            # a weak negative that did not block
    (_v(None, 0.0), False, "weak", 0.0, "tool"),             # the verifier raised
    (_v(None, 0.9), False, "weak", 0.9, "tool"),             # only verified=True confirms
    (_v(False, 0.6), True, "weak", 0.6, "tool"),             # the tool's verdict beats a passing step check
    (_v(True, "n/a"), False, "weak", 0.0, "tool"),           # junk confidence never crashes
    ({}, True, "verified", None, "step_check"),
    ({}, False, "none", None, None),
    (None, False, "none", None, None),
    (None, True, "verified", None, "step_check"),
])
def test_step_evidence_levels(evaluator, data, checked, level, confidence, source):
    ev = evaluator.step_evidence(ActionResult(success=True, data=data), checked, "'C:/x' exists")
    assert (ev["level"], ev["confidence"], ev["source"]) == (level, confidence, source)
    if source == "step_check":
        assert ev["reason"] == "'C:/x' exists"


def test_step_evidence_keeps_the_tool_reason(evaluator):
    ev = evaluator.step_evidence(ok(**_v(False, 0.6, "process running, no window")), False, "Success")
    assert ev["reason"] == "process running, no window"
    ev = evaluator.step_evidence(ok(**_v(False, 0.6, "")), False, "Success")
    assert ev["reason"] == "the tool's own check was inconclusive"


@pytest.mark.parametrize("verified, confidence, leaned", [
    (False, 0.6, False), (True, 0.7, True), (None, 0.0, None), ("yes", 0.7, None)])
def test_a_weak_verdict_keeps_which_way_it_leaned(evaluator, verified, confidence, leaned):
    ev = evaluator.step_evidence(ok(**_v(verified, confidence)), False, "Success")
    assert ev["level"] == "weak" and ev["leaned"] is leaned


def test_strong_confidence_matches_blocking_policy(evaluator):
    spec = importlib.util.spec_from_file_location("mei_verification_1a6", REPO / "Mei" / "action" / "verification.py")
    verification = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verification)
    assert evaluator.STRONG_CONFIDENCE == verification.BLOCKING_CONFIDENCE


# ── the sequence rule ────────────────────────────────────────────────────────

def _rec(level, domain="file"):
    return {"step_domain": domain, "evidence": {"level": level} if level else None}


def test_sequence_requires_every_step_verified(evaluator):
    seq = evaluator.sequence_has_verified_evidence
    assert seq([_rec("verified"), _rec("verified")]) is True
    assert seq([_rec("verified"), _rec("none", "input")]) is False
    assert seq([_rec("verified"), _rec("weak", "app")]) is False
    assert seq([]) is False
    # True under the old any-domain rule: one 'file' label was enough.
    assert seq([{"step_domain": "file"}, {"step_domain": "input"}]) is False
    assert seq([{"step_domain": "taught", "evidence": "verified"}]) is False


def test_failures_always_count(evaluator):
    assert evaluator.attempt_is_verified([], failed=True) is True
    assert evaluator.attempt_is_verified([_rec("none", "input")], failed=True) is True
    assert evaluator.attempt_is_verified([_rec("none", "input")], failed=False) is False
    assert evaluator.attempt_is_verified([_rec("verified")], failed=False) is True


# ── memory writes ────────────────────────────────────────────────────────────

class RecordingConn:
    def __init__(self):
        self.calls = []

    def execute(self, query, params=None):
        self.calls.append((query, params or {}))
        return []


def _graph_stubs(conn):
    return {
        "Mei.memory": _pkg("Mei.memory"),
        "Mei.memory.graph": _pkg("Mei.memory.graph"),
        "Mei.memory.graph.connection": _mod("Mei.memory.graph.connection", get_kuzu_connection=lambda: conn),
        "Mei.memory.graph.embedder": _mod("Mei.memory.graph.embedder", embed=lambda text: [0.0] * 384),
    }


@pytest.mark.parametrize("verified, expected", [(False, 0), (True, 1)])
def test_new_goal_counts_only_verified_attempts(monkeypatch, verified, expected):
    conn = RecordingConn()
    episodic = _load(monkeypatch, "Mei.memory.graph.episodic", "Mei/memory/graph/episodic.py", _graph_stubs(conn))
    episodic.write_episode(execution_id="exec_1", session_id="s", intent={"raw_command": "do x"},
                           step_results=[], success=True, duration_ms=0, verified=verified)
    query, params = next((q, p) for q, p in conn.calls if "CREATE (g:Goal" in q)
    assert "verified_total_count: $verified_total_count" in query
    assert "verified_total_count: 1" not in query
    assert params["verified_total_count"] == expected and params["verified_success_count"] == expected


@pytest.mark.parametrize("verified", [False, True])
def test_only_verified_attempts_move_the_verified_stats(monkeypatch, verified):
    conn = RecordingConn()
    procedural = _load(monkeypatch, "Mei.memory.graph.procedural", "Mei/memory/graph/procedural.py",
                       _graph_stubs(conn))
    procedural.update_goal_stats("g", success=True, duration_ms=0, verified=verified)
    (query, _), = conn.calls
    assert ("verified_" in query) is verified
    if verified:
        for column in ("verified_total_count", "verified_reliability", "verified_success_count"):
            assert f"g.{column} =" in query


# ── the planner's accounting (real microplanner) ─────────────────────────────

class ScriptedExecutor:
    """Runs each tool as the test scripts it; create_folder really makes the folder."""
    def __init__(self, **results):
        self.results = results
        self.ran = []

    def get_tool(self, name):
        return SimpleNamespace(schema={})

    def execute_single_action(self, action, params, context=None):
        self.ran.append(action)
        if action == "create_folder":
            Path(params["path"]).mkdir()
            return ok(path=params["path"])
        return self.results[action]()


class FakeLLM:
    last_tool_call_mode = "per_tool"
    last_tool_call_error = None

    def __init__(self, calls):
        self.calls = list(calls)

    def chat_tool_call(self, **kw):
        return self.calls.pop(0)


@pytest.fixture
def mp(monkeypatch, evaluator):
    rec = SimpleNamespace(episodes=[], stats=[], events=[])
    mod = _load(monkeypatch, "Mei.cognition.planning.microplanner", "Mei/cognition/planning/microplanner.py", {
        "Mei.cognition.llm.engine": _mod("Mei.cognition.llm.engine", get_llm_engine=lambda role: None),
        "Mei.cognition.planning.prompt_builder": _mod("Mei.cognition.planning.prompt_builder",
                                                      build_step_prompt=lambda s, c: ("PROMPT", MENU)),
        "Mei.action.executor": _mod("Mei.action.executor", get_executor=lambda: None),
        "Mei.action.debug": _pkg("Mei.action.debug"),
        "Mei.action.debug.logger": _mod("Mei.action.debug.logger", get_execution_logger=lambda: SimpleNamespace(
            log_execution=lambda **kw: None)),
        "Mei.core.state": _mod("Mei.core.state", get_state_machine=lambda: SimpleNamespace(set_state=lambda s: True),
                               AgentState=SimpleNamespace(EXECUTING="EXECUTING", IDLE="IDLE", ERROR="ERROR")),
        "Mei.cognition.observation": _mod("Mei.cognition.observation", get_observation_builder=lambda: 1 / 0),
        "Mei.memory": _pkg("Mei.memory"),
        "Mei.memory.graph": _pkg("Mei.memory.graph"),
        "Mei.memory.graph.episodic": _mod("Mei.memory.graph.episodic",
                                          write_episode=lambda **kw: rec.episodes.append(kw)),
        "Mei.memory.graph.stability": _mod("Mei.memory.graph.stability", score_episode=lambda steps: 0.5),
        "Mei.memory.graph.procedural": _mod("Mei.memory.graph.procedural",
                                            update_goal_stats=lambda gid, **kw: rec.stats.append((gid, kw))),
    })
    monkeypatch.setattr(mod, "emit", lambda event, **data: rec.events.append((event.name, data)))
    rec.mod = mod
    return rec


def folder_step(tmp_path, step_id=1):
    return IntentStep(step_id=step_id, description="Create a new folder named mei_x", expected_output="",
                      domain="file", target=None), \
        {"action": "create_folder", "parameters": {"path": str(tmp_path / "mei_x")}}


def type_step(step_id=2):
    return IntentStep(step_id=step_id, description="Type hello", expected_output="", domain="input"), \
        {"action": "type_text", "parameters": {"text": "hello"}}


def launch_step(step_id=2):
    return IntentStep(step_id=step_id, description="Open Notepad", expected_output="", domain="app"), \
        {"action": "launch_app", "parameters": {"app_name": "notepad"}}


def run(mp, pairs, executor, ctx=None):
    planner = mp.mod.MicroPlanner()
    planner._llm = FakeLLM([call for _, call in pairs])
    planner._executor = executor
    ctx = ctx or Ctx(current_window=SimpleNamespace(title="Untitled - Notepad"))
    sequence = IntentSequence(raw_command="do it", steps=[step for step, _ in pairs])
    return planner.execute_sequence(sequence, ctx)


def executed(mp):
    return [d for name, d in mp.events if name == "TOOL_CALL_PROPOSED" and d["outcome"] == "executed"]


def test_new_episode_is_verified_only_if_every_step_was_confirmed(mp, tmp_path):
    executor = ScriptedExecutor(type_text=lambda: ok())
    assert run(mp, [folder_step(tmp_path), type_step()], executor) is True
    (episode,) = mp.episodes
    assert episode["verified"] is False, "the typed text was never checked"
    assert [sr["evidence"]["level"] for sr in episode["step_results"]] == ["verified", "none"]
    assert episode["step_results"][0]["evidence"]["reason"].endswith("is a folder")
    assert [d["evidence"] for d in executed(mp)] == ["verified", "none"]


def test_fully_confirmed_episode_is_verified(mp, tmp_path):
    executor = ScriptedExecutor(launch_app=lambda: ok(**_v(True, 0.95, "Window exists")))
    assert run(mp, [folder_step(tmp_path), launch_step()], executor) is True
    (episode,) = mp.episodes
    assert episode["verified"] is True
    assert episode["step_results"][1]["evidence"] == {"level": "verified", "confidence": 0.95,
                                                      "reason": "Window exists", "source": "tool"}


def test_replayed_success_moves_trust_only_when_every_step_was_confirmed(mp, tmp_path):
    weak = ScriptedExecutor(launch_app=lambda: ok(**_v(False, 0.6, "process running, no window")))
    ctx = Ctx(current_window=SimpleNamespace(title="Untitled - Notepad"), matched_goal_id="g1")
    assert run(mp, [folder_step(tmp_path), launch_step()], weak, ctx) is True
    assert mp.stats == [("g1", {"success": True, "duration_ms": 0.0, "verified": False})]
    assert mp.episodes == [], "a replay updates its goal, it does not store a new one"
    assert [d["evidence"] for d in executed(mp)] == ["verified", "weak"]


def test_every_failed_replay_counts(mp):
    # An 'input' step used to count only as an unverified failure, so the goal's
    # verified_reliability never dropped when such a replay broke.
    executor = ScriptedExecutor(type_text=lambda: ActionResult(success=False, error="no focused field"))
    step, call = type_step(step_id=1)
    planner = mp.mod.MicroPlanner()
    planner._executor = executor
    planner._llm = FakeLLM([call, {"action": "type_text", "parameters": {"text": "hello!"}},
                            {"action": "type_text", "parameters": {"text": "hello?"}}])
    ctx = Ctx(matched_goal_id="g1")
    assert planner.execute_sequence(IntentSequence(raw_command="type hello", steps=[step]), ctx) is False
    assert mp.stats == [("g1", {"success": False, "duration_ms": 0.0, "verified": True})]
    assert [d["evidence"] for d in executed(mp)] == [None, None, None]


def test_taught_steps_never_count_as_verified(evaluator):
    # TUI teach-save records carry no evidence (tui.py): never admitted as verified.
    taught = [{"action": "hotkey", "step_domain": "taught", "success": True}]
    assert evaluator.attempt_is_verified(taught, failed=False) is False


# ── 1a-f4: evidence from what ran, not Phi's domain label (F4, F10) ──────────
# Step 1 of every Phase 1a Windows run (harness_runs/p1a, 2026-12-16: 35 runs
# labelled it 'file', 6 'system') was this call with this result; it counted as
# verified only in the 'file' runs. Here the Desktop is a folder in tmp_path.

RECORDED_MENU = ["create_folder", "change_directory", "open_folder", "create_file", "rename_or_move"]


def recorded_step1(desktop, domain):
    step = IntentStep(step_id=1, description="Navigate to User Desktop",
                      expected_output="User Desktop directory is reached", domain=domain,
                      parameters={"path": str(desktop)})
    call = {"action": "change_directory", "parameters": {"path": str(desktop)}}
    result = lambda: ActionResult(success=True, method_used="context",
                                  data={"old_cwd": "C:\\Users\\Asus\\Projects\\Mei", "new_cwd": str(desktop)})
    return step, call, result


@pytest.mark.parametrize("domain", ["file", "system"])
def test_the_recorded_navigate_step_is_verified_in_either_domain(evaluator, tmp_path, domain):
    desktop = tmp_path / "Desktop"; desktop.mkdir()
    step, _, result = recorded_step1(desktop, domain)
    got = evaluator.check_step(step, result(), None, action="change_directory")
    assert got == (True, f"'{desktop}' exists", True)
    evidence = evaluator.step_evidence(result(), got[2], got[1])
    assert evidence == {"level": "verified", "confidence": None, "reason": f"'{desktop}' exists",
                        "source": "step_check"}
    verdict = evaluator.observation_verdict(evidence)
    assert verdict.verified is True and verdict.reason == f"'{desktop}' exists"


@pytest.mark.parametrize("domain", ["file", "system"])
def test_the_recorded_plan_is_stored_verified_in_either_domain(mp, monkeypatch, tmp_path, domain):
    monkeypatch.setattr(mp.mod, "build_step_prompt", lambda s, c: ("PROMPT", RECORDED_MENU))
    desktop = tmp_path / "Desktop"; desktop.mkdir()
    step1, call1, result1 = recorded_step1(desktop, domain)
    step2 = IntentStep(step_id=2, description="Create a new folder named mei_harness_c891356a",
                       expected_output="", domain="file")
    call2 = {"action": "create_folder", "parameters": {"path": str(desktop / "mei_harness_c891356a")}}
    executor = ScriptedExecutor(change_directory=result1)
    assert run(mp, [(step1, call1), (step2, call2)], executor) is True
    (episode,) = mp.episodes
    assert episode["verified"] is True
    assert [d["evidence"] for d in executed(mp)] == ["verified", "verified"]


def test_a_replayed_system_navigate_step_now_counts_as_verified(mp, monkeypatch, tmp_path):
    # F10: Tier 2 replays the stored step with its stored 'system' label, so
    # the goal's verified stats never moved.
    monkeypatch.setattr(mp.mod, "build_step_prompt", lambda s, c: ("PROMPT", RECORDED_MENU))
    desktop = tmp_path / "Desktop"; desktop.mkdir()
    step1, call1, result1 = recorded_step1(desktop, "system")
    step2, call2 = folder_step(desktop, step_id=2)
    ctx = Ctx(current_window=SimpleNamespace(title="Desktop"), matched_goal_id="g1")
    assert run(mp, [(step1, call1), (step2, call2)], ScriptedExecutor(change_directory=result1), ctx) is True
    assert mp.stats == [("g1", {"success": True, "duration_ms": 0.0, "verified": True})]


@pytest.mark.parametrize("domain", ["system", "app", "window", "web", "input", "utility", "unknown"])
def test_a_tool_that_reported_no_path_stays_unchecked_in_any_domain(evaluator, tmp_path, domain):
    there = tmp_path / "notes.txt"; there.write_text("x", encoding="utf-8")
    ctx = Ctx(current_window=object(), current_window_title="", current_url="")
    step = ns_step(domain, description="Save notes.txt", parameters={"path": str(there)})
    for action, result in (("hotkey", ok(keys="ctrl+s")), ("type_text", ok(text="hi", chars=2)),
                           ("launch_app", ok(pid=1, process_name="notepad.exe")),
                           ("get_cwd", ok(cwd=str(tmp_path), exists=True)),
                           ("focus_window", ok(hwnd=1, title="notes.txt - Notepad"))):
        got = evaluator.check_step(step, result, ctx, action=action)
        assert got == (True, "Success", False), (domain, action, got)
        assert evaluator.step_evidence(result, got[2], got[1])["level"] == "none"


# Outside the file branch (1a-f4 review, F12), a reported path is evidence only
# for the step's own planned path (parameters["path"], else its target; for a
# destination the plan's destination first), and only when the tool's own
# result reports back everything else the step asked for.
OUTSIDE_FILE = ["system", "app", "window", "web", "input", "utility", "unknown", None, "FILE"]
URL = "https://example.com/y.zip"


@pytest.mark.parametrize("domain", OUTSIDE_FILE + ["file"])
def test_a_reported_path_that_matches_the_plan_is_evidence_in_any_domain(evaluator, tmp_path, domain):
    # Planned parameters as Phi writes them ({"path": ...}) or as a Tier 2
    # replay carries them (the stored call's own parameters). The 'file' branch
    # gives the same answers, so the domain label decides nothing here.
    folder = tmp_path / "work"; folder.mkdir()
    kept = tmp_path / "kept.txt"; kept.write_text("x", encoding="utf-8")
    moved = tmp_path / "moved.txt"; moved.write_text("x", encoding="utf-8")
    fetched = tmp_path / "y.zip"; fetched.write_bytes(b"zip")
    gone = tmp_path / "gone.txt"
    ctx = Ctx(current_window=object(), current_window_title="", current_url="")
    cases = [  # (planned parameters, action, result, reason)
        ({"path": str(folder)}, "change_directory", ok(old_cwd="C:/", new_cwd=str(folder)), f"'{folder}' exists"),
        ({"path": str(folder)}, "open_folder",
         ok(path=str(folder), opened_in_explorer=True, old_cwd="C:/", new_cwd=str(folder)), f"'{folder}' exists"),
        ({"path": str(folder)}, "list_files", ok(path=str(folder), entries=[], count=0, truncated=False),
         f"'{folder}' exists"),
        ({"path": str(kept)}, "read_file", ok(path=str(kept), content="1: x"), f"'{kept}' exists"),
        ({"path": str(gone)}, "delete_path", ok(path=str(gone), type="file", method="recycle_bin", recoverable=True),
         f"'{gone}' no longer exists"),
        ({"source": str(tmp_path / "a.txt"), "destination": str(moved)}, "rename_or_move",
         ok(source=str(tmp_path / "a.txt"), destination=str(moved)), f"'{moved}' exists"),
        ({"url": URL, "destination": str(fetched)}, "download_file",
         ok(url=URL, destination=str(fetched), size_bytes=3, content_type="application/zip"), f"'{fetched}' exists"),
        ({"url": URL, "path": str(fetched)}, "download_file",   # Phi's word for it: path
         ok(url=URL, destination=str(fetched), size_bytes=3, content_type="application/zip"), f"'{fetched}' exists"),
    ]
    for params, action, result, reason in cases:
        step = ns_step(domain, parameters=params)
        got = evaluator.check_step(step, result, ctx, action=action)
        assert got == (True, reason, True), (domain, action, got)
        assert evaluator.step_evidence(result, got[2], got[1])["level"] == "verified", (domain, action)


@pytest.mark.parametrize("domain", OUTSIDE_FILE)
def test_a_reported_path_that_the_plan_did_not_ask_for_is_no_evidence(evaluator, tmp_path, domain):
    folder = tmp_path / "work"; folder.mkdir()
    other = tmp_path / "other"; other.mkdir()
    kept = tmp_path / "kept.txt"; kept.write_text("x", encoding="utf-8")
    moved = tmp_path / "moved.txt"; moved.write_text("x", encoding="utf-8")
    fetched = tmp_path / "y.zip"; fetched.write_bytes(b"zip")
    cd = ok(old_cwd="C:/", new_cwd=str(folder))
    download = ok(url=URL, destination=str(fetched), size_bytes=3, content_type="application/zip")
    ctx = Ctx(current_window=object(), current_window_title="", current_url="")
    cases = [  # (planned parameters, action, result)
        ({}, "change_directory", cd),                                     # no planned path at all
        (None, "change_directory", cd),
        ({"path": str(other)}, "change_directory", cd),                   # another folder
        ({"path": str(folder / "notes.txt")}, "change_directory", cd),
        ({"path": "work"}, "change_directory", cd),                       # relative to another folder
        ({"source": str(tmp_path / "a.txt"), "destination": str(tmp_path / "elsewhere.txt")}, "rename_or_move",
         ok(source=str(tmp_path / "a.txt"), destination=str(moved))),
        ({"source": str(tmp_path / "b.txt"), "destination": str(moved)}, "rename_or_move",   # moved another file
         ok(source=str(tmp_path / "a.txt"), destination=str(moved))),
        ({"url": "https://example.com/other.zip", "destination": str(fetched)}, "download_file", download),
        ({"path": str(folder)}, "download_file", download),
        # A move/download step's own paths, reached by a navigate tool: nothing moved or downloaded.
        ({"source": str(kept), "destination": str(folder)}, "change_directory", cd),
        ({"url": URL, "destination": str(folder)}, "change_directory", cd),
        # Contradicting paths: no evidence, and outside the file branch no failure either (as before).
        ({"path": str(kept)}, "delete_path", ok(path=str(kept), method="recycle_bin")),
        ({"path": str(tmp_path / "missing")}, "change_directory", ok(old_cwd="C:/", new_cwd=str(tmp_path / "missing"))),
        ({"url": URL, "destination": str(tmp_path / "z.zip")}, "download_file",
         ok(url=URL, destination=str(tmp_path / "z.zip"))),
    ]
    for params, action, result in cases:
        step = ns_step(domain, parameters=params)
        assert evaluator.check_step(step, result, ctx, action=action) == (True, "Success", False), \
            (domain, params, action)


# What a step asks for besides its path (the keys Phi's prompt names - url,
# query, text - and the ones the fast patterns and stored calls carry). A
# change_directory or open_folder reports none of them back.
@pytest.mark.parametrize("key, value", [
    ("command", "git status"), ("command", ["git", "status"]), ("url", "https://example.com"),
    ("query", "lofi"), ("text", "hello"), ("keys", ["ctrl", "s"]), ("hotkey", "ctrl+s"),
    ("content", "x = 1"), ("direction", "down"), ("is_dir", True), ("is_dir", False), ("app_name", "notepad"),
    ("seconds", 3),
])
@pytest.mark.parametrize("domain", ["system", "unknown"])
def test_a_step_that_asks_for_more_than_a_path_is_not_confirmed_by_one(evaluator, tmp_path, domain, key, value):
    folder = tmp_path / "work"; folder.mkdir()
    step = ns_step(domain, parameters={"path": str(folder), key: value})
    for action, result in (("change_directory", ok(old_cwd="C:/", new_cwd=str(folder))),
                           ("open_folder", ok(path=str(folder), opened_in_explorer=True, new_cwd=str(folder)))):
        got = evaluator.check_step(step, result, None, action=action)
        assert got == (True, "Success", False), (key, action, got)
        assert evaluator.step_evidence(result, got[2], got[1])["level"] == "none"


def test_empty_parameters_ask_for_nothing(evaluator, tmp_path):
    folder = tmp_path / "work"; folder.mkdir()
    step = ns_step("system", parameters={"path": str(folder), "command": None, "text": "  ", "keys": [], "query": {}})
    got = evaluator.check_step(step, ok(old_cwd="C:/", new_cwd=str(folder)), None, action="change_directory")
    assert got == (True, f"'{folder}' exists", True)


def test_parameters_that_are_not_a_dict_confirm_nothing(evaluator, tmp_path):
    folder = tmp_path / "work"; folder.mkdir()
    cd = ok(old_cwd="C:/", new_cwd=str(folder))
    step = ns_step("system", target=str(folder))
    step.parameters = ["cd", str(folder)]
    assert evaluator.check_step(step, cd, None, action="change_directory") == (True, "Success", False)
    step.parameters = None       # nothing asked besides the target
    assert evaluator.check_step(step, cd, None, action="change_directory") == (True, f"'{folder}' exists", True)


def test_the_target_is_the_planned_path_when_the_parameters_name_none(evaluator, tmp_path):
    folder = tmp_path / "work"; folder.mkdir()
    cd = ok(old_cwd="C:/", new_cwd=str(folder))
    assert evaluator.check_step(ns_step("system", target=str(folder)), cd, None, action="change_directory") \
        == (True, f"'{folder}' exists", True)
    # parameters["path"] comes first, as in the file branch: a target that matches does not help.
    planned_elsewhere = ns_step("system", target=str(folder), parameters={"path": str(tmp_path / "other")})
    assert evaluator.check_step(planned_elsewhere, cd, None, action="change_directory") == (True, "Success", False)
    for target in ("Desktop", "work", "User Desktop", ""):
        assert evaluator.check_step(ns_step("system", target=target), cd, None, action="change_directory") \
            == (True, "Success", False), target


def test_the_planned_path_is_compared_after_normalising(evaluator, tmp_path):
    folder = tmp_path / "work"; folder.mkdir()
    cd = ok(old_cwd="C:/", new_cwd=str(folder))
    for planned in (str(folder) + "/", str(tmp_path / "work" / "." / "sub" / ".."), str(tmp_path) + "//work"):
        got = evaluator.check_step(ns_step("system", parameters={"path": planned}), cd, None, action="change_directory")
        assert got == (True, f"'{folder}' exists", True), planned


@pytest.mark.skipif(sys.platform != "win32", reason="Windows path spelling (normcase folds case and slashes)")
def test_the_recorded_spelling_matches_on_windows(evaluator, tmp_path):
    # Phi plans "C:/Users/Asus/Desktop"; change_directory reports "C:\\Users\\Asus\\Desktop".
    folder = tmp_path / "Desktop"; folder.mkdir()
    cd = ok(old_cwd="C:\\", new_cwd=str(folder))
    for planned in (str(folder).replace("\\", "/"), str(folder).upper(), str(folder).lower().replace("\\", "/")):
        got = evaluator.check_step(ns_step("system", parameters={"path": planned}), cd, None, action="change_directory")
        assert got == (True, f"'{folder}' exists", True), planned


@pytest.mark.parametrize("domain", ["system", "file"])
def test_a_relative_reported_path_is_shown_absolute_in_the_reason(evaluator, tmp_path, monkeypatch, domain):
    (tmp_path / "Desktop").mkdir()
    monkeypatch.chdir(tmp_path)
    step = ns_step(domain, parameters={"path": "Desktop"})
    got = evaluator.check_step(step, ok(old_cwd="C:/", new_cwd="Desktop"), None, action="change_directory")
    assert got == (True, f"'{tmp_path / 'Desktop'}' exists", True)


# F12 (T8 planner probe, 2026-12-16): for "run git status in
# C:/Users/Asus/Projects/Mei" the planner picked change_directory to that
# folder. 1a-f4 as first built stored that as a verified step, so the episode
# would have been admitted as verified and exported as training data.
GIT_STEP = "run git status in the project folder"


@pytest.mark.parametrize("parameters", [
    {},                                   # as recorded: no parameters, no target
    {"command": "git status"},            # with the command (the shell on)
    {"command": "git status", "path": "<proj>"},   # the folder matches, the command never ran
])
def test_a_navigate_call_for_a_command_step_is_not_evidence(evaluator, tmp_path, parameters):
    proj = tmp_path / "Mei"; proj.mkdir()
    params = {k: (str(proj) if v == "<proj>" else v) for k, v in parameters.items()}
    step = IntentStep(step_id=1, description=GIT_STEP, expected_output="git status output is shown",
                      domain="system", parameters=params)
    result = ActionResult(success=True, method_used="context", data={"old_cwd": "C:/", "new_cwd": str(proj)})
    got = evaluator.check_step(step, result, None, action="change_directory")
    assert got == (True, "Success", False)
    evidence = evaluator.step_evidence(result, got[2], got[1])
    assert evidence["level"] == "none"
    assert evaluator.attempt_is_verified([{"evidence": evidence}], failed=False) is False


@pytest.mark.parametrize("shell, parameters", [("", {}), ("1", {"command": "git status"})])
def test_a_command_step_done_by_change_directory_is_not_stored_verified(mp, monkeypatch, tmp_path, shell, parameters):
    # The real microplanner: with the shell off a step that carries the command
    # is refused before planning, so the shell-on case is the one that runs.
    monkeypatch.setenv("MEI_ENABLE_SHELL", shell)
    monkeypatch.setattr(mp.mod, "build_step_prompt", lambda s, c: ("PROMPT", RECORDED_MENU))
    proj = tmp_path / "Mei"; proj.mkdir()
    step = IntentStep(step_id=1, description=GIT_STEP, expected_output="git status output is shown",
                      domain="system", parameters=parameters)
    call = {"action": "change_directory", "parameters": {"path": str(proj)}}
    executor = ScriptedExecutor(change_directory=lambda: ok(old_cwd="C:/", new_cwd=str(proj)))
    assert run(mp, [(step, call)], executor) is True
    (episode,) = mp.episodes
    assert episode["verified"] is False
    assert [sr["evidence"]["level"] for sr in episode["step_results"]] == ["none"]
    assert [d["evidence"] for d in executed(mp)] == ["none"]


def test_the_domain_checks_still_decide_ok_or_fail(evaluator, tmp_path):
    folder = tmp_path / "work"; folder.mkdir()
    opened = ok(path=str(folder), opened_in_explorer=True, new_cwd=str(folder))
    notepad = Ctx(current_window=object(), current_window_title="Untitled - Notepad", current_url="")
    got = evaluator.check_step(ns_step("window", target="Explorer"), opened, notepad, action="open_folder")
    assert got[0] is False and "does not match target 'Explorer'" in got[1]
    got = evaluator.check_step(ns_step("app"), opened, Ctx(), action="open_folder")
    assert got == (False, "No active window found after app operation", True)
    got = evaluator.check_step(ns_step("window", target="notepad"), opened, notepad, action="open_folder")
    assert got == (True, "Foreground window 'Untitled - Notepad' matches 'notepad'", True)
