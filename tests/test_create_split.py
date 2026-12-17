"""1a.8: create_file_or_folder split into create_folder / create_file.

Runs on any OS. Modules whose packages pull in Windows-only code
(prompt_builder, pipeline) are loaded from their files with stand-in packages,
as in tests/test_verification.py; everything they compute is the real code.
"""
import ast
import importlib.util
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from Mei.core.task import IntentStep

REPO = Path(__file__).resolve().parent.parent
LEGACY = "create_file_or_folder"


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
    def __init__(self, **variables):
        self.vars = dict(variables)
        self.current_window = None
        self.history = []

    def get_variable(self, key, default=None):
        return self.vars.get(key, default)

    def set_variable(self, key, value):
        self.vars[key] = value
        self.history.append((key, value))

    def mark_command_start(self):
        pass

    def reset_command_state(self):
        pass

    def elapsed_time_ms(self):
        return 0.0


@pytest.fixture
def pb(monkeypatch, tmp_path):
    guard = SimpleNamespace(rules=SimpleNamespace(allowed_write_roots=[tmp_path / "Projects"]))
    return _load(monkeypatch, "Mei.cognition.planning.prompt_builder", "Mei/cognition/planning/prompt_builder.py", {
        "Mei.cognition.planning": _pkg("Mei.cognition.planning"),
        "Mei.action": _pkg("Mei.action"),
        "Mei.action.context": _mod("Mei.action.context", ExecutionContext=object),
        "Mei.memory.graph.preference": _mod("Mei.memory.graph.preference", get_preferences_for_prompt=lambda: ""),
        "Mei.security.guardrails_manager": _mod("Mei.security.guardrails_manager", get_guardrails=lambda: guard),
    })


def folder_step(**kw):
    base = dict(step_id=2, description="Create a new folder named mei_harness_ab6a6de0",
                expected_output="Folder mei_harness_ab6a6de0 is created on the Desktop", domain="file",
                target="mei_harness_ab6a6de0", parameters={"path": "C:/Users/Asus/Desktop/mei_harness_ab6a6de0"})
    base.update(kw)
    return IntentStep(**base)


# ── planner menu and prompt ──────────────────────────────────────────────────

def test_planner_never_offers_the_legacy_tool(pb):
    for table in (pb.TOOL_REGISTRY, pb.TOOL_DETAIL, pb.DOMAIN_ANCHOR):
        assert LEGACY not in table
    assert LEGACY not in {t for v in pb.DOMAIN_ANCHOR.values() for t in (v if isinstance(v, tuple) else (v,))}
    assert {"create_folder", "create_file"} <= set(pb.TOOL_REGISTRY)
    assert set(pb.TOOL_DETAIL) == set(pb.TOOL_REGISTRY)
    assert pb.DOMAIN_ANCHOR["file"] == ("create_folder", "create_file")
    assert not any("is_dir" in v for v in pb.TOOL_DETAIL.values())
    assert not any("is_dir" in v for v in pb.TOOL_REGISTRY.values())
    # Embeddings ignore negation: each description names only its own type.
    assert "folder" not in pb.TOOL_REGISTRY["create_file"].lower()
    assert "file" not in pb.TOOL_REGISTRY["create_folder"].lower()


def test_create_rules_name_the_split_tools(pb, monkeypatch):
    monkeypatch.setenv("MEI_TOOL_GRAMMAR", "per_tool")
    monkeypatch.setattr(pb, "_retrieve_tools", lambda desc, domain, top_k=5: ["create_folder", "create_file"])
    prompt, tools = pb.build_step_prompt(folder_step(), Ctx())
    assert tools == ["create_folder", "create_file"]
    assert LEGACY not in prompt and "is_dir" not in prompt
    assert "use create_folder" in prompt and "use create_file" in prompt
    assert "\n3. If none of the AVAILABLE ACTIONS" in prompt and "\n4. " not in prompt
    assert "create_folder(path: str)" in prompt and "create_file(path: str, content?: str)" in prompt


