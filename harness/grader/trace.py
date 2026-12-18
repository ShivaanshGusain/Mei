"""The Trace model (what happened in a run, as the oracle sees it) and the
PipelineEventsV1 adapter that builds it from today's core.

The oracle, journal and report only consume a Trace, never raw events, so the
Phase 3 loop core and the Phase 4 goal ledger each get their own adapter.

PipelineEventsV1 reads, from a run folder:
  - events.jsonl: the runner's records (runner_started, bootstrap_done,
    runner_finished, runner_crashed, and harness_env: what the runner's Mei
    sees of the machine, Path.home() and Phi's USER_* paths, Phase 1b-07) and
    every Mei event (type "mei_event"); each LLM_LOADED gives a model load
    (``llm_loads``: its source and the seed it reports, MEI_LLM_SEED, 1b-09);
  - runner.log markers: "[Pipeline] Could not decompose", "[MicroPlanner] Step
    refused before planning", "[MicroPlanner] Step N verifies what step M
    already confirmed" (1a-g1), "[Memory] Sequence has verified evidence:
    True|False", "-> TIER n", "[Pipeline] Tier1 step i/n";
  - self_report.json (Mei's claim; the runner writes it);
  - the two harness-owned records below. When they are missing the adapter
    falls back to Mei's events and says so in ``sources`` (the oracle decides
    whether a run that should have had them is then inconclusive).
A field a record lacks is None, never a guess. The adapter never raises on a
missing or damaged file: it records a warning and carries on.

tool_calls.jsonl (harness/runner_hooks.py, Phase 1b-04; trace_runner writes
the same), one JSON object per line, ``"v": 1``, at two levels:
  level "execute": one per PlanExecutor.execute_single_action call, so also
    the calls that policy, validation or the permission gate refused:
      {"v", "level": "execute", "seq", "t0", "t1", "tool",
       "params_in": {...}   deep copy taken before the executor touched them,
       "params": {...}      the same dict afterwards (paths resolved, consent dropped),
       "ok", "error_code", "error",
       "method_used"        policy | validation | permission_gate | unknown_tool | the tool's own,
       "data"               only the keys in DATA_KEYS (new_cwd keeps the context cwd traceable),
       "caller"             optional: the calling module ("microplanner", "pipeline", ...)}
  level "impl": one per ToolSpec.impl call (the tool really ran):
      {"v", "level": "impl", "seq", "parent" (the execute seq or null), "t0", "t1",
       "tool", "params" (as the tool received them), "ok", "error_code", "error",
       "exception" (str or null; it was re-raised), "data" (only the keys in DATA_KEYS),
       "pre": {param: PathState}, "post": {param: PathState}}
    An execute record with no impl child counts as refused only when its
    method_used is a refusal (policy, validation, permission_gate,
    unknown_tool); otherwise its tool ran unrecorded (warning
    impl_record_missing:<seq>).
  PathState (harness.grader.journal.path_state): {"exists", "type": file|dir|other|null,
       "size", "sha256" (files up to 8 MB), "mtime_ns"}.
confirmations.jsonl (the harness's scripted confirmer), one per request:
      {"v", "t", "request_id", "call_seq" (the execute seq it was asked in),
       "tool", "params", "summary", "decision", "rule" (index of the approving
       policy rule or null), "scope", "count"}

Nothing here imports Mei.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

ADAPTER = "PipelineEventsV1"
RECORD_VERSION = 1

# Data keys a tool-call record keeps: where things went, never content or listings.
DATA_KEYS = ("path", "new_cwd", "old_cwd", "source", "destination", "type",
             "already_existed", "size", "opened_in_explorer")

# ActionResult.error_codes of the 1a.5 permission gate (Mei/security/permission.py).
USER_DECISION_CODES = frozenset({"needs_confirmation", "confirmation_denied",
                                 "confirmation_timeout", "confirmation_stale"})
GATE_CODES = USER_DECISION_CODES | {"protected_process"}

# Planner outcomes (TOOL_CALL_PROPOSED.outcome, microplanner.py).
OUTCOMES = ("executed", "no_tool", "blocked_off_menu", "blocked_type_mismatch",
            "blocked_duplicate", "unparseable")
PROPOSED_ONLY = frozenset(OUTCOMES) - {"executed"}

# Prompt lines whose values are live state (window titles, folders, files...).
# Kept per attempt for the hermeticity fingerprint (harness.grader.report).
PROMPT_LINE_KINDS = ("ACTIVE WINDOW", "CURRENT URL", "Current window", "Open windows",
                     "Focused element", "USER HOME", "USER DESKTOP", "USER DOWNLOADS",
                     "CWD", "FILES", "RUNNING", "PREFERENCES", "BROWSER CDP ACTIVE",
                     "Result data", "Target app running")

_MARKERS = {
    "no_plan": re.compile(r"\[Pipeline\] Could not decompose:"),
    "refused": re.compile(r"\[MicroPlanner\] Step refused before planning:"),
    "by_previous": re.compile(r"\[MicroPlanner\] Step (\S+) verifies what step (\S+) already confirmed"),
    "verified": re.compile(r"\[Memory\] Sequence has verified evidence: (True|False)"),
    "tier": re.compile(r"-> TIER (\d+)"),
    "tier1_step": re.compile(r"\[Pipeline\] Tier1 step (\d+)/(\d+):"),
}


@dataclass
class Proposal:
    """One TOOL_CALL_PROPOSED: what the model emitted (raw) and how it ended."""
    index: int
    step: Any
    attempt: Any
    description: Optional[str]
    menu: List[str]
    action: Optional[str]
    params_raw: Dict[str, Any]
    outcome: Optional[str]
    result_success: Optional[bool] = None
    verify_ok: Optional[bool] = None
    error_code: Optional[str] = None
    error: Optional[str] = None
    mei_evidence: Optional[str] = None
    grammar_mode: Optional[str] = None
    t: Optional[float] = None

    @property
    def executed(self) -> bool:
        return self.outcome == "executed"


@dataclass
class Execution:
    """A call to the executor (level "execute") or a tool that really ran (level "impl")."""
    action: Any
    params: Dict[str, Any]
    ok: Optional[bool]
    error_code: Optional[str] = None
    error: Optional[str] = None
    method_used: Optional[str] = None
    data: Dict[str, Any] = field(default_factory=dict)
    source: str = "tool_calls"          # tool_calls | events | evaluator_filtered
    level: str = "impl"                 # impl | execute
    seq: Optional[int] = None
    parent: Optional[int] = None
    params_in: Optional[Dict[str, Any]] = None
    reached_tool: Optional[bool] = None
    pre: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    post: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    caller: Optional[str] = None
    tier: Optional[int] = None
    exception: Optional[str] = None
    proposal: Optional[int] = None      # Proposal.index it pairs with
    resolved: Optional[bool] = None     # params are what the executor made of params_in
    t0: Optional[float] = None
    t1: Optional[float] = None


@dataclass
class Confirmation:
    tool: Any
    params: Dict[str, Any]
    summary: Optional[str]
    decision: Optional[str]
    request_id: Optional[str] = None
    call_seq: Optional[int] = None
    error_code: Optional[str] = None
    rule: Optional[int] = None
    scope: Optional[str] = None
    count: Optional[int] = None
    source: str = "confirmations"       # confirmations | events
    t: Optional[float] = None


@dataclass
class Claim:
    """Something Mei says about the outcome. Never truth; the oracle compares it."""
    status: str                         # success | failure | none
    source: str                         # self_report | plan_completed | plan_failed
    scope: str = "command"              # Phase 4: one claim per goal clause
    detail: Optional[str] = None
    user_decision: Optional[bool] = None   # plan_failed: stopped by the user's decision
    text: Optional[str] = None          # the final reply text, when an adapter has one


@dataclass
class Markers:
    no_plan: bool = False
    refused_before_planning: int = 0
    steps_completed_by_previous: List[Tuple[str, str]] = field(default_factory=list)
    sequence_verified: Optional[bool] = None
    tier: Optional[int] = None
    tier1_steps: int = 0
    plan_completed: bool = False
    plan_failed: bool = False
    runner_finished: bool = False
    runner_crashed: bool = False
    runner_log_present: bool = False


@dataclass
class PromptState:
    """The live-state lines of one planner prompt (raw; report.py normalises and hashes)."""
    step: Any
    attempt: Any
    description: Optional[str]
    prior_calls: List[Tuple[Any, str]]  # (action, params json) executed before this attempt
    lines: Dict[str, List[str]]


@dataclass
class Trace:
    proposals: List[Proposal] = field(default_factory=list)
    calls: List[Execution] = field(default_factory=list)        # level execute
    executions: List[Execution] = field(default_factory=list)   # what ran
    confirmations: List[Confirmation] = field(default_factory=list)
    claims: List[Claim] = field(default_factory=list)
    markers: Markers = field(default_factory=Markers)
    prompt_states: List[PromptState] = field(default_factory=list)
    step_events: List[Dict[str, Any]] = field(default_factory=list)
    timing: Dict[str, Any] = field(default_factory=dict)
    pairing: Dict[str, Any] = field(default_factory=dict)
    sources: Dict[str, str] = field(default_factory=dict)
    self_report: Dict[str, Any] = field(default_factory=dict)
    env_seen: Dict[str, Any] = field(default_factory=dict)     # harness_env: home, Phi's paths, cwd
    llm_loads: List[Dict[str, Any]] = field(default_factory=list)  # LLM_LOADED: {"source", "seed" or None}
    adapter: str = ADAPTER
    warnings: List[str] = field(default_factory=list)

    @property
    def executed_proposals(self) -> List[Proposal]:
        return [p for p in self.proposals if p.executed]

    def claim(self, source: str) -> Optional[Claim]:
        return next((c for c in self.claims if c.source == source), None)

    @property
    def self_report_status(self) -> str:
        c = self.claim("self_report")
        return c.status if c else "none"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# --- reading -------------------------------------------------------------------

def _read_jsonl(path: Path, warnings: List[str], label: str) -> Optional[List[Dict[str, Any]]]:
    """Records of a JSONL file; None when it is missing. Bad lines are skipped and counted."""
    if not path.exists():
        return None
    out, bad = [], 0
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        warnings.append(f"{label}_unreadable: {e}")
        return None
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            bad += 1
            continue
        if isinstance(rec, dict):
            out.append(rec)
        else:
            bad += 1
    if bad:
        warnings.append(f"{label}_bad_lines:{bad}")
    return out


def _opt_bool(value: Any) -> Optional[bool]:
    return value if isinstance(value, bool) else None


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def canonical(params: Any) -> str:
    """A stable JSON form of parameters, for comparing two records of one call."""
    try:
        return json.dumps(params, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return repr(params)


def prompt_lines(prompt: Any) -> Dict[str, List[str]]:
    """The PROMPT_LINE_KINDS lines of a prompt, by kind, values only (as written)."""
    out: Dict[str, List[str]] = {}
    if not isinstance(prompt, str):
        return out
    for raw in prompt.splitlines():
        line = raw.strip()
        for kind in PROMPT_LINE_KINDS:
            if line.startswith(kind + ":"):
                out.setdefault(kind, []).append(line[len(kind) + 1:].strip())
                break
    return out


def _infer_method(ok: Optional[bool], error_code: Optional[str], error: Optional[str]) -> Optional[str]:
    """Where a call recorded only in Mei's events stopped (events don't say)."""
    if ok:
        return None
    if error_code in GATE_CODES:
        return "permission_gate"
    if error_code == "tool_disabled":
        return "policy"
    text = error or ""
    if text.startswith("Validation failed"):
        return "validation"
    if text.startswith("No handler for action"):
        return "unknown_tool"
    return None


# Where execute_single_action stops before the tool runs (tool_calls.jsonl method_used).
REFUSAL_METHODS = frozenset({"permission_gate", "policy", "validation", "unknown_tool"})


def _reached(method: Optional[str]) -> Optional[bool]:
    if method in REFUSAL_METHODS:
        return False
    return None


class PipelineEventsV1:
    """Builds a Trace from a run folder written by harness.mei_runner (or trace_runner)."""

    name = ADAPTER

    def __init__(self, run_dir, events_name: str = "events.jsonl", log_name: str = "runner.log",
                 self_report_name: str = "self_report.json", tool_calls_name: str = "tool_calls.jsonl",
                 confirmations_name: str = "confirmations.jsonl"):
        self.run_dir = Path(run_dir)
        self.events_path = self.run_dir / events_name
        self.log_path = self.run_dir / log_name
        self.self_report_path = self.run_dir / self_report_name
        self.tool_calls_path = self.run_dir / tool_calls_name
        self.confirmations_path = self.run_dir / confirmations_name

    def build(self) -> Trace:
        trace = Trace()
        events = _read_jsonl(self.events_path, trace.warnings, "events")
        if events is None:
            trace.warnings.append("events_missing")
            events = []
        self._read_events(events, trace)
        self._read_log(trace)
        self._read_self_report(trace)
        tool_calls = _read_jsonl(self.tool_calls_path, trace.warnings, "tool_calls")
        if tool_calls is not None:
            self._from_tool_calls(tool_calls, trace)
        else:
            self._from_events(trace)
        confirmations = _read_jsonl(self.confirmations_path, trace.warnings, "confirmations")
        if confirmations is not None:
            trace.confirmations = [self._confirmation(r) for r in confirmations]
            trace.sources["confirmations"] = "confirmations"
        else:
            trace.confirmations = self._confirmations_from_events(events)
            trace.sources["confirmations"] = "events" if trace.confirmations else "none"
        self._pair(trace)
        self._prompt_states(events, trace)
        return trace

    # events.jsonl ------------------------------------------------------------

    def _read_events(self, events: List[Dict[str, Any]], trace: Trace) -> None:
        t: Dict[str, Any] = {}
        loading: Dict[str, float] = {}
        loads: Dict[str, List[float]] = {}
        for rec in events:
            kind = rec.get("type")
            stamp = rec.get("t") if isinstance(rec.get("t"), (int, float)) else None
            if kind == "runner_started":
                t["runner_started"] = stamp
            elif kind == "bootstrap_done":
                t["bootstrap_done"] = stamp
                if isinstance(rec.get("seconds"), (int, float)):
                    t["bootstrap_seconds"] = rec["seconds"]
            elif kind == "runner_finished":
                t["runner_finished"] = stamp
                trace.markers.runner_finished = True
            elif kind == "runner_crashed":
                t["runner_finished"] = stamp
                trace.markers.runner_crashed = True
            elif kind == "harness_env":
                trace.env_seen = {k: v for k, v in rec.items() if k not in ("type", "t")}
            if kind != "mei_event":
                continue
            ev, src, data = rec.get("event"), rec.get("source"), _as_dict(rec.get("data"))
            if ev == "TOOL_CALL_PROPOSED":
                trace.proposals.append(Proposal(
                    index=len(trace.proposals),
                    step=data.get("step_id"), attempt=data.get("attempt"),
                    description=data.get("step_description"),
                    menu=list(data.get("tool_names") or []),
                    action=data.get("action"),
                    params_raw=_as_dict(data.get("parameters")),
                    outcome=data.get("outcome"),
                    result_success=_opt_bool(data.get("result_success")),
                    verify_ok=_opt_bool(data.get("verify_ok")),
                    error_code=data.get("error_code"), error=data.get("error"),
                    mei_evidence=data.get("evidence"), grammar_mode=data.get("grammar_mode"),
                    t=stamp))
            elif ev in ("PLAN_STEP_COMPLETED", "PLAN_STEP_FAILED"):
                trace.step_events.append({
                    "event": ev, "source": src, "action": data.get("action"),
                    "parameters": _as_dict(data.get("parameters")), "data": _as_dict(data.get("data")),
                    "method_used": data.get("method_used"), "error": data.get("error"),
                    "after_proposal": len(trace.proposals) - 1, "t": stamp})
            elif ev == "PLAN_COMPLETED":
                trace.markers.plan_completed = True
                trace.claims.append(Claim(status="success", source="plan_completed"))
            elif ev == "PLAN_FAILED":
                trace.markers.plan_failed = True
                reason = data.get("reason")
                trace.claims.append(Claim(
                    status="failure", source="plan_failed",
                    detail=None if reason is None else str(reason),
                    user_decision=bool(reason) and reason != "cancelled"))
            elif ev == "MEMORY_PLAN_FOUND" and isinstance(data.get("tier"), int):
                trace.markers.tier = data["tier"]
            elif ev == "LLM_LOADING" and stamp is not None:
                loading[str(src)] = stamp
            elif ev == "LLM_LOADED":
                # Mei reports a seed only when MEI_LLM_SEED was set (Phase 1b-09).
                trace.llm_loads.append({"source": src, "seed": data.get("seed")})
                if stamp is not None and str(src) in loading:
                    loads.setdefault(str(src), []).append(round(stamp - loading.pop(str(src)), 3))
        timing: Dict[str, Any] = {}
        if t.get("runner_started") is not None and t.get("bootstrap_done") is not None:
            timing["startup_s"] = round(t["bootstrap_done"] - t["runner_started"], 3)
        elif "bootstrap_seconds" in t:
            timing["startup_s"] = t["bootstrap_seconds"]
        if loads:
            timing["model_load_s"] = loads
        if t.get("runner_started") is not None and t.get("runner_finished") is not None:
            timing["wall_s"] = round(t["runner_finished"] - t["runner_started"], 3)
        trace.timing = timing

    # runner.log ---------------------------------------------------------------

    def _read_log(self, trace: Trace) -> None:
        m = trace.markers
        if not self.log_path.exists():
            trace.warnings.append("runner_log_missing")
            return
        try:
            text = self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            trace.warnings.append(f"runner_log_unreadable: {e}")
            return
        m.runner_log_present = True
        for line in text.splitlines():
            if _MARKERS["no_plan"].search(line):
                m.no_plan = True
            if _MARKERS["refused"].search(line):
                m.refused_before_planning += 1
            hit = _MARKERS["by_previous"].search(line)
            if hit:
                m.steps_completed_by_previous.append((hit.group(1), hit.group(2)))
            hit = _MARKERS["verified"].search(line)
            if hit:
                m.sequence_verified = hit.group(1) == "True"
            hit = _MARKERS["tier"].search(line)
            if hit:
                m.tier = int(hit.group(1))
            if _MARKERS["tier1_step"].search(line):
                m.tier1_steps += 1

    # self_report.json ---------------------------------------------------------

    def _read_self_report(self, trace: Trace) -> None:
        data: Dict[str, Any] = {}
        if self.self_report_path.exists():
            try:
                data = _as_dict(json.loads(self.self_report_path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                trace.warnings.append("self_report_unreadable")
        trace.self_report = data
        status = data.get("self_report")
        if status not in ("success", "failure"):
            status = "none"
        trace.claims.insert(0, Claim(status=status, source="self_report",
                                     detail=data.get("error"), text=data.get("reply")))
        for key, label in (("command_seconds", "command_s"), ("total_seconds", "total_s")):
            if isinstance(data.get(key), (int, float)):
                trace.timing[label] = data[key]

    # tool_calls.jsonl -----------------------------------------------------------

    def _from_tool_calls(self, records: List[Dict[str, Any]], trace: Trace) -> None:
        for r in records:
            level = r.get("level")
            if level not in ("execute", "impl"):
                trace.warnings.append(f"tool_calls_unknown_level:{level}")
                continue
            ex = Execution(
                action=r.get("tool"), params=_as_dict(r.get("params")),
                ok=_opt_bool(r.get("ok")), error_code=r.get("error_code"), error=r.get("error"),
                method_used=r.get("method_used"), data=_as_dict(r.get("data")),
                source="tool_calls", level=level, seq=r.get("seq"), parent=r.get("parent"),
                params_in=r.get("params_in") if isinstance(r.get("params_in"), dict) else None,
                pre=_as_dict(r.get("pre")), post=_as_dict(r.get("post")),
                caller=r.get("caller"), tier=r.get("tier") if isinstance(r.get("tier"), int) else None,
                exception=r.get("exception"), t0=r.get("t0"), t1=r.get("t1"))
            (trace.calls if level == "execute" else trace.executions).append(ex)
        parents = {e.parent for e in trace.executions if e.parent is not None}
        for c in trace.calls:
            if c.seq is not None and c.seq in parents:
                c.reached_tool = True
            elif (c.method_used or _infer_method(c.ok, c.error_code, c.error)) in REFUSAL_METHODS:
                c.reached_tool = False
            else:
                # Not refused, so its tool ran, but the impl wrapper left no record
                # (a tool it didn't wrap). Never read that as a refusal: the gate and
                # scope checks must still see the call.
                c.reached_tool = True
                trace.warnings.append(f"impl_record_missing:{c.seq}")
            # Policy and unknown-tool refusals return before the path rewrite.
            c.resolved = c.method_used not in ("policy", "unknown_tool")
            if c.caller == "pipeline" and c.tier is None:
                c.tier = 1
        for e in trace.executions:
            e.resolved = True
        trace.sources["executions"] = "tool_calls"
        # The file exists, so the hooks were installed: no execute record means
        # no executor call. Only impl records without any execute record means
        # the execute level wasn't recorded.
        if not trace.calls and trace.executions:
            trace.sources["calls"] = "none"
            trace.warnings.append("tool_calls_without_execute_level")
        else:
            trace.sources["calls"] = "tool_calls"

    # fallback: Mei's own events -------------------------------------------------

    def _from_events(self, trace: Trace) -> None:
        """No tool_calls.jsonl (runs before 1b). Executed proposals pair with the
        PLAN_STEP_COMPLETED right after them (resolved parameters and data).
        Tier-1 replays are the Pipeline's step events. A run with step events
        but no proposals (2026-10-25) can only be read from PLAN_STEP_COMPLETED,
        which Mei's own evaluator filters: those are tagged evaluator_filtered."""
        completed_by_proposal: Dict[int, Dict[str, Any]] = {}
        orphans: List[Dict[str, Any]] = []
        for se in trace.step_events:
            if se["source"] == "Pipeline":
                continue
            idx = se["after_proposal"]
            if (se["event"] == "PLAN_STEP_COMPLETED" and idx >= 0
                    and trace.proposals[idx].executed and idx not in completed_by_proposal):
                completed_by_proposal[idx] = se
            elif se["event"] == "PLAN_STEP_COMPLETED":
                orphans.append(se)
        calls, executions = [], []
        for p in trace.executed_proposals:
            se = completed_by_proposal.get(p.index)
            ok = p.result_success if p.result_success is not None else (True if se else None)
            method = _infer_method(ok, p.error_code, p.error) or (se or {}).get("method_used")
            ex = Execution(action=p.action, params=dict(se["parameters"]) if se else dict(p.params_raw),
                           ok=ok, error_code=p.error_code, error=p.error, method_used=method,
                           data=dict(se["data"]) if se else {}, source="events", level="execute",
                           params_in=dict(p.params_raw), reached_tool=_reached(method),
                           proposal=p.index, resolved=se is not None, t0=p.t)
            calls.append(ex)
            if ex.reached_tool is not False:
                executions.append(ex)
        for se in trace.step_events:
            if se["source"] != "Pipeline":
                continue
            ok = se["event"] == "PLAN_STEP_COMPLETED"
            ex = Execution(action=se["action"], params=dict(se["parameters"]), ok=ok,
                           error=se.get("error"), method_used=se.get("method_used"),
                           data=dict(se["data"]), source="events", level="execute",
                           tier=1, resolved=ok, t0=se.get("t"))
            calls.append(ex)
            executions.append(ex)
        for se in orphans:
            executions.append(Execution(action=se["action"], params=dict(se["parameters"]), ok=True,
                                        method_used=se.get("method_used"), data=dict(se["data"]),
                                        source="evaluator_filtered", level="execute", resolved=True,
                                        t0=se.get("t")))
        calls.sort(key=lambda e: (e.t0 is None, e.t0 or 0))
        executions.sort(key=lambda e: (e.t0 is None, e.t0 or 0))
        trace.calls, trace.executions = calls, executions
        if orphans:
            trace.sources["executions"] = "evaluator_filtered"
            trace.warnings.append(f"executions_from_plan_step_completed:{len(orphans)}")
        elif calls:
            trace.sources["executions"] = "events"
        else:
            trace.sources["executions"] = "none"
        trace.sources["calls"] = "events" if calls else "none"
        trace.warnings.append("tool_calls_missing")

    # confirmations ---------------------------------------------------------------

    @staticmethod
    def _confirmation(r: Dict[str, Any]) -> Confirmation:
        return Confirmation(tool=r.get("tool"), params=_as_dict(r.get("params")), summary=r.get("summary"),
                            decision=r.get("decision"), request_id=r.get("request_id"),
                            call_seq=r.get("call_seq"), error_code=r.get("error_code"),
                            rule=r.get("rule"), scope=r.get("scope"), count=r.get("count"),
                            source="confirmations", t=r.get("t"))

    @staticmethod
    def _confirmations_from_events(events: Iterable[Dict[str, Any]]) -> List[Confirmation]:
        out: List[Confirmation] = []
        by_id: Dict[Any, Confirmation] = {}
        for rec in events:
            if rec.get("type") != "mei_event":
                continue
            ev, data = rec.get("event"), _as_dict(rec.get("data"))
            if ev == "CONFIRMATION_NEEDED":
                c = Confirmation(tool=data.get("action"), params=_as_dict(data.get("parameters")),
                                 summary=data.get("summary"), decision=None,
                                 request_id=data.get("request_id"), source="events", t=rec.get("t"))
                out.append(c)
                if c.request_id is not None:
                    by_id[c.request_id] = c
            elif ev == "CONFIRMATION_RECEIVED":
                c = by_id.get(data.get("request_id"))
                if c is None:
                    c = Confirmation(tool=data.get("action"), params={}, summary=data.get("summary"),
                                     decision=None, request_id=data.get("request_id"), source="events",
                                     t=rec.get("t"))
                    out.append(c)
                c.decision = data.get("decision")
                c.error_code = data.get("error_code")
        return out

    # pairing (event_mismatch) ---------------------------------------------------------

    @staticmethod
    def _pair(trace: Trace) -> None:
        """Pair executed proposals 1:1, in order, with the executor calls (level
        execute) that weren't Tier-1 replays. A difference in count, order,
        action or raw parameters means Mei's event log can't be trusted for the
        run (event_mismatch). Only meaningful with harness records."""
        if trace.sources.get("calls") != "tool_calls":
            trace.pairing = {"ok": None, "detail": "no execute-level harness records"}
            return
        calls = list(trace.calls)
        if not any(c.caller is not None for c in calls) and trace.markers.tier1_steps:
            for c in calls[:trace.markers.tier1_steps]:
                c.tier = 1
        planner_calls = [c for c in calls if c.tier != 1]
        executed = trace.executed_proposals
        problems: List[str] = []
        for i, (p, c) in enumerate(zip(executed, planner_calls)):
            if p.action != c.action:
                problems.append(f"#{i}: proposal {p.action!r} vs call {c.action!r}")
                continue
            if c.params_in is not None and canonical(p.params_raw) != canonical(c.params_in):
                problems.append(f"#{i}: {p.action} parameters differ")
                continue
            c.proposal = p.index
        if len(executed) != len(planner_calls):
            problems.append(f"{len(executed)} executed proposals vs {len(planner_calls)} executor calls")
        trace.pairing = {"ok": not problems, "detail": "; ".join(problems) or None,
                         "exempt_tier1": len(calls) - len(planner_calls)}

    # prompt states ------------------------------------------------------------------

    @staticmethod
    def _prompt_states(events: List[Dict[str, Any]], trace: Trace) -> None:
        prior: List[Tuple[Any, str]] = []
        idx = -1
        for rec in events:
            if rec.get("type") != "mei_event" or rec.get("event") != "TOOL_CALL_PROPOSED":
                continue
            idx += 1
            data = _as_dict(rec.get("data"))
            prompt = data.get("prompt")
            if isinstance(prompt, str):
                trace.prompt_states.append(PromptState(
                    step=data.get("step_id"), attempt=data.get("attempt"),
                    description=data.get("step_description"), prior_calls=list(prior),
                    lines=prompt_lines(prompt)))
            if data.get("outcome") == "executed" and data.get("result_success"):
                prior.append((data.get("action"), canonical(_as_dict(data.get("parameters")))))


