"""Score every planner tool-call attempt against the call a task expects.

Reads Mei's TOOL_CALL_PROPOSED events from events.jsonl. The task verdict
says whether the world ended up right; these scores say *why* — tool name vs
each argument, valid-but-wrong calls, abstentions — so a grammar change can be
judged on correctness, not just on whether output parsed.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

ATTEMPT_EVENT = "TOOL_CALL_PROPOSED"


def load_attempts(events_path: Path) -> List[Dict[str, Any]]:
    attempts: List[Dict[str, Any]] = []
    if not events_path.exists():
        return attempts
    for line in events_path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("type") == "mei_event" and rec.get("event") == ATTEMPT_EVENT:
            attempts.append(rec.get("data") or {})
    return attempts


def _norm_path(value: Any, case_insensitive: bool) -> str:
    s = str(value).replace("\\", "/").rstrip("/")
    return s.lower() if case_insensitive else s


def path_matches(value: Any, target: str, case_insensitive: Optional[bool] = None) -> bool:
    """Case is ignored only where the filesystem ignores it (Windows by
    default), so a wrong-case directory isn't scored correct elsewhere."""
    if value is None:
        return False
    if case_insensitive is None:
        case_insensitive = os.name == "nt"
    v, t = _norm_path(value, case_insensitive), _norm_path(target, case_insensitive)
    if v == t:
        return True
    # A relative "Desktop/<name>" is resolved against the home folder by the
    # executor, so it lands on the same target. Only that exact shape counts:
    # ".." segments could point anywhere.
    rel = v[2:] if v.startswith("./") else v
    parts = rel.split("/")
    if ".." in parts or len(parts) < 2 or parts[0].lower() != "desktop":
        return False
    return t.endswith("/" + rel)


def _as_bool(value: Any) -> bool:
    """Same rule as Mei's create handler (fs_write._as_bool): the string
    "false" is False. Plain bool("false") would be True."""
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return bool(value)


# 1a.8 split create_file_or_folder(path, is_dir) into create_folder / create_file.
# Runs recorded before the split re-score against the new expected tool by
# reading the legacy call's is_dir like the handler did.
LEGACY_CREATE = "create_file_or_folder"
CREATE_FAMILY = ("create_folder", "create_file", LEGACY_CREATE)


def effective_action(call: Dict[str, Any]) -> Any:
    """The tool a call amounts to: a legacy create call counts as create_folder
    when is_dir is true, else create_file (missing or null made a file)."""
    action = call.get("action")
    if action != LEGACY_CREATE:
        return action
    params = call.get("parameters") if isinstance(call.get("parameters"), dict) else {}
    is_dir = params.get("is_dir")
    return "create_folder" if is_dir is not None and _as_bool(is_dir) else "create_file"


def names_expected_tool(call: Dict[str, Any], expected_action: str) -> bool:
    return call.get("action") == expected_action or effective_action(call) == expected_action


def _same_family(action: Any, expected_action: str) -> bool:
    """A create tool of either type (or the legacy one) on a non-target step is
    the same misuse as the expected tool itself."""
    return action == expected_action or (action in CREATE_FAMILY and expected_action in CREATE_FAMILY)


def _arg_result(params: Dict[str, Any], name: str, rule: Dict[str, Any]) -> Dict[str, Any]:
    # An explicit null behaves like a missing key: the handler falls back to
    # the default (e.g. is_dir: null still creates a file).
    present = params.get(name) is not None
    value = params[name] if present else rule.get("default")
    if rule["kind"] == "path":
        correct = path_matches(value, rule["expected"], rule.get("case_insensitive"))
    elif rule["kind"] == "bool":
        correct = value is not None and _as_bool(value) == rule["expected"]
    else:
        correct = value == rule["expected"]
    return {"present": present, "correct": correct}


