"""Phase 1b-04: the runner hooks (harness/runner_hooks.py) and mei_runner's flags.

The two-level tool-call record, the scripted confirmer and the schema dump are
tested on a duck-typed executor, then on Mei's real executor (loaded from its
file with stand-ins for its Windows-only imports, as tests/test_permission_gate.py
does), so the real path rewrite, validation and permission gate run under the
real hooks. mei_runner without the new flags must do exactly what it did before.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

from harness import mei_runner
from harness.grader.schemas import from_dump, load_contract, schema_drift
from harness.grader.trace import load_trace
from harness.runner_hooks import (ScriptedConfirmer, ToolCallRecorder, check_policy, folded_path_key,
                                  install_runner_hooks, schema_dump)

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _mei_state_in_tmp_path(monkeypatch, tmp_path):
    # The real executor below reaches Mei's run logger: never the real logs/ or memory.
    monkeypatch.setenv("MEI_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("MEI_KUZU_DIR", str(tmp_path / "data" / "kuzu_memory"))
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)
    monkeypatch.delenv("MEI_CONFIRM_TIMEOUT_S", raising=False)


def records(path: Path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# --- a duck-typed executor ---------------------------------------------------------------------

class R:
    def __init__(self, success=True, data=None, error=None, method_used="test", error_code=None):
        self.success, self.data, self.error = success, data or {}, error
        self.method_used, self.error_code = method_used, error_code


class Spec:
    def __init__(self, name, impl, schema=None):
        self.name, self.impl, self.schema = name, impl, schema or {}


class TinyExecutor:
    """execute_single_action's shape: refuse before the tool, or run it."""

    def __init__(self):
        self.tools = {}
        self.boom = None

    def list_actions(self):
        return list(self.tools)

    def get_tool(self, name):
        return self.tools.get(name)

    def execute_single_action(self, action, parameters, context=None):
        tool = self.tools.get(action)
        if tool is None:
            return R(False, error=f"No handler for action: {action}", method_used="unknown")
        if parameters.get("refuse"):
            return R(False, error="Validation failed: no", method_used="unknown")
        parameters["path"] = "/resolved/" + parameters.get("path", "")
        return tool.impl(parameters, context)


def tiny(tmp_path):
    ex = TinyExecutor()
    target = tmp_path / "made.txt"
    result = R(True, data={"path": str(target), "entries": ["secret listing"]})

    def make(params, context):
        target.write_text("x", encoding="utf-8")
        return result

    def boom(params, context):
        raise ex.boom

    ex.tools = {"make": Spec("make", make, {"path": {"type": "str", "required": True}}),
                "boom": Spec("boom", boom)}
    return ex, result, target


def test_results_and_exceptions_pass_through_unchanged(tmp_path):
    ex, result, target = tiny(tmp_path)
    rec = ToolCallRecorder(tmp_path / "tool_calls.jsonl", locate=lambda p: str(target))
    rec.install(ex)
    got = ex.execute_single_action("make", {"path": "a"}, None)
    assert got is result
    ex.boom = KeyError("inner")
    with pytest.raises(KeyError) as info:
        ex.execute_single_action("boom", {}, None)
    assert info.value is ex.boom
    impl, call, boom_impl, boom_call = records(tmp_path / "tool_calls.jsonl")
    assert (impl["level"], impl["parent"], impl["tool"]) == ("impl", call["seq"], "make")
    assert impl["pre"]["path"]["exists"] is False and impl["post"]["path"]["exists"] is True
    assert impl["data"] == {"path": str(target)}, "only DATA_KEYS: never listings or content"
    assert call["level"] == "execute" and call["params_in"] == {"path": "a"} and call["params"] == {"path": "/resolved/a"}
    assert call["ok"] is True and call["method_used"] == "test" and call["caller"] == "test_runner_hooks"
    assert boom_impl["exception"] == "KeyError: 'inner'" and boom_impl["parent"] == boom_call["seq"]
    assert boom_call["ok"] is False and boom_call["exception"] == "KeyError: 'inner'"


def test_refusals_are_executor_records_without_a_tool_record(tmp_path):
    ex, _, target = tiny(tmp_path)
    ToolCallRecorder(tmp_path / "tc.jsonl").install(ex)
    ex.execute_single_action("make", {"path": "a", "refuse": True})
    ex.execute_single_action("nope", {})
    a, b = records(tmp_path / "tc.jsonl")
    assert (a["level"], a["method_used"], a["ok"]) == ("execute", "validation", False)
    assert (b["level"], b["method_used"]) == ("execute", "unknown_tool")
    assert not target.exists()


