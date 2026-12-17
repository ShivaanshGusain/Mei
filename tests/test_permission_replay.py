"""1a.5: after the user says no, the command stops, and memory replays ask too.

- The planner does not retry a declined step or try another route to the
  same effect (e.g. run_shell_command "del ..." after a denied delete_path),
  and a decline does not count against the remembered goal.
- A Tier-1 replay of a stored destructive step is asked about like any
  other call; a stored confirm=true (episodes from before 1a.5) is not
  consent. After a decline there is no healing and no goal-stats penalty.
- Ordinary failures are retried as before.

Runs on any OS: microplanner.py, pipeline.py, evaluator.py and executor.py are
the real code, loaded from their files with stand-ins for the Windows-only
and model-loading modules (as in tests/test_create_split.py). Only the tools'
impls are recorders.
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
from Mei.security import permission as perm

REPO = Path(__file__).resolve().parent.parent
MENU = ["delete_path", "run_shell_command"]


def _pkg(name, path=None):
    m = types.ModuleType(name)
    m.__path__ = [str(path)] if path else []
    return m


def _mod(name, **attrs):
    m = types.ModuleType(name)
    m.__dict__.update(attrs)
    return m


def _load(monkeypatch, name, relpath):
    spec = importlib.util.spec_from_file_location(name, REPO / relpath)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, mod)
    spec.loader.exec_module(mod)
    return mod


class Ctx:
    """Stand-in for ExecutionContext (the real one imports win32)."""
    def __init__(self, **variables):
        self.vars = dict(variables)
        self.current_window = None

    @classmethod
    def empty(cls):
        return cls()

    def get_variable(self, key, default=None):
        return self.vars.get(key, default)

    def set_variable(self, key, value):
        self.vars[key] = value

    def mark_command_start(self):
        pass

    def reset_command_state(self):
        pass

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


@pytest.fixture
def mei(monkeypatch):
    """The real executor, microplanner and pipeline wired together."""
    monkeypatch.setattr(perm, "_confirmer", None)
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)
    monkeypatch.delenv("MEI_CONFIRM_TIMEOUT_S", raising=False)
    stats, events = [], []
    state = SimpleNamespace(set_state=lambda s: True)
    stubs = {
        "Mei.action": _pkg("Mei.action", REPO / "Mei" / "action"),
        "Mei.action.context": _mod("Mei.action.context", ExecutionContext=Ctx),
        "Mei.action.handlers": _mod("Mei.action.handlers", register_all_tools=lambda ex: None),
        "Mei.action.debug": _pkg("Mei.action.debug"),
        "Mei.action.debug.logger": _mod("Mei.action.debug.logger", get_execution_logger=lambda: SimpleNamespace(
            log_execution=lambda **kw: None)),
        "Mei.cognition.observation": _mod("Mei.cognition.observation", get_observation_builder=lambda: 1 / 0),
        "Mei.cognition.planning": _pkg("Mei.cognition.planning"),
        "Mei.cognition.llm.engine": _mod("Mei.cognition.llm.engine", get_llm_engine=lambda role: None),
        "Mei.cognition.planning.prompt_builder": _mod("Mei.cognition.planning.prompt_builder",
                                                      build_step_prompt=lambda step, ctx: ("PROMPT", MENU)),
        "Mei.cognition.intent": _mod("Mei.cognition.intent", get_intent_extractor=lambda: None),
        "Mei.core.state": _mod("Mei.core.state", get_state_machine=lambda: state, AgentState=SimpleNamespace(
            THINKING="THINKING", PLANNING="PLANNING", EXECUTING="EXECUTING", IDLE="IDLE", ERROR="ERROR")),
        "Mei.perception": _pkg("Mei.perception"),
        "Mei.perception.System": _pkg("Mei.perception.System"),
        "Mei.perception.System.windows": _mod("Mei.perception.System.windows", WindowManager=object),
        "Mei.memory.graph": _mod("Mei.memory.graph", __path__=[], find_matching_goal=lambda *a, **k: None,
                                 get_procedure=lambda gid: []),
        "Mei.memory.graph.procedural": _mod("Mei.memory.graph.procedural",
                                            update_goal_stats=lambda gid, **kw: stats.append((gid, kw))),
    }
    for name, module in stubs.items():
        monkeypatch.setitem(sys.modules, name, module)
    for name in ("Mei.action.toolspec", "Mei.action.verification"):
        monkeypatch.delitem(sys.modules, name, raising=False)

    executor_mod = _load(monkeypatch, "Mei.action.executor", "Mei/action/executor.py")
    executor = executor_mod.PlanExecutor.__new__(executor_mod.PlanExecutor)
    executor._tools = {}
    executor.ran = []
    executor.fail_with = None
    for name in MENU:
        def impl(params, context, name=name):
            executor.ran.append((name, dict(params)))
            if executor.fail_with:
                return ActionResult(success=False, error=executor.fail_with, method_used="test")
            if name == "delete_path":   # as delete_path_execute reports it (send2trash)
                Path(params["path"]).unlink()
                return ActionResult(success=True, data={"path": params["path"], "method": "recycle_bin"},
                                    method_used="send2trash")
            return ActionResult(success=True, data={}, method_used="test")
        executor.register(name, impl, "system", schema={})
    monkeypatch.setattr(executor_mod, "_executor_instance", executor)

    _load(monkeypatch, "Mei.cognition.planning.evaluator", "Mei/cognition/planning/evaluator.py")
    mp = _load(monkeypatch, "Mei.cognition.planning.microplanner", "Mei/cognition/planning/microplanner.py")
    pipeline = _load(monkeypatch, "Mei.core.pipeline", "Mei/core/pipeline.py")
    for module in (mp, pipeline):
        monkeypatch.setattr(module, "emit", lambda event, **data: events.append((event.name, data)))
    planner = mp.MicroPlanner()
    planner._commit_to_graph = lambda *a, **k: events.append(("COMMITTED", {}))
    return SimpleNamespace(executor=executor, planner=planner, pipeline=pipeline,
                           stats=stats, events=events)


class Asked:
    def __init__(self, answer, while_open=None):
        self.answer, self.requests, self.while_open = answer, [], while_open

    def __call__(self, request):
        self.requests.append(request)
        if self.while_open:
            self.while_open()
        return self.answer


# Every way the user's side ends without allowing the call: (answer, error_code,
# text in the reason). All of them stop the command and spare the goal's stats.
USER_DECISIONS = [
    (perm.DENIED, "confirmation_denied", "Not done: you declined"),
    (perm.TIMEOUT, "confirmation_timeout", "Not done: no answer within 60 s"),
    (perm.CANCELLED, "confirmation_denied", "Not done: cancelled before you answered"),
    (perm.UNAVAILABLE, "needs_confirmation", "only the TUI can ask"),
    ("stale", "confirmation_stale", "Not done: the target changed while waiting"),
]
DECISION_IDS = [answer for answer, _, _ in USER_DECISIONS]


def answering(answer, target):
    if answer == "stale":   # the file became a folder while the dialog was open; then Allow
        return Asked(perm.APPROVED, while_open=lambda: (target.unlink(), target.mkdir()))
    return Asked(answer)


def delete_step():
    return IntentStep(step_id=1, description="Delete old.txt", expected_output="old.txt is gone",
                      domain="file", target="old.txt")


def plan(mei, calls, ctx):
    mei.planner._llm = FakeLLM(calls)
    return mei.planner.execute_sequence(IntentSequence(raw_command="delete old.txt", steps=[delete_step()]), ctx)


def failed(mei, name):
    return [d for n, d in mei.events if n == name]


# ── the planner ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("answer, code, text", USER_DECISIONS, ids=DECISION_IDS)
def test_planner_stops_after_a_decline(mei, tmp_path, monkeypatch, answer, code, text):
    monkeypatch.setenv("MEI_ENABLE_SHELL", "1")   # so the shell routes would really be open
    target = tmp_path / "old.txt"
    target.write_text("x", encoding="utf-8")
    perm.set_confirmer(answering(answer, target))
    calls = [{"action": "delete_path", "parameters": {"path": str(target)}},
             {"action": "run_shell_command", "parameters": {"command": f"del {target}"}},
             {"action": "run_shell_command", "parameters": {"command": f"rm {target}"}}]
    ok = plan(mei, calls, Ctx(matched_goal_id="g1"))
    assert ok is False
    assert mei.planner._llm.asked == 1, "no second attempt, so no other route after the user said no"
    assert mei.executor.ran == [] and target.exists()
    assert mei.stats == [], "a decline does not count against the remembered goal"
    plan_failed = failed(mei, "PLAN_FAILED")
    assert plan_failed and text in plan_failed[-1]["reason"]
    assert plan_failed[-1]["error"] == plan_failed[-1]["reason"]
    executed = [d for d in failed(mei, "TOOL_CALL_PROPOSED") if d["outcome"] == "executed"]
    assert [d["error_code"] for d in executed] == [code]


def test_planner_stops_when_nobody_can_be_asked(mei, tmp_path):
    # Headless / harness: refused once, honestly, without burning retries.
    target = tmp_path / "old.txt"
    target.write_text("x", encoding="utf-8")
    calls = [{"action": "delete_path", "parameters": {"path": str(target), "confirm": True}}] * 3
    ok = plan(mei, calls, Ctx())
    assert ok is False and mei.planner._llm.asked == 1 and target.exists()
    step_failed = failed(mei, "PLAN_STEP_FAILED")
    assert step_failed and "only the TUI can ask" in step_failed[-1]["error"]
    assert step_failed[-1]["parameters"] == {"path": str(target.resolve())}, "the model's confirm is gone"


def test_planner_still_retries_ordinary_failures(mei, tmp_path, monkeypatch):
    monkeypatch.setenv("MEI_ENABLE_SHELL", "1")
    target = tmp_path / "old.txt"
    target.write_text("x", encoding="utf-8")
    asked = Asked(perm.APPROVED)
    perm.set_confirmer(asked)
    mei.executor.fail_with = "The file is locked"
    calls = [{"action": "delete_path", "parameters": {"path": str(target)}},
             {"action": "run_shell_command", "parameters": {"command": "del x"}},
             {"action": "run_shell_command", "parameters": {"command": "rm x"}}]
    ok = plan(mei, calls, Ctx(matched_goal_id="g1"))
    assert ok is False and mei.planner._llm.asked == 3, "max_retries=2 is unchanged"
    assert len(asked.requests) == 3 and len(mei.executor.ran) == 3
    assert [gid for gid, _ in mei.stats] == ["g1"], "a real failure still counts against the goal"


def test_approved_step_completes_without_confirm_in_the_record(mei, tmp_path):
    target = tmp_path / "old.txt"
    target.write_text("x", encoding="utf-8")
    perm.set_confirmer(Asked(perm.APPROVED))
    ok = plan(mei, [{"action": "delete_path", "parameters": {"path": str(target), "confirm": True}}], Ctx())
    assert ok is True and mei.executor.ran == [("delete_path", {"path": str(target.resolve())})]
    assert not target.exists()
    done = failed(mei, "PLAN_STEP_COMPLETED")
    assert done and done[0]["parameters"] == {"path": str(target.resolve())}, "what memory stores"


# ── Tier-1 replay ────────────────────────────────────────────────────────────

def arm_tier1(mei, monkeypatch, target, heals):
    stored = [{"tool_name": "delete_path",
               "parameters_json": json.dumps({"path": str(target), "confirm": True}),
               "step_description": "Delete old.txt", "step_domain": "file",
               "step_expected_output": "old.txt is gone"}]
    # Tier 1 is opt-in since 1a.6, and memory is used only for a repeat of
    # the stored command: this replay is both.
    candidate = {"id": "g1", "confidence": 0.99, "stability_score": 0.9,
                 "verified_total_count": 3, "verified_reliability": 1.0, "raw_command": "delete old.txt"}
    pl = mei.pipeline
    monkeypatch.setattr(pl, "get_config", lambda: SimpleNamespace(
        kuzu=SimpleNamespace(enable_graph_memory=True, bypass_confidence_threshold=0.8,
                             enable_tier1_replay=True)))
    monkeypatch.setattr(pl, "find_matching_goal", lambda text, threshold, prefer=None: candidate)
    monkeypatch.setattr(pl, "get_procedure", lambda gid: stored)
    monkeypatch.setattr(pl, "get_microplanner", lambda: SimpleNamespace(
        heal_from_failure=lambda **kw: heals.append(kw) or True,
        _commit_to_graph=lambda *a, **k: mei.events.append(("COMMITTED", {}))))


@pytest.mark.parametrize("answer, code, text", USER_DECISIONS, ids=DECISION_IDS)
def test_tier1_replay_is_asked_about_and_not_healed(mei, monkeypatch, tmp_path, capsys, answer, code, text):
    target = tmp_path / "old.txt"
    target.write_text("x", encoding="utf-8")
    heals, asked = [], answering(answer, target)
    perm.set_confirmer(asked)
    arm_tier1(mei, monkeypatch, target, heals)
    assert mei.pipeline.process_user_command("delete old.txt", Ctx()) is False
    replay_log = [l for l in capsys.readouterr().out.splitlines() if l.startswith("[Pipeline] Tier1 step")]
    assert replay_log and "confirm" not in replay_log[0]
    assert mei.executor.ran == [] and target.exists()
    assert len(asked.requests) == 1 and asked.requests[0].params == {"path": str(target.resolve())}, (
        "the stored confirm=true is not consent and is not shown as part of the call")
    assert heals == [] and mei.stats == []
    assert text in failed(mei, "PLAN_FAILED")[-1]["reason"]
    assert not failed(mei, "PLAN_COMPLETED")


def test_tier1_replay_runs_when_approved(mei, monkeypatch, tmp_path):
    target = tmp_path / "old.txt"
    target.write_text("x", encoding="utf-8")
    heals = []
    perm.set_confirmer(Asked(perm.APPROVED))
    arm_tier1(mei, monkeypatch, target, heals)
    assert mei.pipeline.process_user_command("delete old.txt", Ctx()) is True
    assert mei.executor.ran == [("delete_path", {"path": str(target.resolve())})]
    assert not target.exists() and heals == [] and ("COMMITTED", {}) in mei.events


def test_tier1_ordinary_failure_still_heals(mei, monkeypatch, tmp_path):
    target = tmp_path / "old.txt"
    target.write_text("x", encoding="utf-8")
    heals = []
    perm.set_confirmer(Asked(perm.APPROVED))
    mei.executor.fail_with = "The file is locked"
    arm_tier1(mei, monkeypatch, target, heals)
    assert mei.pipeline.process_user_command("delete old.txt", Ctx()) is True   # what heal returned
    assert len(heals) == 1 and heals[0]["failure_reason"] == "The file is locked"
    assert [gid for gid, _ in mei.stats] == ["g1"]


def test_stored_confirm_is_stripped_for_tier2_prompts(mei):
    steps = mei.pipeline._actions_to_intent_steps([
        {"tool_name": "delete_path", "parameters_json": '{"path": "C:/x/old.txt", "confirm": true}'},
        {"tool_name": "write_to_file", "parameters_json": '{"path": "C:/x/a.txt", "confirm": true}'},
    ])
    assert steps[0].parameters == {"path": "C:/x/old.txt"}
    assert steps[1].parameters == {"path": "C:/x/a.txt", "confirm": True}, "other tools are untouched"
