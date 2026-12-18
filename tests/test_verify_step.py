"""1a-g1 (N1): a "verify" step that the previous step already confirmed.

Phi plans "delete x.txt in the mei_gate folder on the Desktop" as 4 steps
(recorded on Windows, 2026-12-17: mei-scratch/p1af/decompose_delete.txt):
navigate, open the folder, "Delete the file x.txt", "Verify deletion of x.txt"
with {'path': ...x.txt}. The planner answered step 4 with delete_path again,
which failed validation (the file is gone); the retries were blocked as
duplicates and every approved delete ended PLAN_FAILED with nothing stored.

- verified_state: only a pure check of a path's state (gone / exists).
- confirmed_by_previous_step: same path (normcase(abspath)), the previous
  step's evidence "verified" with the same state, and the disk agrees.
- The microplanner completes such a step without a tool call, records it with
  the previous step's evidence, and memory stores no action for it; the stored
  goal replays as Tier 2. Anything else asks the planner as before.

Runs on any OS: verify_step.py, evaluator.py, microplanner.py and episodic.py
are the real code, loaded from their files with stand-ins for the Windows-only
and model-loading modules (as in tests/test_memory_gate.py).
"""
import importlib.util
import json
import os
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from Mei.cognition import verify_step as vs
from Mei.core.config import ActionResult
from Mei.core.task import IntentSequence, IntentStep

REPO = Path(__file__).resolve().parent.parent
MENU = ["change_directory", "open_folder", "delete_path", "list_files", "create_file"]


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


# ── verified_state: is the step only a check of a path's state? ──────────────

@pytest.mark.parametrize("text", [
    # the three recorded step-4 wordings
    "Verify deletion of x.txt",
    "Verify deletion of 'x.txt'",
    "Verify that 'x.txt' has been deleted",
    "Confirm that x.txt no longer exists",
    "Check whether C:/Users/Asus/Desktop/mei_gate/x.txt was removed",
    "Make sure x.txt is gone",
    "Ensure x.txt does not exist in the mei_gate folder",
    "Verify x.txt doesn't exist in 'mei_gate'",
    "Verify 'notes and todo.txt' was deleted",
    "verify removal of x.txt.",
])
def test_checks_of_absence(text):
    assert vs.verified_state(text) == vs.GONE


@pytest.mark.parametrize("text", [
    "Verify the folder mei_x was created",
    "Make sure notes.txt is present on the Desktop",
    "Check that C:/x/y.txt exists",
    "Confirm the existence of report.pdf in Downloads",
])
def test_checks_of_presence(text):
    assert vs.verified_state(text) == vs.EXISTS


@pytest.mark.parametrize("text", [
    "Delete the file x.txt",
    "Open the mei_gate folder",
    "Navigate to the Desktop directory",
    "Create a file and verify it exists",
    "Verify x.txt exists and contains hello",
    "Verify x.txt was created with the text hello",
    "Verify the file contains hello",
    "Verify the folder is empty",
    "Verify that x.txt was not deleted",
    "Verify the deleted file no longer exists",
    "Verify x.txt was deleted, then open the folder",
    "Verify the window is open",
    "Verify the result",
    # how it is gone: delete_path sends to the Recycle Bin (1a-g review)
    "Verify x.txt is permanently deleted",
    "Ensure x.txt is deleted from the Recycle Bin",
    "Make sure x.txt is gone forever",
    "Verify x.txt was removed from the trash",
    "",
    None,
    42,
])
def test_anything_else_is_not_a_pure_check(text):
    assert vs.verified_state(text) is None


# ── confirmed_by_previous_step ───────────────────────────────────────────────

def verify_step_for(path, description="Verify deletion of x.txt", **extra):
    return SimpleNamespace(description=description, parameters={"path": str(path), **extra})


def delete_record(path, level="verified"):
    return {"action": "delete_path", "data": {"path": str(path), "type": "file", "method": "recycle_bin"},
            "evidence": {"level": level, "confidence": None, "reason": f"'{path}' no longer exists",
                         "source": "step_check" if level == "verified" else None}}


def test_a_verified_delete_confirms_the_check_of_its_path(tmp_path):
    gone = tmp_path / "x.txt"
    assert vs.confirmed_by_previous_step(verify_step_for(gone), delete_record(gone)) == {
        "state": "gone", "path": str(gone)}


@pytest.mark.skipif(os.name != "nt", reason="normcase folds case and slashes only on Windows")
def test_the_recorded_spelling_matches_on_windows(tmp_path):
    gone = tmp_path / "x.txt"
    planned = str(gone).replace("\\", "/").upper()
    assert vs.confirmed_by_previous_step(verify_step_for(planned), delete_record(gone))


