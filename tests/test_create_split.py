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
    # Other domains keep their single anchor.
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
        "Mei.memory.graph": _mod("Mei.memory.graph", __path__=[], find_matching_goal=lambda *a: None,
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
                "obs_success": True, "step_index": i}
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