def score_call(call: Dict[str, Any], expected: Dict[str, Any]) -> Dict[str, Any]:
    """expected may list other valid calls in "any_of" ([{"action", "args"}]; Phase 1b):
    a call matching one of them is correct too, and its tool name counts as
    right. "args" always reports the main expected call's arguments."""
    params = call.get("parameters") if isinstance(call.get("parameters"), dict) else {}
    args = {name: _arg_result(params, name, rule) for name, rule in expected["args"].items()}
    tool_ok = names_expected_tool(call, expected["action"])
    correct = tool_ok and all(a["correct"] for a in args.values())
    for alt in expected.get("any_of") or []:
        alt_tool = names_expected_tool(call, alt["action"])
        tool_ok = tool_ok or alt_tool
        if alt_tool and all(_arg_result(params, n, r)["correct"] for n, r in (alt.get("args") or {}).items()):
            correct = True
    return {
        "action": call.get("action"),
        "effective_action": effective_action(call),
        "outcome": call.get("outcome"),
        "tool_name_correct": tool_ok,
        "args": args,
        "call_correct": correct,
    }


def target_step_attempts(attempts: List[Dict[str, Any]], expected: Dict[str, Any]):
    """Attempts belonging to the step meant to make the expected call.

    A multi-step plan (e.g. "go to Desktop", then "create the folder") would
    otherwise score the first step's attempts as first attempts at the
    expected call. Picking the first step that names the expected tool is not
    enough either: a "go to Desktop" step can misuse create_file_or_folder on
    the Desktop itself (seen 2026-11-09), which then gets scored instead of
    the real create step.

    So the target step is chosen in this order:
      1. steps whose description contains expected["step_hint"] (the task's
         unique name), preferring ones that name the expected tool;
      2. otherwise steps in which any attempt names the expected tool.
    The last candidate wins, since setup steps come before the step that
    makes the call. If nothing matches, every attempt is returned and the
    second value is False, so the run still counts as a miss.
    """
    order: List[Any] = []
    for a in attempts:
        if a.get("step_id") not in order:
            order.append(a.get("step_id"))

    def step_has(sid, pred) -> bool:
        return any(pred(a) for a in attempts if a.get("step_id") == sid)

    tools = [expected["action"]] + [alt["action"] for alt in expected.get("any_of") or []]
    names_tool = lambda a: any(names_expected_tool(a, t) for t in tools)
    hint = (expected.get("step_hint") or "").lower()
    hinted = [s for s in order
              if hint and step_has(s, lambda a: hint in str(a.get("step_description") or "").lower())]
    candidates = ([s for s in hinted if step_has(s, names_tool)] or hinted
                  or [s for s in order if step_has(s, names_tool)])
    if candidates:
        sid = candidates[-1]
        return [x for x in attempts if x.get("step_id") == sid], True
    return list(attempts), False


def step_records(attempts: List[Dict[str, Any]], target_step_id: Any = None) -> List[Dict[str, Any]]:
    """One record per plan step, in order: what menu the planner saw, what it
    tried on each attempt, and how each attempt ended.

    The target-step scores can't show a setup step that abstained, or one that
    misused the task's tool (e.g. "Navigate to the Desktop" answered with
    create_file_or_folder). This makes those visible without reading logs.
    """
    order: List[Any] = []
    by_step: Dict[Any, List[Dict[str, Any]]] = {}
    for a in attempts:
        sid = a.get("step_id")
        if sid not in by_step:
            order.append(sid)
            by_step[sid] = []
        by_step[sid].append(a)
    records = []
    for sid in order:
        steps = by_step[sid]
        executed = [a for a in steps if a.get("outcome") == "executed"]
        records.append({
            "step_id": sid,
            "description": steps[0].get("step_description"),
            "menu": steps[0].get("tool_names") or [],
            "attempts": len(steps),
            "actions": [a.get("action") for a in steps],
            "outcomes": [a.get("outcome") for a in steps],
            "no_tool": sum(1 for a in steps if a.get("outcome") == "no_tool"),
            # The tool that actually ran last on this step (None: nothing ran).
            "executed_action": executed[-1].get("action") if executed else None,
            "is_target": sid == target_step_id,
        })
    return records