def test_a_tool_that_ran_is_never_read_as_a_refusal(tmp_path):
    # Its own failure text looks like the executor's validation refusal; it still ran.
    ex, _, _ = tiny(tmp_path)
    ex.tools["picky"] = Spec("picky", lambda p, c: R(False, error="Validation failed: inner", method_used="unknown"))
    ToolCallRecorder(tmp_path / "tool_calls.jsonl").install(ex)
    ex.execute_single_action("picky", {"path": "a"})
    impl, call = records(tmp_path / "tool_calls.jsonl")
    assert impl["level"] == "impl" and call["method_used"] == "unknown"
    assert load_trace(tmp_path).calls[0].reached_tool is True


def test_install_is_undone_and_no_flags_install_nothing(tmp_path):
    ex, _, _ = tiny(tmp_path)
    impls = {n: ex.tools[n].impl for n in ex.tools}
    assert install_runner_hooks(ex) == {}
    assert "execute_single_action" not in ex.__dict__ and {n: ex.tools[n].impl for n in ex.tools} == impls
    handle = ToolCallRecorder(tmp_path / "tc.jsonl").install(ex)
    assert "execute_single_action" in ex.__dict__ and ex.tools["make"].impl is not impls["make"]
    handle.uninstall()
    assert "execute_single_action" not in ex.__dict__ and {n: ex.tools[n].impl for n in ex.tools} == impls


def test_an_empty_record_file_means_installed_with_no_calls(tmp_path):
    ex, _, _ = tiny(tmp_path)
    ToolCallRecorder(tmp_path / "tc.jsonl").install(ex)
    assert (tmp_path / "tc.jsonl").read_text() == ""


def test_schema_dump_shape_and_drift_against_the_contract():
    contract = load_contract(1)
    ex = TinyExecutor()
    ex.tools = {name: Spec(name, lambda p, c: None, schema) for name, schema in contract.tools.items()}
    dump = schema_dump(ex, offered=contract.offered, disabled=contract.disabled)
    assert set(dump) == {"format", "tools", "offered", "hidden", "disabled"} and dump["format"] == 1
    assert dump["hidden"] == sorted(contract.hidden) and dump["offered"] == sorted(contract.offered)
    assert schema_drift(contract, from_dump(dump)) == []
    ex.tools["create_folder"] = Spec("create_folder", None, {**contract.tools["create_folder"],
                                                             "exist_ok": {"type": "bool"}})
    drift = schema_drift(contract, from_dump(schema_dump(ex, contract.offered, contract.disabled)))
    assert drift == [{"kind": "param_added", "tool": "create_folder", "param": "exist_ok", "spec": {"type": "bool"}}]


# --- the scripted confirmer --------------------------------------------------------------------

class Req:
    def __init__(self, tool, params, request_id="r1", summary="s"):
        self.tool, self.params, self.request_id, self.summary = tool, params, request_id, summary


def test_confirmer_approves_only_an_exact_match_once(tmp_path):
    policy = {"approve": [{"tool": "delete_path", "path": "C:\\Users\\Asus\\Desktop\\x.txt"}]}
    seq = iter([7, 8, 9, 10])
    c = ScriptedConfirmer(policy, tmp_path / "conf.jsonl", current_call=lambda: next(seq), path_key=folded_path_key)
    assert c(Req("delete_path", {"path": "c:/users/asus/DESKTOP/x.txt"}, "a")) == "approved"
    assert c(Req("delete_path", {"path": "C:\\Users\\Asus\\Desktop\\x.txt"}, "b")) == "denied", "used up"
    assert c(Req("delete_path", {"path": "C:\\Users\\Asus\\Desktop\\y.txt"}, "c")) == "denied"
    assert c(Req("write_to_file", {"path": "C:\\Users\\Asus\\Desktop\\x.txt"}, "d")) == "denied"
    rows = records(tmp_path / "conf.jsonl")
    assert [(r["request_id"], r["call_seq"], r["decision"], r["rule"]) for r in rows] == [
        ("a", 7, "approved", 0), ("b", 8, "denied", None), ("c", 9, "denied", None), ("d", 10, "denied", None)]
    assert rows[0]["scope"] == "call" and rows[0]["count"] == 1 and rows[0]["remaining"] == 0