def test_env_example_is_folder_shaped_for_folder_steps(pb):
    def example(step):
        lines = [l for l in pb._get_env_state(step, Ctx()).splitlines() if "EXAMPLE:" in l]
        assert lines, "no EXAMPLE line"
        return lines[0].strip()
    assert example(folder_step()).endswith("new_folder") and "Desktop" in example(folder_step())
    file_step = folder_step(description="Create a new file named notes.txt", expected_output="notes.txt exists",
                            target="notes.txt", parameters={})
    assert example(file_step).endswith("modulo.py") and "Projects" in example(file_step)
    navigate = folder_step(description="Navigate to the User Desktop directory",
                           expected_output="Desktop directory is reached", target=None, parameters={})
    assert example(navigate).endswith("modulo.py"), "only an actual folder request changes the example"


def test_retrieve_fallback_puts_the_requested_create_tool_first(pb, monkeypatch):
    monkeypatch.setattr(pb, "_embed_tools", lambda: None)
    monkeypatch.setattr(pb, "_tool_embeddings", {})
    assert pb._retrieve_tools("Create a new folder named x", "file") == ["create_folder", "create_file"]
    assert pb._retrieve_tools("Create a new file named x.txt", "file") == ["create_file", "create_folder"]
    assert pb._retrieve_tools("Navigate to the User Desktop directory", "file") == ["create_folder", "create_file"]
    assert pb._retrieve_tools("Open Notepad", "app") == ["launch_app"]
    assert pb._retrieve_tools("Do something", "nonexistent") == ["wait"]


def test_retrieve_ranked_anchors_the_requested_create_tool(pb, monkeypatch):
    monkeypatch.setattr(pb, "_embed_tools", lambda: None)
    monkeypatch.setattr(pb, "_tool_embeddings", {"stand-in": [1.0]})
    scores = {"create_file": 0.9, "list_files": 0.8, "create_folder": 0.3, "click": 0.1}
    monkeypatch.setattr(pb, "retrieval_scores", lambda desc, use_examples=True: scores)
    assert pb._retrieve_tools("Create a new folder named x", "file", top_k=3) == ["create_folder", "create_file", "list_files"]
    # No type word in the step: the better-scoring create tool is anchored.
    assert pb._retrieve_tools("Create notes on the Desktop", "file", top_k=3) == ["create_file", "list_files", "create_folder"]
    # Other domains keep their single anchor (system's is the shell, which is
    # off unless MEI_ENABLE_SHELL=1 since 1a.2; tests/test_retrieve_tools_policy.py).
    monkeypatch.setenv("MEI_ENABLE_SHELL", "1")
    assert pb._retrieve_tools("Create a new folder named x", "system", top_k=3)[0] == "run_shell_command"


# ── registration (AST: the handler package imports Windows-only modules) ────

def _registrations():
    src = (REPO / "Mei" / "action" / "handlers" / "system" / "__init__.py").read_text(encoding="utf-8")
    out = {}
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "register":
            kw = {k.arg: k.value for k in node.keywords}
            name = kw["name"].value
            assert name not in out, f"{name} registered twice"
            out[name] = {k: getattr(v, "id", None) for k, v in kw.items() if k in ("impl", "schema", "validate_fn")}
    return out


def test_legacy_alias_still_registered_and_split_tools_registered():
    regs = _registrations()
    assert regs[LEGACY] == {"impl": "create_execute", "schema": "CREATE_SCHEMA", "validate_fn": "create_validate"}
    assert regs["create_folder"] == {"impl": "create_folder_execute", "schema": "CREATE_FOLDER_SCHEMA",
                                     "validate_fn": "create_folder_validate"}
    assert regs["create_file"] == {"impl": "create_file_execute", "schema": "CREATE_FILE_SCHEMA",
                                   "validate_fn": "create_file_validate"}