def test_a_relative_spelling_of_the_same_path_matches(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert vs.confirmed_by_previous_step(verify_step_for("x.txt"), delete_record(tmp_path / "x.txt"))


@pytest.mark.parametrize("level", ["weak", "none"])
def test_an_unverified_previous_step_confirms_nothing(tmp_path, level):
    gone = tmp_path / "x.txt"
    assert vs.confirmed_by_previous_step(verify_step_for(gone), delete_record(gone, level)) is None


def test_another_path_is_not_confirmed(tmp_path):
    assert vs.confirmed_by_previous_step(verify_step_for(tmp_path / "y.txt"),
                                         delete_record(tmp_path / "x.txt")) is None


def test_the_disk_must_still_agree(tmp_path):
    back = tmp_path / "x.txt"; back.write_text("again", encoding="utf-8")
    assert vs.confirmed_by_previous_step(verify_step_for(back), delete_record(back)) is None


@pytest.mark.parametrize("params", [
    {},
    {"expected_output": "File x.txt does not exist at C:/Users/Asus/Desktop/mei_gate/x.txt"},
    {"path": "PATH", "content": "hello"},
    {"source": "PATH"},
])
def test_the_step_must_name_the_path_and_nothing_else(tmp_path, params):
    gone = tmp_path / "x.txt"
    step = SimpleNamespace(description="Verify deletion of x.txt",
                           parameters={k: (str(gone) if v == "PATH" else v) for k, v in params.items()})
    assert vs.confirmed_by_previous_step(step, delete_record(gone)) is None


def test_empty_extra_parameters_ask_for_nothing(tmp_path):
    gone = tmp_path / "x.txt"
    assert vs.confirmed_by_previous_step(verify_step_for(gone, content="", target=None), delete_record(gone))


def test_the_state_must_be_the_one_the_previous_tool_confirms(tmp_path):
    made = tmp_path / "x.txt"; made.write_text("", encoding="utf-8")
    created = {"action": "create_file", "data": {"path": str(made)},
               "evidence": {"level": "verified", "reason": f"'{made}' is a file"}}
    assert vs.confirmed_by_previous_step(verify_step_for(made, "Verify x.txt was created"), created) == {
        "state": "exists", "path": str(made)}
    assert vs.confirmed_by_previous_step(verify_step_for(made), created) is None
    gone = tmp_path / "gone.txt"
    assert vs.confirmed_by_previous_step(verify_step_for(gone, "Verify gone.txt exists"), delete_record(gone)) is None


@pytest.mark.parametrize("description, expected_output", [
    ("Verify the folder reports was created", None),
    ("Verify the folder reports exists", None),
    ("Check that the reports directory is present", None),
    ("Verify reports was created", "The folder reports exists on the Desktop"),
])
def test_a_check_of_the_other_type_than_the_disk_shows_is_not_confirmed(tmp_path, description, expected_output):
    # 1a-g review: Phi's "Create reports" named no type, so create_file made a
    # FILE named reports and was verified; the next step checks for a folder.
    made = tmp_path / "reports"; made.write_text("", encoding="utf-8")
    created = {"action": "create_file", "data": {"path": str(made)},
               "evidence": {"level": "verified", "reason": f"'{made}' is a file"}}
    step = verify_step_for(made, description); step.expected_output = expected_output
    assert vs.confirmed_by_previous_step(step, created) is None
    step = verify_step_for(made, description.replace("folder", "file").replace("directory", "file"))
    step.expected_output = expected_output and expected_output.replace("folder", "file")
    assert vs.confirmed_by_previous_step(step, created) == {"state": "exists", "path": str(made)}


def test_a_check_for_a_file_after_a_folder_was_made_is_not_confirmed(tmp_path):
    made = tmp_path / "reports"; made.mkdir()
    created = {"action": "create_folder", "data": {"path": str(made)},
               "evidence": {"level": "verified", "reason": f"'{made}' is a folder"}}
    assert vs.confirmed_by_previous_step(verify_step_for(made, "Verify the file reports was created"),
                                         created) is None
    assert vs.confirmed_by_previous_step(verify_step_for(made, "Verify the folder reports was created"),
                                         created) == {"state": "exists", "path": str(made)}


def test_a_move_confirms_its_destination(tmp_path):
    dest = tmp_path / "b.txt"; dest.write_text("", encoding="utf-8")
    moved = {"action": "rename_or_move", "data": {"source": str(tmp_path / "a.txt"), "destination": str(dest)},
             "evidence": {"level": "verified", "reason": f"'{dest}' exists"}}
    step = SimpleNamespace(description="Confirm b.txt exists", parameters={"destination": str(dest)})
    assert vs.confirmed_by_previous_step(step, moved) == {"state": "exists", "path": str(dest)}


@pytest.mark.parametrize("record", [None, {}, {"action": "open_folder", "data": {"path": "x"},
                                               "evidence": {"level": "verified"}}])
def test_a_tool_that_confirms_no_state_confirms_nothing(tmp_path, record):
    assert vs.confirmed_by_previous_step(verify_step_for(tmp_path / "x"), record) is None


# ── the real microplanner on the recorded 4-step plan ────────────────────────

class ScriptedExecutor:
    """Runs the recorded plan's tools on tmp_path. delete_path removes the file
    (send2trash's result shape) and fails validation once it is gone, as on
    Windows (validate_path_safe(must_exist=True))."""
    def __init__(self):
        self.ran = []

    def get_tool(self, name):
        return SimpleNamespace(schema={})

    def execute_single_action(self, action, params, context=None):
        self.ran.append((action, dict(params)))
        path = params.get("path")
        if action in ("change_directory", "open_folder"):
            data = {"old_cwd": "C:/Users/Asus/Projects/Mei", "new_cwd": path}
            if action == "open_folder":
                data.update(path=path, opened_in_explorer=True)
            return ActionResult(success=True, data=data, method_used="context")
        if action == "delete_path":
            if not os.path.exists(path):
                return ActionResult(success=False, error=f"Validation failed: Path does not exist: {path}",
                                    error_code="validation_failed")
            os.remove(path)
            return ActionResult(success=True, method_used="send2trash", data={
                "path": path, "type": "file", "method": "recycle_bin", "recoverable": True})
        if action == "create_file":
            Path(path).write_text("", encoding="utf-8")
            return ActionResult(success=True, data={"path": path, "type": "file"}, method_used="filesystem")
        return ActionResult(success=True, data={}, method_used="test")


class FakeLLM:
    last_tool_call_mode = "per_tool"
    last_tool_call_error = None

    def __init__(self, calls):
        self.calls = list(calls)
        self.asked = 0

    def chat_tool_call(self, **kw):
        self.asked += 1
        return self.calls.pop(0)


class Ctx:
    def __init__(self, **variables):
        self.vars = dict(variables)
        self.current_window = SimpleNamespace(title="mei_gate - File Explorer")

    def get_variable(self, key, default=None):
        return self.vars.get(key, default)

    def set_variable(self, key, value):
        self.vars[key] = value

    def elapsed_time_ms(self):
        return 0.0


class RecordingConn:
    def __init__(self):
        self.calls = []

    def execute(self, query, params=None):
        self.calls.append((query, params or {}))
        return []


@pytest.fixture
def mp(monkeypatch):
    rec = SimpleNamespace(stats=[], events=[], logged=[], conn=RecordingConn())
    _load(monkeypatch, "Mei.cognition.planning.evaluator", "Mei/cognition/planning/evaluator.py", {
        "Mei.cognition.planning": _pkg("Mei.cognition.planning"),
        "Mei.action": _pkg("Mei.action"),
        "Mei.action.context": _mod("Mei.action.context", ExecutionContext=object),
    })
    # The real episodic.write_episode on a connection that records its Cypher.
    _load(monkeypatch, "Mei.memory.graph.episodic", "Mei/memory/graph/episodic.py", {
        "Mei.memory": _pkg("Mei.memory"),
        "Mei.memory.graph": _pkg("Mei.memory.graph"),
        "Mei.memory.graph.connection": _mod("Mei.memory.graph.connection", get_kuzu_connection=lambda: rec.conn),
        "Mei.memory.graph.embedder": _mod("Mei.memory.graph.embedder", embed=lambda text: [0.0] * 384),
    })
    mod = _load(monkeypatch, "Mei.cognition.planning.microplanner", "Mei/cognition/planning/microplanner.py", {
        "Mei.cognition.llm.engine": _mod("Mei.cognition.llm.engine", get_llm_engine=lambda role: None),
        "Mei.cognition.planning.prompt_builder": _mod("Mei.cognition.planning.prompt_builder",
                                                      build_step_prompt=lambda s, c: ("PROMPT", MENU)),
        "Mei.action.executor": _mod("Mei.action.executor", get_executor=lambda: None),
        "Mei.action.debug": _pkg("Mei.action.debug"),
        "Mei.action.debug.logger": _mod("Mei.action.debug.logger", get_execution_logger=lambda: SimpleNamespace(
            log_execution=lambda **kw: rec.logged.append(kw))),
        "Mei.core.state": _mod("Mei.core.state", get_state_machine=lambda: SimpleNamespace(set_state=lambda s: True),
                               AgentState=SimpleNamespace(EXECUTING="EXECUTING", IDLE="IDLE", ERROR="ERROR")),
        "Mei.cognition.observation": _mod("Mei.cognition.observation", get_observation_builder=lambda: 1 / 0),
        "Mei.memory.graph.stability": _mod("Mei.memory.graph.stability", score_episode=lambda steps: 0.5),
        "Mei.memory.graph.procedural": _mod("Mei.memory.graph.procedural",
                                            update_goal_stats=lambda gid, **kw: rec.stats.append((gid, kw))),
    })
    monkeypatch.setattr(mod, "emit", lambda event, **data: rec.events.append((event.name, data)))
    rec.mod = mod
    return rec


def recorded_plan(tmp_path):
    """decompose_delete.txt run 1, with the Desktop in tmp_path."""
    desktop = tmp_path / "Desktop"; folder = desktop / "mei_gate"; folder.mkdir(parents=True)
    x = folder / "x.txt"; x.write_text("x", encoding="utf-8")
    steps = [
        IntentStep(step_id=1, description="Navigate to User Desktop", expected_output="", domain="system",
                   parameters={"path": str(desktop)}),
        IntentStep(step_id=2, description="Open the mei_gate folder", expected_output="", domain="file",
                   target="mei_gate", parameters={"path": str(folder)}),
        IntentStep(step_id=3, description="Delete the file x.txt", expected_output="", domain="file",
                   target="x.txt", parameters={"path": str(x)}),
        IntentStep(step_id=4, description="Verify deletion of x.txt",
                   expected_output=f"File x.txt does not exist at {x}", domain="file",
                   parameters={"path": str(x)}),
    ]
    calls = [{"action": "change_directory", "parameters": {"path": str(desktop)}},
             {"action": "open_folder", "parameters": {"path": str(folder)}},
             {"action": "delete_path", "parameters": {"path": str(x)}}]
    # What the planner answered for step 4 on Windows, on every attempt.
    again = [{"action": "delete_path", "parameters": {"path": str(x)}}] * 3
    return steps, calls, again, x


def run(mp, steps, calls, ctx=None):
    planner = mp.mod.MicroPlanner()
    planner._llm = FakeLLM(calls)
    planner._executor = ScriptedExecutor()
    ok = planner.execute_sequence(IntentSequence(raw_command="delete x.txt in the mei_gate folder on the Desktop",
                                                 steps=steps), ctx or Ctx())
    return ok, planner


def stored_actions(mp):
    return [p for q, p in mp.conn.calls if "MERGE (a:Action" in q]


def test_the_recorded_delete_plan_succeeds_without_a_fourth_tool_call(mp, tmp_path, capsys):
    steps, calls, again, x = recorded_plan(tmp_path)
    ok, planner = run(mp, steps, calls + again)
    assert ok is True, "every approved delete used to end PLAN_FAILED"
    assert planner._llm.asked == 3, "step 4 is not sent to the planner"
    assert [a for a, _ in planner._executor.ran] == ["change_directory", "open_folder", "delete_path"]
    assert not x.exists()
    assert (f"[MicroPlanner] Step 4 verifies what step 3 already confirmed ('{x}' no longer exists); "
            f"no tool call") in capsys.readouterr().out
    assert all(s.status.name == "COMPLETED" for s in steps)
    assert [name for name, _ in mp.events].count("PLAN_STEP_COMPLETED") == 3
    assert [d["outcome"] for name, d in mp.events if name == "TOOL_CALL_PROPOSED"] == ["executed"] * 3
    assert "PLAN_FAILED" not in [name for name, _ in mp.events]

    # The execution log keeps all 4 steps; step 4 with step 3's evidence.
    (log,) = mp.logged
    assert log["success"] is True and [s["action"] for s in log["step_results"]] == [
        "change_directory", "open_folder", "delete_path", None]
    step3, step4 = log["step_results"][2:]
    assert step4["evidence"] == step3["evidence"] == {
        "level": "verified", "confidence": None, "reason": f"'{x}' no longer exists", "source": "step_check"}
    assert step4["evidence"] is not step3["evidence"]
    assert step4["confirmed_by_previous_step"] == {"state": "gone", "path": str(x)}
    assert step4["step_description"] == "Verify deletion of x.txt" and step4["method_used"] == "none"


def test_memory_stores_the_three_tool_steps_and_the_goal_is_verified(mp, tmp_path, capsys):
    steps, calls, again, x = recorded_plan(tmp_path)
    assert run(mp, steps, calls + again)[0] is True
    assert "[Memory] Sequence has verified evidence: True (steps: ['verified', 'verified', 'verified', " \
           "'verified'])" in capsys.readouterr().out
    actions = stored_actions(mp)
    assert [a["tool_name"] for a in actions] == ["change_directory", "open_folder", "delete_path"]
    assert [a["step_description"] for a in actions] == [s.description for s in steps[:3]]
    (goal,) = [p for q, p in mp.conn.calls if "CREATE (g:Goal" in q]
    assert goal["verified_total_count"] == 1 and goal["verified_success_count"] == 1
    # NEXT_ACTION chains the three stored actions only.
    assert len([q for q, _ in mp.conn.calls if "NEXT_ACTION" in q]) == 2


def test_the_stored_goal_replays_as_tier2(mp, tmp_path, monkeypatch):
    steps, calls, again, x = recorded_plan(tmp_path)
    assert run(mp, steps, calls + again)[0] is True
    # Tier 2 re-plans each stored action (pipeline._actions_to_intent_steps):
    # the stored text, label and the stored call's own parameters.
    pl = _load(monkeypatch, "Mei.core.pipeline", "Mei/core/pipeline.py", {
        "Mei.action.executor": _mod("Mei.action.executor", get_executor=lambda: None),
        "Mei.cognition.intent": _mod("Mei.cognition.intent", get_intent_extractor=lambda: None),
        "Mei.cognition.planning.microplanner": _mod("Mei.cognition.planning.microplanner",
                                                    get_microplanner=lambda: None),
        "Mei.perception": _pkg("Mei.perception"),
        "Mei.perception.System": _pkg("Mei.perception.System"),
        "Mei.perception.System.windows": _mod("Mei.perception.System.windows", WindowManager=object),
        "Mei.memory.graph": _mod("Mei.memory.graph", __path__=[], find_matching_goal=lambda *a, **k: None,
                                 get_procedure=lambda gid: []),
    })
    stored = [{"tool_name": a["tool_name"], "parameters_json": a["params_json"],
               "step_description": a["step_description"], "step_domain": a["step_domain"],
               "step_expected_output": a["step_expected_output"]} for a in stored_actions(mp)]
    replay = pl._actions_to_intent_steps(stored)
    assert [s.description for s in replay] == ["Navigate to User Desktop", "Open the mei_gate folder",
                                               "Delete the file x.txt"]
    x.write_text("x", encoding="utf-8")
    ok, planner = run(mp, replay, list(calls), Ctx(matched_goal_id="g1"))
    assert ok is True and planner._llm.asked == 3 and not x.exists()
    assert mp.stats == [("g1", {"success": True, "duration_ms": 0.0, "verified": True})]


def test_without_a_verified_previous_step_the_planner_is_asked_as_before(mp, tmp_path):
    # The check follows "Open the mei_gate folder", which confirms no state of
    # x.txt: it goes to the planner, which fails as on Windows.
    steps, calls, again, x = recorded_plan(tmp_path)
    x.unlink()
    plan = [steps[0], steps[1], steps[3]]
    ok, planner = run(mp, plan, calls[:2] + again)
    assert ok is False and planner._llm.asked == 5
    assert [name for name, _ in mp.events][-1] == "PLAN_FAILED"


def test_a_check_of_another_path_is_asked_as_before(mp, tmp_path):
    steps, calls, again, x = recorded_plan(tmp_path)
    other = x.parent / "y.txt"
    steps[3] = IntentStep(step_id=4, description="Verify deletion of y.txt", expected_output="", domain="file",
                          parameters={"path": str(other)})
    ok, planner = run(mp, steps, calls + [{"action": "delete_path", "parameters": {"path": str(other)}}] * 3)
    assert ok is False and planner._llm.asked == 6
    assert [a for a, _ in planner._executor.ran] == ["change_directory", "open_folder", "delete_path"] \
        + ["delete_path"], "the duplicate is blocked before it runs"


def test_a_check_after_a_create_of_the_wrong_state_is_asked_as_before(mp, tmp_path):
    steps, calls, again, x = recorded_plan(tmp_path)
    x.unlink()
    steps[2] = IntentStep(step_id=3, description="Create the file x.txt", expected_output="", domain="file",
                          parameters={"path": str(x)})
    calls[2] = {"action": "create_file", "parameters": {"path": str(x)}}
    ok, planner = run(mp, steps, calls + [{"action": "list_files", "parameters": {"path": str(x.parent)}}])
    assert ok is True and planner._llm.asked == 4, "'Verify deletion' after a create goes to the planner"