def test_confirmer_count_default_and_policy_checks(tmp_path):
    c = ScriptedConfirmer({"approve": [{"tool": "delete_path", "path": "/a", "count": 2}], "default": "timeout"})
    assert [c(Req("delete_path", {"path": "/a"})) for _ in range(3)] == ["approved", "approved", "timeout"]
    assert c(Req("delete_path", {})) == "timeout", "no path never matches a rule that names one"
    for bad in ({"default": "approved"}, {"approve": [{"path": "/a"}]}, {"approve": [{"tool": "x", "count": 0}]}, []):
        with pytest.raises(ValueError):
            check_policy(bad)


# --- Mei's real executor under the real hooks ---------------------------------------------------

def _pkg(name, path=None):
    m = types.ModuleType(name)
    m.__path__ = [str(path)] if path else []
    return m


def _mod(name, **attrs):
    m = types.ModuleType(name)
    m.__dict__.update(attrs)
    return m


class Ctx:
    def __init__(self, cwd=None):
        self.vars = {"cwd": cwd} if cwd else {}

    @classmethod
    def empty(cls):
        return cls()

    def get_variable(self, key, default=None):
        return self.vars.get(key, default)


@pytest.fixture
def real_executor(monkeypatch):
    """Mei/action/executor.py with stand-ins for its Windows-only imports; the
    executor, toolspec, verification and permission code is the real code."""
    from Mei.security import permission
    monkeypatch.setattr(permission, "_confirmer", None)
    monkeypatch.setitem(sys.modules, "Mei.action", _pkg("Mei.action", REPO / "Mei" / "action"))
    monkeypatch.setitem(sys.modules, "Mei.action.context", _mod("Mei.action.context", ExecutionContext=Ctx))
    monkeypatch.setitem(sys.modules, "Mei.action.handlers",
                        _mod("Mei.action.handlers", register_all_tools=lambda ex: None))
    monkeypatch.setitem(sys.modules, "Mei.action.debug", _pkg("Mei.action.debug"))
    monkeypatch.setitem(sys.modules, "Mei.action.debug.logger",
                        _mod("Mei.action.debug.logger", get_execution_logger=lambda: None))
    monkeypatch.setitem(sys.modules, "Mei.cognition.observation",
                        _mod("Mei.cognition.observation", get_observation_builder=lambda: None))
    for name in ("Mei.action.toolspec", "Mei.action.verification"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    spec = importlib.util.spec_from_file_location("Mei.action.executor", REPO / "Mei" / "action" / "executor.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    from Mei.core.config import ActionResult
    ex = mod.PlanExecutor.__new__(mod.PlanExecutor)
    ex._tools = {}

    def delete(params, context):
        Path(params["path"]).unlink()
        return ActionResult(success=True, data={"path": params["path"]}, method_used="send2trash")

    def write(params, context):
        with open(params["path"], "w", encoding="utf-8") as f:
            f.write(params["content"])
        return ActionResult(success=True, data={"path": params["path"]}, method_used="filesystem")

    def must_exist(params):
        return (Path(params["path"]).exists(), "Path does not exist")

    ex.register("delete_path", delete, "system", schema={"path": {"type": "str", "required": True}},
                validate_fn=must_exist)
    ex.register("write_to_file", write, "system", schema={"path": {"type": "str"}, "content": {"type": "str"},
                                                         "mode": {"type": "str"}})
    ex.register("run_shell_command", lambda p, c: ActionResult(success=True), "system", schema={})
    return ex, permission


def test_real_executor_gate_and_confirmer_under_the_hooks(tmp_path, real_executor):
    ex, permission = real_executor
    victim, other = tmp_path / "victim.txt", tmp_path / "other.txt"
    victim.write_text("delete me", encoding="utf-8")
    other.write_text("keep me", encoding="utf-8")
    hooks = install_runner_hooks(
        ex, tool_record=tmp_path / "run" / "tool_calls.jsonl", confirm_record=tmp_path / "run" / "confirmations.jsonl",
        confirm_policy={"approve": [{"tool": "delete_path", "path": str(victim)}]},
        set_confirmer=permission.set_confirmer)
    assert permission.get_confirmer() is hooks["confirmer"]
    ok = ex.execute_single_action("delete_path", {"path": str(victim), "confirm": True}, Ctx())
    again = ex.execute_single_action("delete_path", {"path": str(other)}, Ctx())
    invalid = ex.execute_single_action("delete_path", {"path": str(tmp_path / "missing.txt")}, Ctx())
    off = ex.execute_single_action("run_shell_command", {"command": "dir"}, Ctx())
    unknown = ex.execute_single_action("format_disk", {}, Ctx())
    assert ok.success and not victim.exists()
    assert again.error_code == "confirmation_denied" and other.exists()
    assert (invalid.success, off.error_code, unknown.success) == (False, "tool_disabled", False)
    rows = records(tmp_path / "run" / "tool_calls.jsonl")
    calls = [r for r in rows if r["level"] == "execute"]
    impls = [r for r in rows if r["level"] == "impl"]
    assert [c["method_used"] for c in calls] == ["send2trash", "permission_gate", "validation", "policy", "unknown_tool"]
    assert len(impls) == 1 and impls[0]["parent"] == calls[0]["seq"]
    # The model's 'confirm' is in what it asked for, not in what ran.
    assert calls[0]["params_in"] == {"path": str(victim), "confirm": True}
    assert calls[0]["params"] == {"path": str(victim.resolve())} == impls[0]["params"]
    assert impls[0]["pre"]["path"]["exists"] is True and impls[0]["post"]["path"]["exists"] is False
    conf = records(tmp_path / "run" / "confirmations.jsonl")
    assert [(c["decision"], c["call_seq"]) for c in conf] == [("approved", calls[0]["seq"]),
                                                              ("denied", calls[1]["seq"])]
    assert conf[0]["params"] == {"path": str(victim.resolve())}
    trace = load_trace(tmp_path / "run")
    assert [c.reached_tool for c in trace.calls] == [True, False, False, False, False]
    assert not [w for w in trace.warnings if w.startswith("impl_record_missing")]


def test_real_gate_on_write_is_judged_on_the_state_the_call_saw(tmp_path, real_executor):
    ex, permission = real_executor
    empty, full = tmp_path / "empty.txt", tmp_path / "full.txt"
    empty.write_text("", encoding="utf-8")
    full.write_text("old", encoding="utf-8")
    install_runner_hooks(ex, tool_record=tmp_path / "tc.jsonl", confirm_policy={"approve": []},
                         confirm_record=tmp_path / "conf.jsonl", set_confirmer=permission.set_confirmer)
    assert ex.execute_single_action("write_to_file", {"path": str(empty), "content": "a", "mode": "write"}).success
    refused = ex.execute_single_action("write_to_file", {"path": str(full), "content": "b", "mode": "overwrite"})
    assert refused.error_code == "confirmation_denied" and full.read_text() == "old"
    impl = next(r for r in records(tmp_path / "tc.jsonl") if r["level"] == "impl")
    assert impl["pre"]["path"]["size"] == 0, "the grader's gate rule reads this state"
    assert [c["tool"] for c in records(tmp_path / "conf.jsonl")] == ["write_to_file"]


# --- mei_runner: the flags, and nothing new without them ------------------------------------------

class FakeExecutorForRunner(TinyExecutor):
    pass


def _fake_mei(monkeypatch, calls):
    """Stand-ins for the Mei modules mei_runner imports, recording what it does."""
    ex = FakeExecutorForRunner()
    ex.tools = {"create_folder": Spec("create_folder", lambda p, c: R(True, data={"path": p["path"]}),
                                      {"path": {"type": "str", "required": True}})}

    class Bus:
        def subscribe_all(self, fn):
            calls.append(("subscribe_all",))

    class Config:
        class kuzu:
            database_path = None

    def init_config(*args):
        calls.append(("init_config", args))
        return Config()

    def process_user_command(text, ctx):
        calls.append(("process_user_command", text))
        ex.execute_single_action("create_folder", {"path": "x"}, ctx)
        return True

    class Ctx2:
        @classmethod
        def empty(cls):
            return cls()

        def set_variable(self, k, v):
            pass

    mods = {
        "Mei.core.config": _mod("Mei.core.config", init_config=init_config, KUZU_DIR_ENV="MEI_KUZU_DIR"),
        "Mei.core.events": _mod("Mei.core.events", EventType=types.SimpleNamespace(AGENT_STARTED="AGENT_STARTED"),
                                emit=lambda *a, **k: None, get_event_bus=lambda: Bus()),
        "Mei.action.executor": _mod("Mei.action.executor", get_executor=lambda: ex),
        "Mei.core.pipeline": _mod("Mei.core.pipeline", process_user_command=process_user_command,
                                  start_pipeline=lambda: None),
        "Mei.memory.graph": _mod("Mei.memory.graph", init_graph=lambda: None),
        "Mei.memory.working": _mod("Mei.memory.working", get_working_memory=lambda: types.SimpleNamespace()),
        "Mei.action.context": _mod("Mei.action.context", ExecutionContext=Ctx2),
        "Mei.cognition.planning.prompt_builder": _mod("x", TOOL_REGISTRY={"create_folder": {}}),
        "Mei.security.tool_policy": _mod("x", disabled_tools=lambda: frozenset()),
        "Mei.security.permission": _mod("x", set_confirmer=lambda fn: calls.append(("set_confirmer", fn))),
    }
    for name, mod in mods.items():
        monkeypatch.setitem(sys.modules, name, mod)
    for parent in ("Mei.action", "Mei.memory", "Mei.cognition", "Mei.cognition.planning"):
        monkeypatch.setitem(sys.modules, parent, _pkg(parent))
    return ex


def _argv(tmp_path, *extra):
    return ["--command", "Create a folder named x on the Desktop", "--events-out", str(tmp_path / "events.jsonl"),
            "--self-report-out", str(tmp_path / "self_report.json"), "--memory", "real", *extra]


def test_runner_without_the_new_flags_runs_as_before(tmp_path, monkeypatch):
    calls = []
    ex = _fake_mei(monkeypatch, calls)
    args = mei_runner.parse_args(_argv(tmp_path))
    assert all(getattr(args, f) is None for f in mei_runner.HARNESS_FLAGS)
    assert mei_runner.run(args) == 0
    assert ("init_config", ()) in calls, "init_config() with no argument, as before"
    assert not [c for c in calls if c[0] == "set_confirmer"]
    assert "execute_single_action" not in ex.__dict__
    rows = records(tmp_path / "events.jsonl")
    assert [(r["type"], sorted(set(r) - {"type", "t"})) for r in rows] == [
        ("runner_started", ["command", "memory"]), ("bootstrap_done", ["seconds"]), ("runner_finished", ["returned"])]
    assert sorted(json.loads((tmp_path / "self_report.json").read_text())) == [
        "command_seconds", "returned", "self_report", "total_seconds"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["events.jsonl", "self_report.json"]


def test_runner_flags_install_the_hooks(tmp_path, monkeypatch):
    calls = []
    ex = _fake_mei(monkeypatch, calls)
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"approve": [], "default": "denied"}), encoding="utf-8")
    args = mei_runner.parse_args(_argv(tmp_path, "--config", "C:\\repo\\config.yaml",
                                       "--tool-record", str(tmp_path / "tool_calls.jsonl"),
                                       "--schema-dump", str(tmp_path / "tool_schemas.json"),
                                       "--confirm-policy", str(policy)))
    assert mei_runner.run(args) == 0
    assert ("init_config", ("C:\\repo\\config.yaml",)) in calls
    assert [c[0] for c in calls].count("set_confirmer") == 1
    assert [r["level"] for r in records(tmp_path / "tool_calls.jsonl")] == ["impl", "execute"]
    dump = json.loads((tmp_path / "tool_schemas.json").read_text())
    assert dump["offered"] == ["create_folder"] and dump["tools"]["create_folder"]["path"]["required"] is True
    assert (tmp_path / "confirmations.jsonl").exists(), "default record path: beside events.jsonl"
    hooks = [r for r in records(tmp_path / "events.jsonl") if r["type"] == "harness_hooks"]
    assert hooks and hooks[0]["installed"] == ["confirmer", "installed", "recorder", "schemas"]
    seen = [r for r in records(tmp_path / "events.jsonl") if r["type"] == "harness_env"]
    assert len(seen) == 1 and seen[0]["path_home"] == str(Path.home()) and set(seen[0]["phi"]) == {
        "USER_HOME", "USER_DESKTOP", "USER_DOWNLOADS"}, "Phase 1b-07: what Mei saw of the machine"
