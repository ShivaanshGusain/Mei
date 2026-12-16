"""1a.11: every registered tool has a real parameter schema that matches its prompt signature.

Runs on any OS. The handler modules import Windows-only packages, so this reads
them with ``ast`` instead of importing them: it finds every
``executor.register(...)`` call under Mei/action/handlers, resolves its
``schema=`` argument to the module-level dict it names (following
``from .sibling import NAME``), and checks it against TOOL_REGISTRY and
TOOL_DETAIL (what the planner is offered and sees) and the per-tool grammar.
"""
import ast
import importlib.util
import json
import re
import sys
import types
from pathlib import Path

import pytest

from Mei.cognition.fs_request import LEGACY_CREATE_TOOL
from Mei.cognition.llm.tool_schema import build_tool_call_schema, tool_parameters_schema

REPO = Path(__file__).resolve().parent.parent
HANDLERS = REPO / "Mei" / "action" / "handlers"
PROMPT_BUILDER = REPO / "Mei" / "cognition" / "planning" / "prompt_builder.py"

# Registered for Tier-1 replays of old memory, never offered to the planner (1a.8).
HIDDEN = {LEGACY_CREATE_TOOL}
SPEC_KEYS = {"type", "required", "description", "default", "enum"}
TYPES = {"str": str, "int": int, "float": (int, float), "bool": bool, "List[str]": list}
DETAIL_TYPES = {"str": "str", "int": "int", "float": "float", "bool": "bool", "list[str]": "List[str]"}
WINDOW_TOOLS = ["focus_window", "minimize_window", "maximize_window", "restore_window", "close_window"]
# Prompt/schema disagreements owned by a later stage; every other one fails.
LEFT_TO_LATER = {("delete_path", "confirm"): "1a.5 removes the model-produced confirm from both"}

_SAFE_BUILTINS = {"list": list, "dict": dict, "tuple": tuple, "sorted": sorted}


def _module_values(path, depth=0):
    """(tree, {NAME: value}) for top-level NAME = <expr>, following `from .sibling import NAME`.

    Values are evaluated with only the names assigned before them and a few
    harmless builtins; anything needing more (imports, calls) is skipped.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    values = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module and depth < 2:
            sibling = path.parent / (node.module.replace(".", "/") + ".py")
            if sibling.exists():
                sib_values = _module_values(sibling, depth + 1)[1]
                for alias in node.names:
                    if alias.name in sib_values:
                        values[alias.asname or alias.name] = sib_values[alias.name]
        elif (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)):
            try:
                code = compile(ast.Expression(node.value), str(path), "eval")
                values[node.targets[0].id] = eval(code, {"__builtins__": _SAFE_BUILTINS}, dict(values))
            except Exception:
                pass
    return tree, values


def registered_schemas():
    """{tool name: (where, schema or None)} for every executor.register call."""
    found = {}
    for path in sorted(HANDLERS.rglob("*.py")):
        tree, values = _module_values(path)
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "register" and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "executor"):
                kw = {k.arg: k.value for k in node.keywords}
                name = ast.literal_eval(kw["name"])
                where = f"{path.relative_to(REPO)}:{node.lineno}"
                assert name not in found, f"{name} is registered twice: {found[name][0]} and {where}"
                schema = None
                if "schema" in kw:
                    assert isinstance(kw["schema"], ast.Name), f"{where}: pass a module-level *_SCHEMA dict"
                    schema = values.get(kw["schema"].id)
                    assert isinstance(schema, dict), f"{where}: could not resolve {kw['schema'].id}"
                found[name] = (where, schema)
    return found


def _literal(path, name):
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == name:
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not found in {path}")


_PARAM = re.compile(r'(\w+)(\?)?\s*:\s*("[^"]*"(?:\s*\|\s*"[^"]*")*|[A-Za-z_\[\]]+)')


def signature(detail):
    """({param: (required, type, enum or None)}, either_or) from a TOOL_DETAIL entry's first line."""
    first = detail.splitlines()[0]
    args = first[first.index("(") + 1:first.rindex(")")]
    params = {}
    for name, optional, typ in _PARAM.findall(args):
        if typ.startswith('"'):
            params[name] = (not optional, "str", re.findall(r'"([^"]*)"', typ))
        else:
            assert typ in DETAIL_TYPES, f"unknown type {typ!r} in {first!r}"
            params[name] = (not optional, DETAIL_TYPES[typ], None)
    # 'a: str | b: int' means either one; a '|' between quoted values is an enum,
    # so drop whole quoted alternations ("up"|"down") before looking for a '|'.
    either_or = "|" in re.sub(r'"[^"]*"(?:\s*\|\s*"[^"]*")*', "", args)
    return params, either_or


