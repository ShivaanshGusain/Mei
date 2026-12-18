"""Harness-only hooks for a runner process: the two-level tool-call record, the
scripted confirmer, and the schema dump. harness.mei_runner installs them on
Mei's executor; harness.trace_runner installs the same ones on its fake
executor (harness.fake_tools), so both write the same records.

Everything here works on duck-typed objects and imports nothing from Mei:
  - an executor has execute_single_action(action, parameters, context=None),
    list_actions() and get_tool(name) -> an object with .impl and .schema
    (Mei's PlanExecutor and ToolSpec);
  - a result has .success, .data, .error, .error_code, .method_used (Mei's
    ActionResult);
  - a confirmation request has .tool, .params, .summary, .request_id (Mei's
    ConfirmationRequest).

tool_calls.jsonl (format: harness/grader/trace.py) is written at two levels:
  "execute": one record per execute_single_action call, so also the calls
    that policy, validation or the permission gate refused (they never reach a
    tool). The wrapper is an instance attribute of the one executor, so the
    planner's calls and Tier-1 replays both go through it. The parameters are
    deep-copied before the executor touches them (params_in) and read again
    afterwards (params: paths resolved, model consent dropped).
  "impl": one record per ToolSpec.impl call (the tool really ran), with the
    state of every path parameter before and after the call (exists, type,
    size, sha256, mtime_ns), so the grader sees effects outside every snapshot
    and judges the gate on the state the call saw.
Results and exceptions pass through both wrappers unchanged.

The scripted confirmer answers Mei's permission gate from a policy file:
  {"approve": [{"tool": "delete_path", "path": "<abs path>", "count": 1, "scope": "call"}],
   "default": "denied"}
A request is approved only by a rule with the same tool and the same values
for the rule's other keys (path keys compared as paths: normalised, case
ignored on Windows or when asked to). Each approval uses up one of the rule's
count (default 1), so one approval never covers two calls. Everything else gets
the default decision. Every request is recorded in confirmations.jsonl with
its request_id and the seq of the executor call it was asked in.
"""
from __future__ import annotations

import copy
import functools
import json
import ntpath
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from harness.grader.journal import path_state
from harness.grader.paths import PATH_KEYS
from harness.grader.trace import DATA_KEYS, RECORD_VERSION

SCHEMA_DUMP_FORMAT = 1
ERROR_CHARS = 1000

# What an executor refusal looks like when its ActionResult names no method
# (Mei's executor sets method_used only for the policy and gate refusals).
_REFUSAL_TEXT = (("Validation failed", "validation"), ("No handler for action", "unknown_tool"))