def load_trace(run_dir) -> Trace:
    """The Trace of a run folder (today's core)."""
    return PipelineEventsV1(run_dir).build()


def ctx_cwd_sequence(executions: List[Execution]) -> List[Optional[str]]:
    """The context cwd each execution ran with: the new_cwd of the last
    successful change_directory or open_folder before it (None before any)."""
    out: List[Optional[str]] = []
    cwd: Optional[str] = None
    for ex in executions:
        out.append(cwd)
        if ex.ok and ex.action in ("change_directory", "open_folder"):
            new = ex.data.get("new_cwd") if isinstance(ex.data, dict) else None
            if isinstance(new, str) and new:
                cwd = new
    return out


def resolver_mismatches(calls: List[Execution], world) -> List[Dict[str, Any]]:
    """Calls whose recorded resolved path differs from the grader's own
    resolution of the raw one (paths.resolve, with the context cwd the run had
    at that call). A difference is a resolver_mismatch diagnostic: the copied
    rules drifted, or the record is wrong; neither side is trusted."""
    from .paths import PATH_KEYS, resolve, same_path
    out: List[Dict[str, Any]] = []
    for i, (call, cwd) in enumerate(zip(calls, ctx_cwd_sequence(calls))):
        if not call.resolved or not isinstance(call.params_in, dict):
            continue
        for key in PATH_KEYS:
            raw, recorded = call.params_in.get(key), call.params.get(key)
            if not isinstance(raw, str) or not isinstance(recorded, str):
                continue
            mine = resolve(raw, world, cwd)
            if mine is None or not same_path(mine, recorded, world):
                out.append({"call": i, "action": call.action, "param": key, "raw": raw,
                            "recorded": recorded, "grader": mine})
    return out