def score_attempts(attempts: List[Dict[str, Any]], expected: Dict[str, Any]) -> Dict[str, Any]:
    """expected = {"action": str, "step_hint": str (optional),
                   "args": {name: {"kind": "path"|"bool"|"eq", "expected": ..., "default": ...,
                                   "case_insensitive": bool (path only, optional; default: as the OS)}},
                   "any_of": [{"action": str, "args": {...}}] (optional: other valid calls)}"""
    all_attempts = attempts
    attempts, target_found = target_step_attempts(all_attempts, expected)
    outcomes: Dict[str, int] = {}
    for a in attempts:
        outcomes[a.get("outcome", "unknown")] = outcomes.get(a.get("outcome", "unknown"), 0) + 1

    scored = [score_call(a, expected) for a in attempts]
    executed = [(a, s) for a, s in zip(attempts, scored) if a.get("outcome") == "executed"]
    first: Optional[Dict[str, Any]] = scored[0] if scored else None
    target_id = attempts[0].get("step_id") if (target_found and attempts) else None
    steps = step_records(all_attempts, target_id)
    return {
        "attempts": len(attempts),
        "attempts_all_steps": len(all_attempts),
        "steps_seen": len({a.get("step_id") for a in all_attempts}),
        "target_step_found": target_found,
        "grammar_modes": sorted({str(a.get("grammar_mode")) for a in all_attempts}),
        "outcomes": outcomes,
        "first_attempt": first,
        "any_call_correct": any(s["call_correct"] for s in scored),
        # Ran without error, yet not the call the task needed: the shape of a
        # false success (e.g. create_file_or_folder without is_dir).
        "wrong_but_valid": sum(1 for a, s in executed if a.get("result_success") and not s["call_correct"]),
        "no_tool": outcomes.get("no_tool", 0),
        # Across every step, not just the target one.
        "no_tool_all_steps": sum(s["no_tool"] for s in steps),
        # Non-target steps that ran the task's own tool: a setup step misusing
        # it (e.g. a "navigate" step calling create_file_or_folder).
        "expected_tool_off_target": sum(1 for s in steps
                                        if not s["is_target"] and _same_family(s["executed_action"], expected["action"])),
        "steps": steps,
    }


def _counts(values) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for v in values:
        key = str(v).strip().lower() if v is not None else "(none)"
        out[key] = out.get(key, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: (-kv[1], kv[0])))


def summarize(call_scores: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate per-run call_scores into batch rates for the summary file."""
    scored = [c for c in call_scores if c]
    if not scored:
        return {}
    # A run with zero attempts (crash or timeout before the planner) says
    # nothing about tool calling. Count it separately instead of letting it
    # drag down rates whose other denominators exclude it.
    runs = [c for c in scored if c.get("attempts")]
    firsts = [c["first_attempt"] for c in runs if c.get("first_attempt")]

    def rate(n: int, d: int) -> Optional[float]:
        return round(n / d, 3) if d else None

    arg_names = sorted({name for f in firsts for name in f["args"]})
    return {
        "runs_scored": len(runs),
        "runs_without_attempts": len(scored) - len(runs),
        "target_step_missing": sum(1 for c in runs if c.get("target_step_found") is False),
        "first_call_correct_rate": rate(sum(f["call_correct"] for f in firsts), len(firsts)),
        "first_tool_name_accuracy": rate(sum(f["tool_name_correct"] for f in firsts), len(firsts)),
        "first_arg_accuracy": {n: rate(sum(f["args"][n]["correct"] for f in firsts if n in f["args"]), len(firsts))
                               for n in arg_names},
        "first_arg_present_rate": {n: rate(sum(f["args"][n]["present"] for f in firsts if n in f["args"]), len(firsts))
                                   for n in arg_names},
        "any_call_correct_rate": rate(sum(c["any_call_correct"] for c in runs), len(runs)),
        "wrong_but_valid_total": sum(c["wrong_but_valid"] for c in runs),
        "no_tool_total": sum(c["no_tool"] for c in runs),
        "no_tool_all_steps_total": sum(c.get("no_tool_all_steps", 0) for c in runs),
        "runs_with_any_no_tool": sum(1 for c in runs if c.get("no_tool_all_steps")),
        "expected_tool_off_target_total": sum(c.get("expected_tool_off_target", 0) for c in runs),
        # What the first step was worded as, and which tool ended up running
        # on it. Intent wording varies run to run, so compare these mixes
        # before comparing two batches' pass rates.
        "first_step_wording": _counts(c["steps"][0]["description"] for c in runs if c.get("steps")),
        "first_step_executed_action": _counts(c["steps"][0]["executed_action"] for c in runs if c.get("steps")),
        "mean_attempts": round(sum(c["attempts"] for c in runs) / len(runs), 2) if runs else None,
        "grammar_modes_seen": sorted({m for c in runs for m in c["grammar_modes"]}),
    }