REGISTERED = registered_schemas()
REGISTRY = _literal(PROMPT_BUILDER, "TOOL_REGISTRY")
DETAIL = _literal(PROMPT_BUILDER, "TOOL_DETAIL")


def test_inventory_found_the_registrations():
    # Guards against the scan silently finding nothing.
    assert len(REGISTERED) >= 35, sorted(REGISTERED)
    assert {"wait", "get_cwd", "focus_window", "web_search"} <= set(REGISTERED)


def test_offered_tools_and_registered_tools_agree():
    assert set(REGISTRY) - set(REGISTERED) == set(), "offered to the planner but not registered"
    assert set(REGISTERED) - set(REGISTRY) == HIDDEN, "registered but never offered"


@pytest.mark.parametrize("name", sorted(REGISTERED))
def test_every_tool_declares_a_schema(name):
    where, schema = REGISTERED[name]
    assert schema is not None, f"{name} ({where}) is registered without schema="


@pytest.mark.parametrize("name", sorted(REGISTRY))
def test_no_offered_tool_gets_a_free_form_grammar(name):
    # {} means "takes no parameters"; only a missing schema is unconstrained.
    params = tool_parameters_schema(name, REGISTERED[name][1])
    assert params.get("additionalProperties") is False and "properties" in params, params


@pytest.mark.parametrize("name", sorted(REGISTERED))
def test_schema_entries_are_well_formed(name):
    where, schema = REGISTERED[name]
    for param, spec in (schema or {}).items():
        label = f"{name}.{param} ({where})"
        assert set(spec) <= SPEC_KEYS, f"{label}: unknown keys {set(spec) - SPEC_KEYS}"
        assert spec.get("type") in TYPES, f"{label}: type {spec.get('type')!r}"
        assert isinstance(spec.get("required"), bool), f"{label}: 'required' must be True/False"
        enum = spec.get("enum")
        if enum is not None:
            assert spec["type"] == "str" and enum and all(isinstance(v, str) for v in enum), label
            assert len(set(enum)) == len(enum), f"{label}: duplicate enum values"
        if "default" in spec:
            default = spec["default"]
            assert isinstance(default, TYPES[spec["type"]]), f"{label}: default {default!r}"
            assert spec["type"] == "bool" or not isinstance(default, bool), f"{label}: default {default!r}"
            assert enum is None or default in enum, f"{label}: default {default!r} not in enum"


def test_signature_tells_enums_from_either_or():
    # An enum's '|' must not switch off the required/optional check below.
    assert signature('f(direction: "up"|"down", amount?: int)') == (
        {"direction": (True, "str", ["up", "down"]), "amount": (False, "int", None)}, False)
    assert signature('f(query: str | x: int + y: int, kind?: "a" | "b")')[1] is True
    assert signature(DETAIL["scroll"])[1] is False
    assert signature(DETAIL["write_to_file"])[1] is False
    assert signature(DETAIL["click"])[1] is True
    assert signature(DETAIL["terminate_app"])[1] is True


@pytest.mark.parametrize("name", sorted(DETAIL))
def test_prompt_signature_matches_schema(name):
    assert name in REGISTERED, f"TOOL_DETAIL lists {name}, which is not registered"
    schema = REGISTERED[name][1] or {}
    params, either_or = signature(DETAIL[name])
    assert set(params) == set(schema), f"{name}: prompt shows {sorted(params)}, grammar allows {sorted(schema)}"
    for param, (required, typ, enum) in params.items():
        spec = schema[param]
        assert spec["type"] == typ, f"{name}.{param}: prompt says {typ}, schema says {spec['type']}"
        if enum is not None:
            assert set(spec.get("enum") or ()) == set(enum), (
                f"{name}.{param}: prompt offers {enum}, grammar allows {spec.get('enum')}")
        if not either_or and (name, param) not in LEFT_TO_LATER:
            assert spec["required"] == required, (
                f"{name}.{param}: prompt says {'required' if required else 'optional'}, schema disagrees")


def test_wait_requires_seconds():
    params = tool_parameters_schema("wait", REGISTERED["wait"][1])
    assert params["required"] == ["seconds"]
    assert params["properties"] == {"seconds": {"type": "number"}, "reason": {"type": "string"}}
    assert params["additionalProperties"] is False