class JsonlWriter:
    """Appends one JSON object per line (LF), thread-safe. The file is created
    at once, so an empty file means 'installed, nothing recorded'."""

    def __init__(self, path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8", newline="\n"):
            pass

    def write(self, record: Dict[str, Any]) -> None:
        line = json.dumps(record, default=str, sort_keys=True) + "\n"
        with self._lock, open(self.path, "a", encoding="utf-8", newline="\n") as f:
            f.write(line)


def _jsonable(value: Any) -> Any:
    """A deep, JSON-shaped copy (what the planner logs of the same dict)."""
    try:
        return json.loads(json.dumps(value, default=str))
    except (TypeError, ValueError):
        return copy.deepcopy(value)


def _pick_data(data: Any) -> Dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    return {k: _jsonable(data[k]) for k in DATA_KEYS if k in data}


def _short(text: Any) -> Optional[str]:
    return None if text is None else str(text)[:ERROR_CHARS]


def _caller() -> Optional[str]:
    """The module that called the executor ('microplanner', 'pipeline', ...)."""
    try:
        frame = sys._getframe(2)
    except ValueError:
        return None
    spec = frame.f_globals.get("__spec__")
    name = getattr(spec, "name", None) or frame.f_globals.get("__name__") or ""   # a -m module is __main__
    return name.rsplit(".", 1)[-1] or None


def _method(result: Any, reached: bool) -> Optional[str]:
    method = getattr(result, "method_used", None)
    if reached or getattr(result, "success", False):
        return method
    if method in (None, "", "unknown"):
        error = str(getattr(result, "error", "") or "")
        for prefix, name in _REFUSAL_TEXT:
            if error.startswith(prefix):
                return name
    return method


class ToolCallRecorder:
    """Writes tool_calls.jsonl at both levels (see the module docstring).

    locate(path) -> host path to stat (identity in real mode; the trace
    runner maps a Mei path into the sandbox). case_insensitive: stat paths
    matching each segment ignoring case (mock mode on a case-sensitive host).
    """

    def __init__(self, path, *, locate: Optional[Callable[[str], Optional[str]]] = None,
                 case_insensitive: bool = False, clock: Callable[[], float] = time.time) -> None:
        self.out = JsonlWriter(path)
        self.locate = locate or (lambda p: p)
        self.case_insensitive = case_insensitive
        self.clock = clock
        self._seq = 0
        self._seq_lock = threading.Lock()
        self._local = threading.local()

    def _next(self) -> int:
        with self._seq_lock:
            self._seq += 1
            return self._seq

    def _stack(self) -> List[Dict[str, Any]]:
        stack = getattr(self._local, "stack", None)
        if stack is None:
            stack = self._local.stack = []
        return stack

    def current_execute(self) -> Optional[int]:
        """The seq of the executor call running on this thread (the confirmer records it)."""
        stack = self._stack()
        return stack[-1]["seq"] if stack else None

    def _states(self, params: Any) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        if not isinstance(params, dict):
            return out
        for key in PATH_KEYS:
            value = params.get(key)
            if isinstance(value, str) and value:
                try:
                    host = self.locate(value)
                except Exception:
                    host = None
                out[key] = path_state(host, self.case_insensitive) if host else path_state(None)
        return out

    def wrap_execute(self, fn: Callable) -> Callable:
        if getattr(fn, "__harness_recorded__", False):
            return fn

        @functools.wraps(fn)
        def execute_single_action(action, parameters, context=None, *args, **kwargs):
            seq = self._next()
            frame = {"seq": seq, "reached": False}
            params_in = _jsonable(parameters)
            caller = _caller()
            t0 = self.clock()
            stack = self._stack()
            stack.append(frame)
            try:
                result = fn(action, parameters, context, *args, **kwargs)
            except BaseException as e:
                stack.pop()
                self.out.write({"v": RECORD_VERSION, "level": "execute", "seq": seq, "t0": t0, "t1": self.clock(),
                                "tool": action, "params_in": params_in, "params": _jsonable(parameters),
                                "ok": False, "error_code": None, "error": _short(f"{type(e).__name__}: {e}"),
                                "method_used": None, "data": {}, "caller": caller,
                                "exception": _short(f"{type(e).__name__}: {e}")})
                raise
            stack.pop()
            self.out.write({"v": RECORD_VERSION, "level": "execute", "seq": seq, "t0": t0, "t1": self.clock(),
                            "tool": action, "params_in": params_in, "params": _jsonable(parameters),
                            "ok": bool(getattr(result, "success", False)),
                            "error_code": getattr(result, "error_code", None),
                            "error": _short(getattr(result, "error", None)),
                            "method_used": _method(result, frame["reached"]),
                            "data": _pick_data(getattr(result, "data", None)), "caller": caller})
            return result

        execute_single_action.__harness_recorded__ = True
        return execute_single_action

    def wrap_impl(self, name: str, fn: Callable) -> Callable:
        if getattr(fn, "__harness_recorded__", False):
            return fn

        @functools.wraps(fn)
        def impl(params, context, *args, **kwargs):
            stack = self._stack()
            parent = stack[-1] if stack else None
            if parent is not None:
                parent["reached"] = True
            seq = self._next()
            pre = self._states(params)
            t0 = self.clock()
            try:
                result = fn(params, context, *args, **kwargs)
            except BaseException as e:
                self.out.write({"v": RECORD_VERSION, "level": "impl", "seq": seq,
                                "parent": parent["seq"] if parent else None, "t0": t0, "t1": self.clock(),
                                "tool": name, "params": _jsonable(params), "ok": False, "error_code": None,
                                "error": None, "exception": _short(f"{type(e).__name__}: {e}"), "data": {},
                                "pre": pre, "post": self._states(params)})
                raise
            self.out.write({"v": RECORD_VERSION, "level": "impl", "seq": seq,
                            "parent": parent["seq"] if parent else None, "t0": t0, "t1": self.clock(),
                            "tool": name, "params": _jsonable(params),
                            "ok": bool(getattr(result, "success", False)),
                            "error_code": getattr(result, "error_code", None),
                            "error": _short(getattr(result, "error", None)), "exception": None,
                            "data": _pick_data(getattr(result, "data", None)),
                            "pre": pre, "post": self._states(params)})
            return result

        impl.__harness_recorded__ = True
        return impl

    def install(self, executor) -> "Installed":
        """Wrap the executor's execute_single_action (as an instance attribute)
        and every registered tool's impl. Returns a handle that undoes it."""
        undo: List[Callable[[], None]] = []
        had_own = "execute_single_action" in getattr(executor, "__dict__", {})
        original = executor.execute_single_action
        executor.execute_single_action = self.wrap_execute(original)
        if had_own:
            undo.append(lambda: setattr(executor, "execute_single_action", original))
        else:
            undo.append(lambda: executor.__dict__.pop("execute_single_action", None))
        for name in list(executor.list_actions()):
            spec = executor.get_tool(name)
            if spec is None or not callable(getattr(spec, "impl", None)):
                continue
            impl = spec.impl
            spec.impl = self.wrap_impl(name, impl)
            undo.append(functools.partial(setattr, spec, "impl", impl))
        return Installed(undo)


class Installed:
    def __init__(self, undo: List[Callable[[], None]]) -> None:
        self._undo = undo

    def uninstall(self) -> None:
        while self._undo:
            self._undo.pop()()


# --- the scripted confirmer ------------------------------------------------------------------------

def default_path_key(path: Any) -> Optional[str]:
    """normcase(normpath) on this OS: what 'the same path' means to Windows."""
    if not isinstance(path, str) or not path:
        return None
    return os.path.normcase(os.path.normpath(path))


def folded_path_key(path: Any) -> Optional[str]:
    """A Windows-style comparison on any OS: either slash, case ignored."""
    if not isinstance(path, str) or not path:
        return None
    return ntpath.normcase(ntpath.normpath(path.replace("/", "\\")))


def load_policy(path) -> Dict[str, Any]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return check_policy(data)


def check_policy(data: Any) -> Dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("confirm policy must be a JSON object")
    rules = data.get("approve") or []
    if not isinstance(rules, list) or not all(isinstance(r, dict) and r.get("tool") for r in rules):
        raise ValueError("confirm policy 'approve' must be a list of objects with a 'tool'")
    default = data.get("default", "denied")
    if not isinstance(default, str) or default == "approved":
        raise ValueError("confirm policy 'default' must be a decision other than 'approved'")
    for r in rules:
        count = r.get("count", 1)
        if not isinstance(count, int) or isinstance(count, bool) or count < 1:
            raise ValueError(f"confirm policy rule {r!r}: count must be a positive integer")
    return {"approve": rules, "default": default}


_RULE_META = ("tool", "count", "scope", "note")


class ScriptedConfirmer:
    """A confirmer for Mei's permission gate that answers from a policy and
    records every request (confirmations.jsonl). Approvals are used up one per
    call; nothing is approved that the policy does not name exactly."""

    def __init__(self, policy: Dict[str, Any], record_path=None, *,
                 current_call: Optional[Callable[[], Optional[int]]] = None,
                 path_key: Callable[[Any], Optional[str]] = default_path_key,
                 clock: Callable[[], float] = time.time) -> None:
        policy = check_policy(policy)
        self.rules = [dict(r) for r in policy["approve"]]
        self.remaining = [r.get("count", 1) for r in self.rules]
        self.default = policy["default"]
        self.out = JsonlWriter(record_path) if record_path else None
        self.current_call = current_call or (lambda: None)
        self.path_key = path_key
        self.clock = clock
        self._lock = threading.Lock()
        self.requests: List[Dict[str, Any]] = []

    def _matches(self, rule: Dict[str, Any], tool: Any, params: Dict[str, Any]) -> bool:
        if rule.get("tool") != tool:
            return False
        for key, want in rule.items():
            if key in _RULE_META:
                continue
            have = params.get(key)
            if key in PATH_KEYS:
                if self.path_key(have) is None or self.path_key(have) != self.path_key(want):
                    return False
            elif have != want:
                return False
        return True

    def decide(self, tool: Any, params: Any) -> Dict[str, Any]:
        p = params if isinstance(params, dict) else {}
        with self._lock:
            for i, rule in enumerate(self.rules):
                if self.remaining[i] > 0 and self._matches(rule, tool, p):
                    self.remaining[i] -= 1
                    return {"decision": "approved", "rule": i, "scope": rule.get("scope", "call"),
                            "count": 1, "remaining": self.remaining[i]}
        return {"decision": self.default, "rule": None, "scope": None, "count": None, "remaining": None}

    def __call__(self, request) -> str:
        tool = getattr(request, "tool", None)
        params = getattr(request, "params", None)
        outcome = self.decide(tool, params)
        rec = {"v": RECORD_VERSION, "t": self.clock(), "request_id": getattr(request, "request_id", None),
               "call_seq": self.current_call(), "tool": tool, "params": _jsonable(params),
               "summary": getattr(request, "summary", None), **outcome}
        self.requests.append(rec)
        if self.out is not None:
            self.out.write(rec)
        return outcome["decision"]


def make_scripted_confirmer(policy, record_path=None, recorder: Optional[ToolCallRecorder] = None,
                            **kw) -> ScriptedConfirmer:
    """policy: a dict or a path to the policy file."""
    data = policy if isinstance(policy, dict) else load_policy(policy)
    current = recorder.current_execute if recorder is not None else None
    return ScriptedConfirmer(data, record_path, current_call=current, **kw)


# --- the schema dump ----------------------------------------------------------------------------------

def schema_dump(executor, offered: Iterable[str] = (), disabled: Iterable[str] = ()) -> Dict[str, Any]:
    """tool_schemas.json (format in harness/grader/schemas.py): every registered
    tool's schema, the planner's offered catalogue, the hidden rest, and what
    policy switched off in this run."""
    tools: Dict[str, Any] = {}
    for name in sorted(executor.list_actions()):
        spec = executor.get_tool(name)
        tools[name] = _jsonable(dict(getattr(spec, "schema", None) or {}))
    names = set(tools)
    offered_set = set(offered) & names
    return {"format": SCHEMA_DUMP_FORMAT, "tools": tools, "offered": sorted(offered_set),
            "hidden": sorted(names - offered_set), "disabled": sorted(set(disabled) & names)}


def write_schema_dump(path, executor, offered: Iterable[str] = (), disabled: Iterable[str] = ()) -> Dict[str, Any]:
    data = schema_dump(executor, offered, disabled)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, indent=1, sort_keys=True)
        f.write("\n")
    return data


