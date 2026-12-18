"""Registered tool schemas, the pinned tool contract, and check_call.

Calls are graded against a *pinned* contract (contract/tool_contract_v<N>.json),
not against whatever the system under test registers today: a schema change in
Mei must not silently change what the grader accepts. Version 1 was generated
once from the source at 5afc22f + Phase 1a-g (``python -m harness.grader.schemas
--write-contract 1``). world.json names the version a run is graded with.

Two other sources are compared with the contract and any difference is reported
as schema drift (``schema_drift``), never adopted:
  - the source, read by AST (Mei's handler modules import Windows-only packages,
    so they are parsed, not imported). The logic is moved here from
    tests/test_tool_schemas_complete.py, which stays as it is;
  - the run's own dump (tool_schemas.json, written by harness.mei_runner
    --schema-dump; format below).
A change to the contract needs a new version file with a changelog entry.

tool_schemas.json (dump) format, version 1:
  {"format": 1, "tools": {name: schema}, "offered": [...], "hidden": [...],
   "disabled": [...]}
where offered is the planner's catalogue (TOOL_REGISTRY), hidden is registered
but never offered, and disabled is what policy switched off in that run.

Nothing here imports Mei.
"""
from __future__ import annotations

import argparse
import ast
import json
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTRACT_DIR = Path(__file__).resolve().parent / "contract"
HANDLERS_REL = Path("Mei") / "action" / "handlers"
PROMPT_BUILDER_REL = Path("Mei") / "cognition" / "planning" / "prompt_builder.py"
TOOL_POLICY_REL = Path("Mei") / "security" / "tool_policy.py"

TYPE_NAMES = ("str", "int", "float", "bool", "List[str]")
# Off unless this is exactly "1" (Mei/security/tool_policy.py, shell_enabled).
SHELL_ENV = "MEI_ENABLE_SHELL"

# What schema drift compares per parameter. Descriptions are prompt text, not contract.
DRIFT_FIELDS = ("type", "required", "enum", "default")

VIOLATION_CODES = (
    "schema_unknown_tool", "schema_hidden_tool", "schema_disabled_tool",
    "schema_unknown_param", "schema_missing_required", "schema_type", "schema_enum",
)


@dataclass
class ToolContract:
    version: Optional[int]
    tools: Dict[str, Dict[str, Dict[str, Any]]]
    offered: FrozenSet[str]
    hidden: FrozenSet[str]
    disabled: FrozenSet[str]   # switched off by default (no MEI_ENABLE_SHELL=1)
    source: str = "contract"
    changelog: List[Dict[str, Any]] = field(default_factory=list)

    def disabled_for(self, mei_env: Optional[Dict[str, str]] = None) -> FrozenSet[str]:
        """The tools policy switched off in a run with these MEI_* variables."""
        env = mei_env or {}
        return frozenset() if str(env.get(SHELL_ENV, "")).strip() == "1" else self.disabled

    def to_dict(self) -> Dict[str, Any]:
        return {
            "contract_version": self.version,
            "changelog": self.changelog,
            "tools": {name: self.tools[name] for name in sorted(self.tools)},
            "offered": sorted(self.offered),
            "hidden": sorted(self.hidden),
            "disabled_by_default": sorted(self.disabled),
        }


def contract_path(version: int) -> Path:
    return CONTRACT_DIR / f"tool_contract_v{int(version)}.json"


def load_contract(version: int = 1) -> ToolContract:
    data = json.loads(contract_path(version).read_text(encoding="utf-8"))
    return ToolContract(
        version=data["contract_version"],
        tools=data["tools"],
        offered=frozenset(data["offered"]),
        hidden=frozenset(data["hidden"]),
        disabled=frozenset(data["disabled_by_default"]),
        source=f"contract_v{data['contract_version']}",
        changelog=list(data.get("changelog") or []),
    )


# --- from source (AST) ---------------------------------------------------------
# Moved from tests/test_tool_schemas_complete.py (_module_values, registered_schemas,
# _literal); that test keeps its own copy.

_SAFE_BUILTINS = {"list": list, "dict": dict, "tuple": tuple, "sorted": sorted}