def test_wait_limit_in_prompt_matches_the_validator():
    # The grammar can't bound numbers, so the prompt must state the validator's limit.
    limit = _module_values(HANDLERS / "utility.py")[1]["MAX_WAIT_SECONDS"]
    assert f"at most {limit:g}" in DETAIL["wait"]
    assert f"at most {limit:g}" in REGISTERED["wait"][1]["seconds"]["description"]


def _stub(name, package=False, **attrs):
    m = types.ModuleType(name)
    if package:
        m.__path__ = []
    m.__dict__.update(attrs)
    return m


def test_wait_validator_enforces_the_bounds_the_grammar_cannot(monkeypatch):
    # utility.py imports Windows-only perception modules; load it from its file.
    for name, mod in {
        "Mei.action": _stub("Mei.action", package=True),
        "Mei.action.handlers": _stub("Mei.action.handlers", package=True),
        "Mei.action.context": _stub("Mei.action.context", ExecutionContext=object),
        "Mei.perception": _stub("Mei.perception", package=True),
        "Mei.perception.System": _stub("Mei.perception.System", package=True),
        "Mei.perception.System.accessibility": _stub("Mei.perception.System.accessibility",
                                                     UIAutomationManager=object),
        "Mei.perception.Visual": _stub("Mei.perception.Visual", package=True),
        "Mei.perception.Visual.screen": _stub("Mei.perception.Visual.screen", ScreenCapture=object),
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)
    spec = importlib.util.spec_from_file_location("Mei.action.handlers.utility", HANDLERS / "utility.py")
    utility = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, utility)
    spec.loader.exec_module(utility)

    validate = utility.WaitHandler().validate
    assert utility.WAIT_SCHEMA == REGISTERED["wait"][1]
    assert validate({"seconds": 3}) == (True, None)
    assert validate({"seconds": 30}) == (True, None)
    assert validate({}) == (False, "Missing required parameter: 'seconds'")
    assert validate({"timeout_ms": 5000})[0] is False
    assert validate({"seconds": 0}) == (False, "Parameter 'seconds' must be positive")
    assert validate({"seconds": 31}) == (False, "Parameter 'seconds' cannot exceed 30.0")
    assert validate({"seconds": "soon"}) == (False, "Parameter 'seconds' must be a number")


@pytest.mark.parametrize("name", ["get_cwd", "get_system_info"])
def test_tools_without_parameters_only_accept_an_empty_object(name):
    assert REGISTERED[name][1] == {}
    assert tool_parameters_schema(name, {}) == {
        "type": "object", "properties": {}, "additionalProperties": False}


@pytest.mark.parametrize("name", WINDOW_TOOLS)
def test_window_tools_require_a_query(name):
    # Every *_validate rejects a call without query/title/app_name/hwnd, so the
    # old all-optional grammar admitted {}, which always failed.
    params = tool_parameters_schema(name, REGISTERED[name][1])
    assert params["required"] == ["query"]
    assert params["properties"] == {"query": {"type": "string"}, "hwnd": {"type": "integer"}}


def test_selector_types_match_what_resolve_locator_understands():
    tree = ast.parse((HANDLERS / "web" / "interact.py").read_text(encoding="utf-8"))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_resolve_locator")
    handled = {c.value for cmp in ast.walk(fn) if isinstance(cmp, ast.Compare)
               for c in ast.walk(cmp) if isinstance(c, ast.Constant) and isinstance(c.value, str)}
    for name in ("web_click", "web_type", "web_wait_for"):
        assert set(REGISTERED[name][1]["selector_type"]["enum"]) == handled, name


def test_web_search_known_sites_in_prompt_match_the_grammar():
    sites = re.search(r"Known sites: ([^.]*)\.", DETAIL["web_search"]).group(1).split(", ")
    assert sites == REGISTERED["web_search"][1]["site"]["enum"]
    assert sites == list(_module_values(HANDLERS / "web" / "search.py")[1]["_SEARCH_TEMPLATES"])


def test_full_per_tool_grammar_compiles_in_llama_cpp():
    # A schema llama.cpp can't convert silently degrades per_tool to name_only
    # at runtime (engine.chat_tool_call), so build it the way the engine does.
    lg = pytest.importorskip("llama_cpp.llama_grammar")
    schemas = {name: schema for name, (_, schema) in REGISTERED.items()}
    grammar = build_tool_call_schema(sorted(schemas), schemas, mode="per_tool")
    built = lg.LlamaGrammar.from_json_schema(json.dumps(grammar), verbose=False)
    assert "root ::=" in built._grammar