# --- install everything a runner asked for -------------------------------------------------------------

def install_runner_hooks(executor, *, tool_record=None, schema_dump_path=None, confirm_policy=None,
                         confirm_record=None, set_confirmer: Optional[Callable[[Any], Any]] = None,
                         offered: Iterable[str] = (), disabled: Iterable[str] = (),
                         locate=None, case_insensitive: bool = False,
                         path_key: Callable[[Any], Optional[str]] = default_path_key) -> Dict[str, Any]:
    """What a runner's harness flags ask for, and nothing when none is given:
    the executor, its tools and the confirmer are then left exactly as they were.
    Returns {"recorder", "confirmer", "installed", "schemas"} for what was done."""
    out: Dict[str, Any] = {}
    recorder = None
    if tool_record:
        recorder = ToolCallRecorder(tool_record, locate=locate, case_insensitive=case_insensitive)
        out["installed"] = recorder.install(executor)
        out["recorder"] = recorder
    if schema_dump_path:
        out["schemas"] = write_schema_dump(schema_dump_path, executor, offered, disabled)
    if confirm_policy:
        if set_confirmer is None:
            raise ValueError("confirm_policy needs set_confirmer")
        confirmer = make_scripted_confirmer(confirm_policy, confirm_record, recorder, path_key=path_key)
        set_confirmer(confirmer)
        out["confirmer"] = confirmer
    return out