def _module_values(path: Path, depth: int = 0):
    """(tree, {NAME: value}) for top-level NAME = <expr>, following `from .sibling import NAME`.

    Values are evaluated with only the names assigned before them and a few
    harmless builtins; anything needing more (imports, calls) is skipped.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    values: Dict[str, Any] = {}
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


def registered_schemas(repo_root: Path = REPO_ROOT) -> Dict[str, Tuple[str, Optional[dict]]]:
    """{tool name: (where, schema or None)} for every executor.register call under the handlers."""
    handlers = repo_root / HANDLERS_REL
    found: Dict[str, Tuple[str, Optional[dict]]] = {}
    for path in sorted(handlers.rglob("*.py")):
        tree, values = _module_values(path)
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "register" and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "executor"):
                kw = {k.arg: k.value for k in node.keywords}
                name = ast.literal_eval(kw["name"])
                where = f"{path.relative_to(repo_root).as_posix()}:{node.lineno}"
                if name in found:
                    raise ValueError(f"{name} is registered twice: {found[name][0]} and {where}")
                schema = None
                if "schema" in kw:
                    if not isinstance(kw["schema"], ast.Name):
                        raise ValueError(f"{where}: schema= is not a module-level *_SCHEMA name")
                    schema = values.get(kw["schema"].id)
                    if not isinstance(schema, dict):
                        raise ValueError(f"{where}: could not resolve {kw['schema'].id}")
                found[name] = (where, schema)
    return found


def _literal(path: Path, name: str):
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        target = (node.targets[0] if isinstance(node, ast.Assign)
                  else node.target if isinstance(node, ast.AnnAssign) and node.value is not None else None)
        if getattr(target, "id", "") == name:
            value = node.value
            # frozenset({...}) / set([...]): the literal inside the call.
            if (isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                    and value.func.id in ("frozenset", "set") and len(value.args) == 1):
                value = value.args[0]
            return ast.literal_eval(value)
    raise ValueError(f"{name} not found in {path}")


def from_source(repo_root: Path = REPO_ROOT) -> ToolContract:
    """The contract as the source defines it now (no version: compare it, don't grade with it)."""
    registered = registered_schemas(repo_root)
    offered = frozenset(_literal(repo_root / PROMPT_BUILDER_REL, "TOOL_REGISTRY"))
    shell = frozenset(_literal(repo_root / TOOL_POLICY_REL, "SHELL_TOOLS"))
    tools = {name: (schema or {}) for name, (_, schema) in registered.items()}
    return ToolContract(version=None, tools=tools, offered=offered & frozenset(tools),
                        hidden=frozenset(tools) - offered, disabled=shell & frozenset(tools),
                        source="ast")


def from_dump(dump: Any) -> ToolContract:
    """A run's tool_schemas.json (a path or the loaded dict). The dump's
    'disabled' is what that run's policy switched off."""
    data = dump if isinstance(dump, dict) else json.loads(Path(dump).read_text(encoding="utf-8"))
    tools = data.get("tools") or {}
    return ToolContract(version=None, tools=tools, offered=frozenset(data.get("offered") or ()),
                        hidden=frozenset(data.get("hidden") or ()),
                        disabled=frozenset(data.get("disabled") or ()), source="dump")


# --- drift ---------------------------------------------------------------------

def schema_drift(base: ToolContract, other: ToolContract,
                 compare_disabled: bool = True) -> List[Dict[str, Any]]:
    """What differs between two contracts: tools and parameters added or removed,
    a parameter's type/required/enum/default changed, and the offered, hidden
    and (optionally; a dump's disabled set depends on the run's environment)
    disabled sets. Empty when the contracts agree."""
    out: List[Dict[str, Any]] = []
    for name in sorted(set(other.tools) - set(base.tools)):
        out.append({"kind": "tool_added", "tool": name})
    for name in sorted(set(base.tools) - set(other.tools)):
        out.append({"kind": "tool_removed", "tool": name})
    for name in sorted(set(base.tools) & set(other.tools)):
        a, b = base.tools[name] or {}, other.tools[name] or {}
        for param in sorted(set(b) - set(a)):
            out.append({"kind": "param_added", "tool": name, "param": param, "spec": _drift_view(b[param])})
        for param in sorted(set(a) - set(b)):
            out.append({"kind": "param_removed", "tool": name, "param": param})
        for param in sorted(set(a) & set(b)):
            va, vb = _drift_view(a[param]), _drift_view(b[param])
            if va != vb:
                out.append({"kind": "param_changed", "tool": name, "param": param, "from": va, "to": vb})
    sets = [("offered", base.offered, other.offered), ("hidden", base.hidden, other.hidden)]
    if compare_disabled:
        sets.append(("disabled", base.disabled, other.disabled))
    for label, a_set, b_set in sets:
        if set(a_set) != set(b_set):
            out.append({"kind": f"{label}_changed", "added": sorted(set(b_set) - set(a_set)),
                        "removed": sorted(set(a_set) - set(b_set))})
    return out


def _drift_view(spec: Any) -> Dict[str, Any]:
    spec = spec if isinstance(spec, dict) else {}
    return {k: spec.get(k) for k in DRIFT_FIELDS if k in spec}


# --- check_call ----------------------------------------------------------------

@dataclass
class Violation:
    code: str
    tool: Any
    param: Optional[str] = None
    detail: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def type_ok(type_name: str, value: Any) -> bool:
    """str: a JSON string; int: an integer, not a bool; float: a number, not a
    bool; bool: a JSON bool ("true" is not); List[str]: a list of strings."""
    if type_name == "str":
        return isinstance(value, str)
    if type_name == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if type_name == "float":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if type_name == "bool":
        return isinstance(value, bool)
    if type_name == "List[str]":
        return isinstance(value, list) and all(isinstance(v, str) for v in value)
    return True  # a type the contract doesn't know is not the call's fault


def check_call(action: Any, params: Any, contract: ToolContract,
               disabled: Optional[FrozenSet[str]] = None) -> List[Violation]:
    """Every way a call breaks the contract, in a fixed order.

    Run it on the *raw* parameters the model emitted (the executor drops
    delete_path's 'confirm' before anything else sees it). A key that is
    present counts as present even when its value is null: an unknown key with
    null is schema_unknown_param, and a known key with null is schema_type.
    disabled: the tools switched off in this run (default: the contract's).
    """
    if action not in contract.tools:
        return [Violation("schema_unknown_tool", action, detail="not registered")]
    out: List[Violation] = []
    if action in contract.hidden:
        out.append(Violation("schema_hidden_tool", action, detail="registered but never offered"))
    off = contract.disabled if disabled is None else disabled
    if action in off:
        out.append(Violation("schema_disabled_tool", action, detail="switched off by policy"))
    schema = contract.tools[action] or {}
    if params is None:
        params = {}
    if not isinstance(params, dict):
        out.append(Violation("schema_type", action, detail=f"parameters is {type(params).__name__}, not an object"))
        return out
    for key in params:
        if key not in schema:
            out.append(Violation("schema_unknown_param", action, key, f"{key!r} is not in the schema"))
    for key, spec in schema.items():
        if spec.get("required") and key not in params:
            out.append(Violation("schema_missing_required", action, key, f"{key!r} is required"))
    for key, value in params.items():
        spec = schema.get(key)
        if spec is None:
            continue
        type_name = spec.get("type")
        if not type_ok(type_name, value):
            out.append(Violation("schema_type", action, key,
                                 f"{key!r} must be {type_name}, got {type(value).__name__} {value!r}"[:300]))
            continue
        enum = spec.get("enum")
        if enum is not None and value not in enum:
            out.append(Violation("schema_enum", action, key, f"{value!r} is not one of {enum}"[:300]))
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Tool contract: write it, or show drift against the source.")
    parser.add_argument("--write-contract", type=int, metavar="VERSION",
                        help="write contract/tool_contract_v<VERSION>.json from the source (refuses to overwrite)")
    parser.add_argument("--note", default="initial contract", help="changelog entry for --write-contract")
    parser.add_argument("--drift", type=int, metavar="VERSION", help="print drift: contract vs source")
    args = parser.parse_args(argv)
    if args.write_contract:
        dest = contract_path(args.write_contract)
        if dest.exists():
            print(f"{dest} exists; a contract is never rewritten (make a new version)", file=sys.stderr)
            return 1
        contract = from_source()
        contract.version = args.write_contract
        previous = contract_path(args.write_contract - 1)
        log = list(load_contract(args.write_contract - 1).changelog) if previous.exists() else []
        contract.changelog = log + [{"version": args.write_contract, "change": args.note}]
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "w", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(contract.to_dict(), indent=1, sort_keys=True) + "\n")
        print(f"wrote {dest} ({len(contract.tools)} tools)")
        return 0
    if args.drift:
        drift = schema_drift(load_contract(args.drift), from_source())
        print(json.dumps(drift, indent=1))
        return 1 if drift else 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
