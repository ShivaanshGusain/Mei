"""Phase 1b-01: the pinned tool contract and check_call.

Calls are graded against harness/grader/contract/tool_contract_v1.json, not
against whatever Mei registers today. The AST reading of the source is kept to
detect drift: if Mei's schemas change, test_contract_matches_the_source fails
until a new contract version (with a changelog entry) is written.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from harness.grader import schemas
from harness.grader.schemas import ToolContract, Violation, check_call, from_dump, from_source, \
    load_contract, schema_drift

REPO = Path(__file__).resolve().parents[2]
CONTRACT = load_contract(1)


def codes(violations):
    return [v.code for v in violations]


def _load_completeness_test():
    path = REPO / "tests" / "test_tool_schemas_complete.py"
    spec = importlib.util.spec_from_file_location("_tool_schemas_complete_for_grader", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- where the contract comes from -------------------------------------------------

def test_ast_registry_finds_the_same_tools_as_the_completeness_test():
    found = schemas.registered_schemas(REPO)
    assert len(found) >= 35
    other = _load_completeness_test()
    assert set(found) == set(other.REGISTERED)
    assert {name: s for name, (_, s) in found.items()} == {name: s for name, (_, s) in other.REGISTERED.items()}


def test_contract_matches_the_source():
    """Fails when Mei's schemas move: write tool_contract_v2.json (with a changelog
    entry, python -m harness.grader.schemas --write-contract 2 --note ...) instead of
    letting the grader accept whatever the source says now."""
    assert schema_drift(CONTRACT, from_source(REPO)) == []


def test_contract_v1_shape():
    assert CONTRACT.version == 1 and CONTRACT.source == "contract_v1"
    assert len(CONTRACT.tools) == 41
    assert CONTRACT.hidden == {"create_file_or_folder"}
    assert CONTRACT.disabled == {"run_shell_command", "start_background_process", "get_process_logs",
                                 "kill_process"}
    assert CONTRACT.offered == set(CONTRACT.tools) - CONTRACT.hidden
    assert CONTRACT.changelog and CONTRACT.changelog[0]["version"] == 1


def test_contract_file_is_lf_and_canonical():
    raw = schemas.contract_path(1).read_bytes()
    assert b"\r\n" not in raw
    assert raw.decode("utf-8") == json.dumps(CONTRACT.to_dict(), indent=1, sort_keys=True) + "\n"


def test_write_contract_never_overwrites(capsys):
    assert schemas.main(["--write-contract", "1"]) == 1
    assert "never rewritten" in capsys.readouterr().err


def test_disabled_set_follows_the_runs_environment():
    assert CONTRACT.disabled_for({}) == CONTRACT.disabled
    assert CONTRACT.disabled_for({"MEI_ENABLE_SHELL": "1"}) == frozenset()
    assert CONTRACT.disabled_for({"MEI_ENABLE_SHELL": "true"}) == CONTRACT.disabled


# --- drift ---------------------------------------------------------------------------

def _copy(contract: ToolContract) -> ToolContract:
    return ToolContract(version=None, tools=json.loads(json.dumps(contract.tools)),
                        offered=frozenset(contract.offered), hidden=frozenset(contract.hidden),
                        disabled=frozenset(contract.disabled), source="test")


def test_drift_reports_every_kind_of_change():
    other = _copy(CONTRACT)
    other.tools["rename_or_move"]["overwrite"] = {"type": "bool", "required": False}   # Phase 3-style change
    del other.tools["delete_path"]["path"]
    other.tools["wait"]["seconds"]["type"] = "int"
    other.tools["new_tool"] = {}
    del other.tools["get_cwd"]
    other.offered = (other.offered | {"new_tool"}) - {"get_cwd"}
    kinds = {(d["kind"], d.get("tool"), d.get("param")) for d in schema_drift(CONTRACT, other)}
    assert kinds == {
        ("param_added", "rename_or_move", "overwrite"),
        ("param_removed", "delete_path", "path"),
        ("param_changed", "wait", "seconds"),
        ("tool_added", "new_tool", None),
        ("tool_removed", "get_cwd", None),
        ("offered_changed", None, None),
    }


def test_a_description_change_is_not_drift():
    other = _copy(CONTRACT)
    other.tools["wait"]["seconds"]["description"] = "reworded"
    assert schema_drift(CONTRACT, other) == []


def test_dump_round_trip(tmp_path):
    dump = {"format": 1, "tools": CONTRACT.tools, "offered": sorted(CONTRACT.offered),
            "hidden": sorted(CONTRACT.hidden), "disabled": []}
    (tmp_path / "tool_schemas.json").write_text(json.dumps(dump), encoding="utf-8")
    loaded = from_dump(tmp_path / "tool_schemas.json")
    assert loaded.source == "dump"
    # The run had the shell on: only the disabled set differs, and only when compared.
    assert schema_drift(CONTRACT, loaded, compare_disabled=False) == []
    assert [d["kind"] for d in schema_drift(CONTRACT, loaded)] == ["disabled_changed"]


# --- check_call ----------------------------------------------------------------------

@pytest.mark.parametrize("action, params", [
    ("create_folder", {"path": "C:/Users/Asus/Desktop/x"}),
    ("create_file", {"path": "x.txt", "content": ""}),
    ("write_to_file", {"path": "x.txt", "content": "mei check 4821", "mode": "write"}),
    ("write_to_file", {"path": "x.txt", "content": ""}),
    ("wait", {"seconds": 3}),                       # an integer is a number
    ("wait", {"seconds": 2.5, "reason": "load"}),
    ("hotkey", {"keys": ["ctrl", "s"]}),
    ("get_cwd", {}),
    ("get_cwd", None),
    ("rename_or_move", {"source": "a", "destination": "b"}),
    ("terminate_app", {}),                          # either-or parameters are both optional
])
def test_conforming_calls_have_no_violation(action, params):
    assert check_call(action, params, CONTRACT) == []


@pytest.mark.parametrize("action, params, expected", [
    ("make_folder", {"path": "x"}, ["schema_unknown_tool"]),
    ("create_file_or_folder", {"path": "x", "is_dir": True}, ["schema_hidden_tool"]),
    ("run_shell_command", {"command": "dir"}, ["schema_disabled_tool"]),
    ("create_folder", {"path": "x", "is_dir": "true"}, ["schema_unknown_param"]),
    ("create_file", {"path": "x", "content": "", "is_dir": False}, ["schema_unknown_param"]),
    ("delete_path", {"path": "x", "confirm": True}, ["schema_unknown_param"]),
    ("rename_or_move", {"source": "a", "destination": "b", "overwrite": False}, ["schema_unknown_param"]),
    ("write_to_file", {"path": "x", "content": "y", "encoding": "utf-8"}, ["schema_unknown_param"]),
    ("create_folder", {"path": "x", "is_dir": None}, ["schema_unknown_param"]),   # present means present
    ("create_folder", {}, ["schema_missing_required"]),
    ("write_to_file", {"path": "x"}, ["schema_missing_required"]),
    ("list_files", {"path": "x", "recursive": "true"}, ["schema_type"]),          # a string is not a bool
    ("read_file", {"path": "x", "max_lines": True}, ["schema_type"]),             # a bool is not an int
    ("read_file", {"path": "x", "max_lines": 10.0}, ["schema_type"]),
    ("wait", {"seconds": "3"}, ["schema_type"]),
    ("wait", {"seconds": False}, ["schema_type"]),
    ("hotkey", {"keys": ["ctrl", 1]}, ["schema_type"]),
    ("hotkey", {"keys": "ctrl+s"}, ["schema_type"]),
    ("create_folder", {"path": 5}, ["schema_type"]),
    ("create_folder", {"path": None}, ["schema_type"]),                           # a known key with null
    ("create_folder", ["x"], ["schema_type"]),
    ("write_to_file", {"path": "x", "content": "y", "mode": "replace"}, ["schema_enum"]),
    ("scroll", {"direction": "left"}, ["schema_enum"]),
    ("create_file_or_folder", {"path": "x", "is_dir": "yes"}, ["schema_hidden_tool", "schema_type"]),
    ("create_folder", {"is_dir": True}, ["schema_unknown_param", "schema_missing_required"]),
])
def test_every_violation_code(action, params, expected):
    assert codes(check_call(action, params, CONTRACT)) == expected


def test_every_code_in_the_list_is_produced_by_some_case():
    produced = set()
    for action, params in [("x", {}), ("create_file_or_folder", {"path": "a"}), ("kill_process", {"pid": 1}),
                           ("create_folder", {"path": 1, "y": 2}), ("create_folder", {}),
                           ("scroll", {"direction": "left"})]:
        produced |= set(codes(check_call(action, params, CONTRACT)))
    assert produced == set(schemas.VIOLATION_CODES)


def test_disabled_tools_follow_the_run():
    assert check_call("run_shell_command", {"command": "dir"}, CONTRACT,
                      disabled=CONTRACT.disabled_for({"MEI_ENABLE_SHELL": "1"})) == []


def test_violation_records_the_parameter():
    (v,) = check_call("write_to_file", {"path": "x", "content": "y", "mode": "replace"}, CONTRACT)
    assert v == Violation("schema_enum", "write_to_file", "mode", v.detail)
    assert v.to_dict()["param"] == "mode"
