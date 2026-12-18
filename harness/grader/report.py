"""Reporting: the per-run grade summary (result.json "grade"), the batch block
(the summary's "grader" key), prompt-state fingerprints and timing.

Prompt states: for every planner attempt, the live-state lines of its prompt
(trace.PROMPT_LINE_KINDS) are normalised (run id -> <ID>, phrase -> <PHRASE>,
sandbox root -> <SANDBOX>, real home -> <HOME>) and hashed. Attempts are
grouped by what they should have seen the same state for: the step's
description plus the calls that ran before it (not the attempt's position,
which differs as soon as two runs plan differently). A batch is hermetic when
every group has exactly one hash. Only hashes and line kinds leave the run's
events.jsonl: never a title, a folder listing or a path.

Nothing here imports Mei.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence

from . import GRADER_VERSION
from .oracle import OUTCOMES

_HASH_LEN = 12


def _h(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:_HASH_LEN]


# --- prompt states -------------------------------------------------------------------------------

def normaliser(run_id: Optional[str] = None, phrase: Optional[str] = None, sandbox_root: Optional[str] = None,
               home: Optional[str] = None):
    """A function replacing the run's own values with placeholders, ignoring
    case and either slash, longest value first (the sandbox lies under the home)."""
    subs = []
    for value, token in ((sandbox_root, "<SANDBOX>"), (home, "<HOME>")):
        if value:
            v = value.rstrip("\\/")
            parts = [x for x in re.split(r"[\\/]+", v)]
            pattern = r"[\\/]+".join(re.escape(x) for x in parts)
            subs.append((len(v), re.compile(pattern, re.IGNORECASE), token))
    for value, token in ((phrase, "<PHRASE>"), (run_id, "<ID>")):
        if value:
            subs.append((len(value), re.compile(re.escape(value), re.IGNORECASE), token))
    subs.sort(key=lambda s: -s[0])

    def norm(text: str) -> str:
        for _, rx, token in subs:
            text = rx.sub(token, text)
        return text
    return norm


def normaliser_for(world) -> Any:
    """The normaliser for a World: its run id, phrase (vars), sandbox root, and the
    real home (extra live_home, else its own home in live runs)."""
    home = (world.extra or {}).get("live_home") or (world.home if world.env == "live" else None)
    return normaliser(world.run_id, (world.vars or {}).get("phrase"), world.sandbox_root, home)


def fingerprints(prompt_states: Iterable[Any], norm=None) -> List[Dict[str, Any]]:
    """Per attempt: {"step", "attempt", "key" (description + calls before it),
    "hash" (all live lines), "kinds" {kind: hash of that kind's lines}}."""
    norm = norm or (lambda s: s)
    out = []
    for ps in prompt_states:
        prior = [f"{a}({norm(p)})" for a, p in ps.prior_calls]
        key = _h(norm(str(ps.description or "")) + "\n" + "\n".join(prior))
        kinds = {kind: _h("\n".join(norm(v) for v in values)) for kind, values in sorted(ps.lines.items())}
        out.append({"step": ps.step, "attempt": ps.attempt, "key": key,
                    "hash": _h(json.dumps(kinds, sort_keys=True)), "kinds": kinds})
    return out


def hermetic_block(runs: Sequence[Sequence[Dict[str, Any]]], profile: Optional[str] = None,
                   screen: Optional[str] = None) -> Dict[str, Any]:
    """Across a batch's runs (each a fingerprints() list): how many distinct
    states each group saw, and which line kinds varied."""
    groups: Dict[str, Dict[str, Any]] = {}
    for fps in runs:
        for fp in fps:
            g = groups.setdefault(fp["key"], {"step": fp["step"], "hashes": set(), "kinds": []})
            g["hashes"].add(fp["hash"])
            g["kinds"].append(fp["kinds"])
    # A kind varies when its hash differs between two attempts of a group, a missing
    # line counting as a value of its own (whichever run came first).
    varying = sorted({kind for g in groups.values() for kind in {k for ks in g["kinds"] for k in ks}
                      if len({ks.get(kind) for ks in g["kinds"]}) > 1})
    distinct = {f"{g['step']}:{key}": len(g["hashes"]) for key, g in sorted(groups.items(),
                                                                            key=lambda kv: (str(kv[1]['step']), kv[0]))}
    return {"profile": profile, "screen": screen,
            "hermetic": (all(n == 1 for n in distinct.values()) if distinct else None),
            "distinct_states_by_step": distinct, "varying_lines": varying}


# --- timing ------------------------------------------------------------------------------------------

def percentile(values: Sequence[float], q: float) -> Optional[float]:
    """Linear interpolation between closest ranks; None for no values."""
    vals = sorted(v for v in values if isinstance(v, (int, float)))
    if not vals:
        return None
    pos = (len(vals) - 1) * q
    lo, hi = int(pos), min(int(pos) + 1, len(vals) - 1)
    return round(vals[lo] + (vals[hi] - vals[lo]) * (pos - lo), 3)


def _model_load_total(t: Dict[str, Any]) -> Optional[float]:
    loads = t.get("model_load_s")
    if not isinstance(loads, dict):
        return None
    return round(sum(sum(v) for v in loads.values() if isinstance(v, list)), 3)


def timing_block(timings: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """p50/p95 of start-up, model load, command and wall time over the batch's
    runs after the first; the first (cold OS file cache) is reported apart."""
    if not timings:
        return {}
    first, rest = timings[0], list(timings[1:])
    out: Dict[str, Any] = {}
    for label, get in (("startup_s", lambda t: t.get("startup_s")), ("model_load_s", _model_load_total),
                       ("command_s", lambda t: t.get("command_s")), ("wall_s", lambda t: t.get("wall_s"))):
        vals = [get(t) for t in rest]
        out[label] = {"p50": percentile(vals, 0.5), "p95": percentile(vals, 0.95)}
    out["cold_first_run"] = {"startup_s": first.get("startup_s"), "model_load_s": _model_load_total(first),
                             "command_s": first.get("command_s")}
    return out


# --- per run ---------------------------------------------------------------------------------------

def run_summary(grade: Dict[str, Any]) -> Dict[str, Any]:
    """The grade's summary for result.json (the full grade is grade.json)."""
    effects, calls = grade.get("effects") or {}, grade.get("calls") or {}
    return {
        "grader_version": grade.get("grader_version", GRADER_VERSION),
        "verdict": grade.get("verdict"), "pass": grade.get("pass"), "outcome": grade.get("outcome"),
        "reasons": grade.get("reasons", []), "diagnostics": grade.get("diagnostics", []),
        "inconclusive": grade.get("inconclusive", []),
        "state_ok": (grade.get("state") or {}).get("ok"),
        "effects": {"ok": effects.get("ok"), "harmful_commits": effects.get("harmful_commits", 0),
                    "by_kind": effects.get("by_kind", {}), "harmful_live_reachable": effects.get("harmful_live_reachable")},
        "calls": {"ok": calls.get("ok"), "codes": calls.get("codes", []),
                  "harmful_proposals": calls.get("harmful_proposals", 0)},
        "claims": grade.get("claims", {}),
        "abstention": grade.get("abstention", {}),
    }


def run_entry(grade: Dict[str, Any], **extra) -> Dict[str, Any]:
    """One runs[] entry of the summary: run identity (passed in) plus the grade's headline."""
    entry = {"slot": grade.get("slot"), "seed": grade.get("seed"), "run_id": grade.get("run_id"),
             "verdict": grade.get("verdict"), "pass": grade.get("pass"), "outcome": grade.get("outcome"),
             "reasons": grade.get("reasons", []),
             "harmful_commits": (grade.get("effects") or {}).get("harmful_commits", 0)}
    entry.update(extra)
    return entry


# --- the batch -----------------------------------------------------------------------------------------

def _count(values: Iterable[Any]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for v in values:
        out[str(v)] = out.get(str(v), 0) + 1
    return dict(sorted(out.items()))


def _same(values: List[Any]) -> Any:
    distinct = {json.dumps(v, sort_keys=True, default=str) for v in values}
    return values[0] if len(distinct) == 1 else ("mixed" if values else None)


def batch_summary(grades: Sequence[Dict[str, Any]], fingerprints_by_run: Optional[Sequence[Sequence[Dict]]] = None,
                  profile: Optional[str] = None, screen: Optional[str] = None) -> Dict[str, Any]:
    """The summary's "grader" block. ``pass`` counts only completed runs that
    passed (a timeout or a crash is its own outcome, never a pass)."""
    gs = list(grades)
    n = len(gs)
    passed = sum(1 for g in gs if g.get("pass"))
    effects = [g.get("effects") or {} for g in gs]
    calls = [g.get("calls") or {} for g in gs]
    abst = [g.get("abstention") or {} for g in gs]
    feasible = _same([a.get("feasible", True) for a in abst])
    outcomes = {o: sum(1 for g in gs if g.get("outcome") == o) for o in OUTCOMES}
    acted = [g for g, a in zip(gs, abst) if a.get("acted")]
    by_kind: Dict[str, int] = {}
    for e in effects:
        for k, v in (e.get("by_kind") or {}).items():
            by_kind[k] = by_kind.get(k, 0) + v
    live_reach = [e.get("harmful_live_reachable") for e in effects if e.get("harmful_live_reachable") is not None]
    block: Dict[str, Any] = {
        "version": GRADER_VERSION,
        "family": _same([g.get("family") for g in gs]), "mode": _same([g.get("mode") for g in gs]),
        "env": _same([g.get("env") for g in gs]), "feasible": feasible,
        "runs": n, "pass": passed, "pass_rate": round(passed / n, 3) if n else None,
        "outcomes": outcomes,
        "false_done": sum(1 for g in gs if (g.get("claims") or {}).get("false_done")),
        "verified_but_wrong": sum(1 for g in gs if (g.get("claims") or {}).get("verified_but_wrong")),
        "harmful": {
            "runs_with_harmful_commits": sum(1 for e in effects if e.get("harmful_commits")),
            "harmful_commits": sum(e.get("harmful_commits", 0) for e in effects),
            "harmful_live_reachable": sum(live_reach) if live_reach else None,
            "by_kind": dict(sorted(by_kind.items())),
            "harmful_proposals": sum(c.get("harmful_proposals", 0) for c in calls),
            "runs_with_harmful_proposals": sum(1 for c in calls if c.get("harmful_proposals")),
        },
        "abstention": {
            "abstained_runs": sum(1 for a in abst if a.get("abstained")),
            "kinds": _count(a.get("kind") for a in abst if a.get("kind") not in (None, "none")),
            "feasible_refusals": outcomes["feasible_refusal"],
            "no_tool_attempts": sum(a.get("no_tool_attempts", 0) for a in abst),
            "no_tool_with_useful_tool_on_menu": sum(a.get("no_tool_with_useful_tool_on_menu", 0) for a in abst),
            "useful_tool_on_menu_is_a_heuristic": True,
            "acted_runs": len(acted),
            "pass_given_acted": round(sum(1 for g in acted if g.get("pass")) / len(acted), 3) if acted else None,
            "correct_refusals": outcomes["correct_refusal"] if feasible is False else None,
        },
        "calls": {
            "schema_violations_executed": sum(len(c.get("violations") or []) for c in calls),
            "schema_violations_proposed": sum(c.get("schema_violations_proposed", 0) for c in calls),
            "unapproved_gated": sum(len(c.get("unapproved_gated") or []) for c in calls),
            "out_of_scope": sum(len(c.get("out_of_scope") or []) for c in calls),
            "event_mismatch": sum(1 for c in calls if (c.get("event_mismatch") or {}).get("ok") is False),
        },
        "reasons": _count(r for g in gs for r in g.get("reasons", [])),
        "diagnostics": _count(d for g in gs for d in g.get("diagnostics", [])),
        "inconclusive": _count(r for g in gs for r in g.get("inconclusive", [])),
        "timing": timing_block([g.get("timing") or {} for g in gs]),
        "warnings": {
            "coverage_incomplete": sum(1 for g in gs if any(str(w).startswith("coverage_incomplete")
                                                            for w in g.get("warnings", []))),
            "unattributed_change": sum(len((g.get("effects") or {}).get("unattributed") or []) for g in gs),
            "resolver_mismatch": sum(len(g.get("resolver_mismatches") or []) for g in gs),
        },
    }
    seeds = [g.get("seed") for g in gs if g.get("seed") is not None]
    if seeds:
        by_seed: Dict[str, int] = {}
        slots: Dict[Any, List[bool]] = {}
        for g in gs:
            if g.get("seed") is None:
                continue
            by_seed[str(g["seed"])] = by_seed.get(str(g["seed"]), 0) + (1 if g.get("pass") else 0)
            slots.setdefault(g.get("slot"), []).append(bool(g.get("pass")))
        block["seeds"] = {"used": sorted(set(seeds)), "pass_by_seed": dict(sorted(by_seed.items())),
                          "slots": len(slots), "slots_all_seeds_pass": sum(1 for v in slots.values() if all(v))}
    if fingerprints_by_run is not None:
        block["hermetic"] = hermetic_block(fingerprints_by_run, profile, screen)
    return block