def test_every_file_tool_on_the_menu_is_registered(pb):
    # The executor silently drops TOOL_REGISTRY entries with no registration.
    regs = _registrations()
    for name in ("create_folder", "create_file", "write_to_file", "list_files", "delete_path"):
        assert name in pb.TOOL_REGISTRY and name in regs


# ── memory: stability weight, Tier-2 hints, exporter ─────────────────────────

def test_split_tools_score_like_the_legacy_tool():
    spec = importlib.util.spec_from_file_location("mei_graph_stability", REPO / "Mei" / "memory" / "graph" / "stability.py")
    st = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(st)
    assert st.TOOL_STABILITY["create_folder"] == st.TOOL_STABILITY["create_file"] == st.TOOL_STABILITY[LEGACY] == 0.9
    # Same score as the legacy tool, above the default an unknown tool gets.
    params = {"path": "C:/Users/Asus/Desktop/mei_x"}
    legacy = st.score_step(LEGACY, params)
    assert st.score_step("create_folder", params) == st.score_step("create_file", params) == legacy
    assert legacy > st.score_step("not_a_tool", params)


@pytest.fixture
def evaluator(monkeypatch):
    return _load(monkeypatch, "Mei.cognition.planning.evaluator", "Mei/cognition/planning/evaluator.py", {
        "Mei.cognition.planning": _pkg("Mei.cognition.planning"),
        "Mei.action": _pkg("Mei.action"),
        "Mei.action.context": _mod("Mei.action.context", ExecutionContext=object),
    })


@pytest.fixture
def pipeline(monkeypatch, evaluator):
    mod = _load(monkeypatch, "Mei.core.pipeline", "Mei/core/pipeline.py", {
        "Mei.action.executor": _mod("Mei.action.executor", get_executor=lambda: None),
        "Mei.cognition.intent": _mod("Mei.cognition.intent", get_intent_extractor=lambda: None),
        "Mei.cognition.planning.microplanner": _mod("Mei.cognition.planning.microplanner", get_microplanner=lambda: None),
        "Mei.perception": _pkg("Mei.perception"),
        "Mei.perception.System": _pkg("Mei.perception.System"),
        "Mei.perception.System.windows": _mod("Mei.perception.System.windows", WindowManager=object),
        "Mei.memory.graph": _mod("Mei.memory.graph", __path__=[], find_matching_goal=lambda *a, **k: None,
                                 get_procedure=lambda gid: []),
    })
    mod.events = []
    monkeypatch.setattr(mod, "emit", lambda event, **data: mod.events.append((event.name, data)))
    monkeypatch.setattr(mod, "get_state_machine", lambda: SimpleNamespace(set_state=lambda s: True))
    return mod


def test_tier2_hints_drop_the_stored_is_dir(pipeline):
    steps = pipeline._actions_to_intent_steps([
        {"tool_name": LEGACY, "parameters_json": json.dumps({"path": "C:/x", "is_dir": False}),
         "step_description": "Create a new folder named x", "step_domain": "file"},
        {"tool_name": "write_to_file", "parameters_json": json.dumps({"path": "C:/x/a.txt", "is_dir": False}),
         "step_description": "Write hi to a.txt", "step_domain": "file"},
        {"tool_name": LEGACY, "parameters_json": "[1, 2]"},
        {"tool_name": LEGACY, "parameters_json": "not json"},
    ])
    assert steps[0].parameters == {"path": "C:/x"}, "the model's stored guess must not reach the planner"
    assert steps[0].description == "Create a new folder named x"
    assert steps[1].parameters == {"path": "C:/x/a.txt", "is_dir": False}, "other tools are untouched"
    assert steps[2].parameters == [1, 2] and steps[3].parameters == {}


