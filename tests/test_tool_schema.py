"""Tests for the per-tool constrained-decoding schema (Mei/cognition/llm/tool_schema.py).

llama_cpp isn't needed: these check the JSON Schema itself, including with a
small validator that the schema accepts and rejects the calls it should. Whether
llama-cpp-python's grammar converter accepts this schema shape must still be
checked on a machine with llama_cpp installed (see the engine's fallback chain).
"""
import pytest

from Mei.cognition.llm.tool_schema import (
    NO_TOOL_ACTION, build_tool_call_schema, grammar_mode, tool_parameters_schema,
)

CREATE = {"path": {"type": "str", "required": True},
          "is_dir": {"type": "bool", "required": False, "default": False},
          "content": {"type": "str", "required": False, "default": ""}}
TYPE_TEXT = {"text": {"type": "str", "requried": True}, "interval": {"type": "float", "required": False}}
HOTKEY = {"keys": {"type": "List[str]", "required": True}}
# Same shapes as utility.WAIT_SCHEMA, input.SCROLL_SCHEMA and state.GET_CWD_SCHEMA.
WAIT = {"seconds": {"type": "float", "required": True}, "reason": {"type": "str", "required": False}}
SCROLL = {"direction": {"type": "str", "required": True, "enum": ["up", "down"]},
          "amount": {"type": "int", "required": False}}
SCHEMAS = {"create_file_or_folder": CREATE, "type_text": TYPE_TEXT, "hotkey": HOTKEY, "wait": WAIT,
           "scroll": SCROLL, "get_cwd": {}}

_PY = {"string": str, "integer": int, "number": (int, float), "boolean": bool,
       "object": dict, "array": list}


def accepts(schema, value) -> bool:
    """Minimal validator for the subset tool_schema.py emits."""
    if "anyOf" in schema:
        return any(accepts(s, value) for s in schema["anyOf"])
    t = schema.get("type")
    if t:
        if t == "integer" and isinstance(value, bool):
            return False
        if t == "number" and isinstance(value, bool):
            return False
        if not isinstance(value, _PY[t]):
            return False
    if "enum" in schema and value not in schema["enum"]:
        return False
    if t == "object":
        if any(k not in value for k in schema.get("required", [])):
            return False
        props = schema.get("properties", {})
        for k, v in value.items():
            if k in props and not accepts(props[k], v):
                return False
            if k not in props and schema.get("additionalProperties") is False:
                return False
    if t == "array" and "items" in schema:
        return all(accepts(schema["items"], v) for v in value)
    return True


def test_per_tool_requires_is_dir_for_create():
    schema = build_tool_call_schema(["create_file_or_folder", "wait"], SCHEMAS, mode="per_tool")
    folder = {"action": "create_file_or_folder", "parameters": {"path": "C:/x", "is_dir": True}}
    missing = {"action": "create_file_or_folder", "parameters": {"path": "C:/x"}}
    wrong_type = {"action": "create_file_or_folder", "parameters": {"path": "C:/x", "is_dir": "yes"}}
    assert accepts(schema, folder)
    assert not accepts(schema, missing), "a folder call without is_dir must be rejected"
    assert not accepts(schema, wrong_type)


def test_per_tool_rejects_off_menu_and_accepts_no_tool():
    schema = build_tool_call_schema(["create_file_or_folder"], SCHEMAS, mode="per_tool")
    assert not accepts(schema, {"action": "delete_path", "parameters": {"path": "C:/x"}})
    assert accepts(schema, {"action": NO_TOOL_ACTION, "parameters": {"reason": "nothing fits"}})
    assert not accepts(schema, {"action": NO_TOOL_ACTION, "parameters": {}})


def test_empty_schema_means_no_parameters_and_none_means_unknown():
    # 1a.11: {} used to become a free-form object, so get_cwd/get_system_info
    # (and wait, which had no schema) let the model send any arguments.
    params = tool_parameters_schema("get_cwd", {})
    assert params == {"type": "object", "properties": {}, "additionalProperties": False}
    assert accepts(params, {})
    assert not accepts(params, {"path": "C:/x"})
    schema = build_tool_call_schema(["get_cwd"], SCHEMAS, mode="per_tool")
    assert accepts(schema, {"action": "get_cwd", "parameters": {}})
    assert not accepts(schema, {"action": "get_cwd", "parameters": {"path": "C:/x"}})
    # No schema at all (a tool the caller knows nothing about): unconstrained.
    assert tool_parameters_schema("unknown", None) == {"type": "object"}


def test_wait_schema_requires_seconds():
    schema = build_tool_call_schema(["wait"], SCHEMAS, mode="per_tool")
    assert accepts(schema, {"action": "wait", "parameters": {"seconds": 2}})
    assert accepts(schema, {"action": "wait", "parameters": {"seconds": 1.5, "reason": "let Notepad open"}})
    assert not accepts(schema, {"action": "wait", "parameters": {}})
    assert not accepts(schema, {"action": "wait", "parameters": {"timeout_ms": 5000}})


def test_enum_constrains_values():
    params = tool_parameters_schema("scroll", SCROLL)
    assert params["properties"]["direction"] == {"type": "string", "enum": ["up", "down"]}
    assert params["properties"]["amount"] == {"type": "integer"}
    assert accepts(params, {"direction": "up"})
    assert not accepts(params, {"direction": "left"})


def test_misspelled_requried_still_counts_as_required():
    params = tool_parameters_schema("type_text", TYPE_TEXT)
    assert params["required"] == ["text"]
    assert params["properties"]["interval"] == {"type": "number"}


def test_list_type_becomes_string_array():
    params = tool_parameters_schema("hotkey", HOTKEY)
    assert params["properties"]["keys"] == {"type": "array", "items": {"type": "string"}}


def test_name_only_is_the_original_schema_without_no_tool():
    schema = build_tool_call_schema(["a", "b"], SCHEMAS, mode="name_only")
    assert schema == {
        "type": "object",
        "properties": {"action": {"type": "string", "enum": ["a", "b"]}, "parameters": {"type": "object"}},
        "required": ["action", "parameters"],
    }


def test_name_only_fallback_from_per_tool_keeps_no_tool():
    schema = build_tool_call_schema(["a"], SCHEMAS, mode="name_only", allow_no_tool=True)
    assert schema["properties"]["action"]["enum"] == ["a", NO_TOOL_ACTION]


def test_off_mode_has_no_schema():
    assert build_tool_call_schema(["a"], SCHEMAS, mode="off") is None


@pytest.mark.parametrize("env,expected", [
    (None, "per_tool"), ("name_only", "name_only"), (" OFF ", "off"), ("garbage", "per_tool"),
])
def test_grammar_mode_from_env(monkeypatch, env, expected):
    if env is None:
        monkeypatch.delenv("MEI_TOOL_GRAMMAR", raising=False)
    else:
        monkeypatch.setenv("MEI_TOOL_GRAMMAR", env)
    assert grammar_mode() == expected


def test_tool_call_system_prompt_states_meis_format_and_matches_the_grammar_mode():
    from Mei.cognition.llm.tool_schema import tool_call_system_prompt
    per_tool = tool_call_system_prompt("per_tool")
    name_only = tool_call_system_prompt("name_only")
    for text in (per_tool, name_only):
        assert '{"action"' in text and '"parameters"' in text
        assert '"name"' not in text and "arguments" not in text, "must not echo xLAM's native keys"
    assert NO_TOOL_ACTION in per_tool
    assert NO_TOOL_ACTION not in name_only, "name_only has no no_tool option to offer"