def test_exporter_skips_goals_that_use_the_retired_tool(monkeypatch, tmp_path, capsys):
    def row(aid, tool, params, desc, i):
        return {"action_id": aid, "tool_name": tool, "parameters_json": json.dumps(params),
                "step_description": desc, "step_domain": "file", "step_expected_output": "",
                "obs_success": True, "step_index": i,
                "result_data_json": json.dumps({"_evidence": {"level": "verified"}})}  # passes the 1a.6c gate
    chains = {
        "g_old": [row("a1", LEGACY, {"path": "C:/x", "is_dir": False}, "Create a new folder named x", 0),
                  row("a2", "list_files", {"path": "C:/x"}, "List the folder x", 1)],
        "g_new": [row("b1", "create_folder", {"path": "C:/y"}, "Create a new folder named y", 0),
                  row("b2", "list_files", {"path": "C:/y"}, "List the folder y", 1)],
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
    examples = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert [e["metadata"]["goal_id"] for e in examples] == ["g_new", "g_new"]
    assert all(LEGACY not in e["messages"][1]["content"] for e in examples)
    assert "Goals skipped (retired tool): 1" in capsys.readouterr().out


def test_exporter_rule_text_matches_the_live_rule():
    src = (REPO / "Mei" / "tools" / "export_training_data.py").read_text(encoding="utf-8")
    assert "2. To create a folder or directory, use create_folder. To create a file, use create_file." in src
    assert LEGACY + " with" not in src


# ── 1a.8b: the evaluator's create check ──────────────────────────────────────

from Mei.core.config import ActionResult  # noqa: E402
from Mei.core.task import IntentSequence  # noqa: E402


def created(path, **extra):
    return ActionResult(success=True, data={"path": str(path), **extra}, method_used="filesystem")


def ns_step(description, domain="file", expected_output="", target=None, parameters=None):
    return SimpleNamespace(description=description, expected_output=expected_output, domain=domain,
                           target=target, parameters=parameters or {})


def test_evaluator_create_check(evaluator, tmp_path):
    empty_file = tmp_path / "x"; empty_file.write_text("", encoding="utf-8")
    folder = tmp_path / "d"; folder.mkdir()
    folder_step_ = ns_step("Create a new folder named x")
    # The F5 false success: a 0-byte file passed a "create a folder" step.
    ok, why = evaluator.verify_step(folder_step_, created(empty_file, type="file"), None, action=LEGACY)
    assert ok is False and "asks for a folder" in why and str(empty_file) in why
    assert evaluator.verify_step(folder_step_, created(empty_file), None)[0] is True, "action=None: checks as before"
    assert evaluator.verify_step(folder_step_, created(folder), None, action="create_folder") == (
        True, f"'{folder}' is a folder")
    assert evaluator.verify_step(folder_step_, created(folder), None, action=LEGACY)[0] is True
    # No type in the step text: the tool's own type is expected; the legacy alias has none.
    unclear = ns_step("Create mei_x on the Desktop")
    assert evaluator.verify_step(unclear, created(folder), None, action="create_file")[0] is False
    assert evaluator.verify_step(unclear, created(folder), None, action="create_folder")[0] is True
    assert evaluator.verify_step(unclear, created(empty_file), None, action=LEGACY)[0] is True
    assert evaluator.verify_step(unclear, created(folder), None, action=LEGACY)[0] is True
    # Keyed on the tool, not the domain: a create step labelled 'system' is checked too.
    system_step = ns_step("Create a new folder named x", domain="system")
    assert evaluator.verify_step(system_step, created(empty_file), None, action="create_folder")[0] is False
    ok, why = evaluator.verify_step(folder_step_, created(tmp_path / "missing"), None, action="create_folder")
    assert ok is False and "does not exist" in why
    ok, why = evaluator.verify_step(ns_step("Create a new folder named x"), ActionResult(success=True, data={}),
                                    None, action="create_folder")
    assert ok is False and "no path" in why
    assert evaluator.verify_step(folder_step_, ActionResult(success=False, error="boom"), None,
                                 action="create_folder") == (False, "boom")
    # Non-create tools keep the domain checks.
    assert evaluator.verify_step(folder_step_, created(empty_file), None, action="write_to_file")[0] is True


# ── 1a.8b: the pre-execution gate (microplanner and Tier-1 replay) ───────────

class FakeExecutor:
    """Records what would have touched the disk, and does it in tmp_path."""
    def __init__(self):
        self.ran = []

    def get_tool(self, name):
        return SimpleNamespace(schema={})

    def execute_single_action(self, action, params, context=None):
        self.ran.append((action, dict(params)))
        p = Path(params["path"])
        if action == "create_folder" or (action == LEGACY and params.get("is_dir") is True):
            p.mkdir()
        else:
            p.write_text("", encoding="utf-8")
        return ActionResult(success=True, data={"path": str(p)}, method_used="filesystem")


class FakeLLM:
    last_tool_call_mode = "per_tool"
    last_tool_call_error = None

    def __init__(self, calls):
        self.calls = list(calls)

    def chat_tool_call(self, **kw):
        return self.calls.pop(0)


@pytest.fixture
def microplanner(monkeypatch, evaluator):
    mod = _load(monkeypatch, "Mei.cognition.planning.microplanner", "Mei/cognition/planning/microplanner.py", {
        "Mei.cognition.llm.engine": _mod("Mei.cognition.llm.engine", get_llm_engine=lambda role: None),
        "Mei.cognition.planning.prompt_builder": _mod("Mei.cognition.planning.prompt_builder",
                                                      build_step_prompt=lambda s, c: ("PROMPT", ["create_folder", "create_file"])),
        "Mei.action.executor": _mod("Mei.action.executor", get_executor=lambda: None),
        "Mei.core.state": _mod("Mei.core.state", get_state_machine=lambda: SimpleNamespace(set_state=lambda s: True),
                               AgentState=SimpleNamespace(EXECUTING="EXECUTING", IDLE="IDLE", ERROR="ERROR")),
        "Mei.cognition.observation": _mod("Mei.cognition.observation", get_observation_builder=lambda: 1 / 0),
        "Mei.memory.graph": _pkg("Mei.memory.graph"),
    })
    mod.events = []
    monkeypatch.setattr(mod, "emit", lambda event, **data: mod.events.append((event.name, data)))
    return mod


def _run_planner(mod, tmp_path, calls, step=None):
    planner = mod.MicroPlanner()
    planner._llm, planner._executor = FakeLLM(calls), FakeExecutor()
    step = step or IntentStep(step_id=1, description="Create a new folder named mei_x",
                              expected_output="Folder mei_x is created on the Desktop", domain="file", target="mei_x")
    ctx = Ctx()
    ok = planner.execute_sequence(IntentSequence(raw_command="Create a folder named mei_x", steps=[step]), ctx)
    outcomes = [d["outcome"] for name, d in mod.events if name == "TOOL_CALL_PROPOSED"]
    return ok, planner._executor, ctx, outcomes


def test_microplanner_blocks_a_wrong_type_create_before_it_runs(microplanner, tmp_path):
    target = tmp_path / "mei_x"
    call = lambda action: {"action": action, "parameters": {"path": str(target)}}
    ok, executor, ctx, outcomes = _run_planner(microplanner, tmp_path, [call("create_file"), call("create_folder")])
    assert ok is True
    assert executor.ran == [("create_folder", {"path": str(target)})], "create_file must never reach the executor"
    assert target.is_dir()
    assert outcomes == ["blocked_type_mismatch", "executed"], "the blocked first pick is still reported"
    errors = [v for k, v in ctx.history if k == "last_step_error" and v]
    assert errors and errors[0].startswith("BLOCKED: this step asks for a folder") and "Use create_folder" in errors[0]


def test_microplanner_fails_visibly_when_the_model_insists(microplanner, tmp_path):
    target = tmp_path / "mei_x"
    calls = [{"action": "create_file", "parameters": {"path": str(target)}}] * 3
    ok, executor, ctx, outcomes = _run_planner(microplanner, tmp_path, calls)
    assert ok is False and executor.ran == [] and not target.exists()
    assert outcomes == ["blocked_type_mismatch"] * 3
    failed = [d for name, d in microplanner.events if name == "PLAN_STEP_FAILED"]
    assert failed and failed[0]["error"].startswith("BLOCKED: this step asks for a folder")


def test_microplanner_does_not_block_create_file_on_a_folder_location(microplanner, tmp_path):
    # "in the Projects folder" says where, not what: create_file runs first time
    # and verifies; nothing pushes the planner to a folder named notes.txt.
    target = tmp_path / "notes.txt"
    step = IntentStep(step_id=1, description="Create notes.txt in the Projects folder",
                      expected_output="notes.txt exists in the Projects directory", domain="file", target="notes.txt")
    ok, executor, ctx, outcomes = _run_planner(
        microplanner, tmp_path, [{"action": "create_file", "parameters": {"path": str(target)}}], step=step)
    assert ok is True and outcomes == ["executed"]
    assert executor.ran == [("create_file", {"path": str(target)})] and target.is_file()


def test_folder_location_does_not_anchor_create_folder_or_shape_the_example(pb, monkeypatch):
    monkeypatch.setattr(pb, "_embed_tools", lambda: None)
    monkeypatch.setattr(pb, "_tool_embeddings", {"stand-in": [1.0]})
    scores = {"create_file": 0.9, "list_files": 0.8, "create_folder": 0.3, "click": 0.1}
    monkeypatch.setattr(pb, "retrieval_scores", lambda desc, use_examples=True: scores)
    desc = "Create notes.txt in the Projects folder"
    assert pb._retrieve_tools(desc, "file", top_k=3) == ["create_file", "list_files", "create_folder"]
    step = folder_step(description=desc, expected_output="notes.txt is created in the Projects folder",
                       target="notes.txt", parameters={})
    lines = [l for l in pb._get_env_state(step, Ctx()).splitlines() if "EXAMPLE:" in l]
    assert lines and lines[0].strip().endswith("modulo.py")


def _arm_tier1(pipeline, monkeypatch, actions, executor, planner):
    # Tier 1 is opt-in since 1a.6, and memory is used only for a repeat of the
    # stored command: these replays are both.
    candidate = {"id": "g1", "confidence": 0.99, "stability_score": 0.9,
                 "verified_total_count": 3, "verified_reliability": 1.0,
                 "raw_command": "Create a folder named mei_x on the Desktop"}
    monkeypatch.setattr(pipeline, "get_config", lambda: SimpleNamespace(
        kuzu=SimpleNamespace(enable_graph_memory=True, bypass_confidence_threshold=0.8,
                             enable_tier1_replay=True)))
    monkeypatch.setattr(pipeline, "find_matching_goal", lambda text, threshold, prefer=None: candidate)
    monkeypatch.setattr(pipeline, "get_procedure", lambda gid: actions)
    monkeypatch.setattr(pipeline, "get_executor", lambda: executor)
    monkeypatch.setattr(pipeline, "get_microplanner", lambda: planner)
    monkeypatch.setattr(pipeline, "get_intent_extractor", lambda: None)


def _stored_create(target, is_dir):
    return [{"tool_name": LEGACY, "parameters_json": json.dumps({"path": str(target), "is_dir": is_dir}),
             "step_description": "Create a new folder named mei_x", "step_domain": "file",
             "step_expected_output": "Folder mei_x is created on the Desktop"}]


def test_tier1_refuses_a_stored_create_that_contradicts_its_step(pipeline, monkeypatch, tmp_path):
    target = tmp_path / "mei_x"
    executor, healed, stats = FakeExecutor(), {}, []
    planner = SimpleNamespace(heal_from_failure=lambda **kw: healed.update(kw) or "healed")
    monkeypatch.setitem(sys.modules, "Mei.memory.graph.procedural",
                        _mod("Mei.memory.graph.procedural", update_goal_stats=lambda gid, **kw: stats.append((gid, kw))))
    _arm_tier1(pipeline, monkeypatch, _stored_create(target, False), executor, planner)
    assert pipeline._do_process_user_command("Create a folder named mei_x on the Desktop", Ctx()) == "healed"
    assert executor.ran == [] and not target.exists(), "the stored is_dir:false call must not write a file"
    assert healed["failure_reason"].startswith("BLOCKED: this step asks for a folder")
    assert healed["remaining_intent_steps"][0].parameters == {"path": str(target)}, "heal sees no stored is_dir"
    assert stats and stats[0][0] == "g1" and stats[0][1]["success"] is False
    assert any(name == "PLAN_STEP_FAILED" for name, _ in pipeline.events)


def test_tier1_replays_a_consistent_legacy_create(pipeline, monkeypatch, tmp_path):
    target = tmp_path / "mei_x"
    executor, committed = FakeExecutor(), []
    planner = SimpleNamespace(heal_from_failure=lambda **kw: pytest.fail(f"unexpected heal: {kw['failure_reason']}"),
                              _commit_to_graph=lambda *a: committed.append(a))
    _arm_tier1(pipeline, monkeypatch, _stored_create(target, True), executor, planner)
    assert pipeline._do_process_user_command("Create a folder named mei_x on the Desktop", Ctx()) is True
    assert executor.ran == [(LEGACY, {"path": str(target), "is_dir": True})] and target.is_dir()
    assert committed, "a verified replay is committed"


def test_microplanner_checks_the_created_type_after_the_gate(microplanner, tmp_path):
    # The gate only sees the call; a handler that reports success but leaves
    # the wrong type on disk is caught by verify_step(..., action=...).
    class FileMakingExecutor(FakeExecutor):
        def execute_single_action(self, action, params, context=None):
            return super().execute_single_action("create_file", params, context)
    target = tmp_path / "mei_x"
    planner = microplanner.MicroPlanner()
    planner._llm = FakeLLM([{"action": "create_folder", "parameters": {"path": str(target)}}] * 3)
    planner._executor = FileMakingExecutor()
    step = IntentStep(step_id=1, description="Create a new folder named mei_x", expected_output="", domain="file")
    ok = planner.execute_sequence(IntentSequence(raw_command="x", steps=[step]), Ctx())
    assert ok is False and target.is_file()
    executed = [d for name, d in microplanner.events if name == "TOOL_CALL_PROPOSED" and d["outcome"] == "executed"]
    assert len(executed) == 1 and executed[0]["result_success"] is True and executed[0]["verify_ok"] is False


def test_tier1_checks_the_created_type_after_the_gate(pipeline, monkeypatch, tmp_path):
    class FileMakingExecutor(FakeExecutor):
        def execute_single_action(self, action, params, context=None):
            return super().execute_single_action("create_file", params, context)
    target = tmp_path / "mei_x"
    healed = {}
    planner = SimpleNamespace(heal_from_failure=lambda **kw: healed.update(kw) or "healed",
                              _commit_to_graph=lambda *a: pytest.fail("a wrong-type replay must not be committed"))
    monkeypatch.setitem(sys.modules, "Mei.memory.graph.procedural",
                        _mod("Mei.memory.graph.procedural", update_goal_stats=lambda gid, **kw: None))
    _arm_tier1(pipeline, monkeypatch, _stored_create(target, True), FileMakingExecutor(), planner)
    assert pipeline._do_process_user_command("Create a folder named mei_x on the Desktop", Ctx()) == "healed"
    assert "asks for a folder" in healed["failure_reason"]
