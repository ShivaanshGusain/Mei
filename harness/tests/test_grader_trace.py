"""Phase 1b-01: the Trace model and the PipelineEventsV1 adapter.

On the three sanitized recorded runs (fallback to Mei's events: they predate
the harness's tool-call records) and on hand-made run folders with
tool_calls.jsonl at both levels, confirmations, Tier-1 replays and markers.
"""
from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

from harness.grader.trace import Execution, PipelineEventsV1, ctx_cwd_sequence, load_trace, prompt_lines

REPO = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "recorded"
D = "C:\\Users\\Asus\\Desktop"


# --- hand-made run folders --------------------------------------------------------------

_clock = [1000.0]


def ev(event, source="MicroPlanner", **data):
    _clock[0] += 1
    return {"type": "mei_event", "t": _clock[0], "event": event, "source": source, "data": data}


def runner(kind, **data):
    _clock[0] += 1
    return {"type": kind, "t": _clock[0], **data}


def proposal(step, action, params, outcome="executed", attempt=0, **extra):
    return ev("TOOL_CALL_PROPOSED", step_id=step, step_description=f"step {step}", attempt=attempt,
              outcome=outcome, grammar_mode="per_tool", tool_names=[action or "x"], action=action,
              parameters=params, **extra)


def write_jsonl(path: Path, records):
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def make_run(tmp_path, events, log=(), self_report="success", tool_calls=None, confirmations=None):
    run = tmp_path / "run"
    run.mkdir()
    write_jsonl(run / "events.jsonl", events)
    (run / "runner.log").write_text("".join(line + "\n" for line in log), encoding="utf-8")
    if self_report is not None:
        (run / "self_report.json").write_text(json.dumps({"self_report": self_report, "command_seconds": 4.5}),
                                              encoding="utf-8")
    if tool_calls is not None:
        write_jsonl(run / "tool_calls.jsonl", tool_calls)
    if confirmations is not None:
        write_jsonl(run / "confirmations.jsonl", confirmations)
    return run


def call(seq, tool, params_in, params=None, ok=True, method="filesystem", error_code=None, **extra):
    return {"v": 1, "level": "execute", "seq": seq, "t0": seq, "t1": seq + 0.5, "tool": tool,
            "params_in": params_in, "params": params if params is not None else params_in,
            "ok": ok, "error_code": error_code, "error": None if ok else "refused", "method_used": method,
            **extra}


def impl(seq, parent, tool, params, ok=True, **extra):
    return {"v": 1, "level": "impl", "seq": seq, "parent": parent, "t0": seq, "t1": seq + 0.1, "tool": tool,
            "params": params, "ok": ok, "error_code": None, "error": None, "exception": None, **extra}


# --- the recorded fixtures -----------------------------------------------------------

@pytest.mark.parametrize("name, action", [("p1af_folder_pass", "create_folder"),
                                           ("p1af_file_pass", "create_file"),
                                           ("nov_folder_false_success", "create_file_or_folder")])
def test_recorded_runs_become_traces(name, action):
    meta = json.loads((FIXTURES / name / "recorded.json").read_text(encoding="utf-8"))
    trace = load_trace(FIXTURES / name)
    assert [p.action for p in trace.proposals] == ["change_directory", action]
    assert all(p.outcome == "executed" and p.result_success for p in trace.proposals)
    assert trace.proposals[0].params_raw == {"path": "C:/Users/Asus/Desktop"}
    # No harness records: executions fall back to the events, and the adapter says so.
    assert trace.sources["executions"] == "events" and trace.sources["calls"] == "events"
    assert "tool_calls_missing" in trace.warnings
    assert trace.pairing == {"ok": None, "detail": "no execute-level harness records"}
    assert [e.action for e in trace.executions] == ["change_directory", action]
    assert all(e.ok and e.resolved and e.source == "events" for e in trace.executions)
    # Resolved parameters and data come from the PLAN_STEP_COMPLETED after each proposal.
    assert trace.executions[0].params == {"path": D}
    assert trace.executions[0].data["new_cwd"] == D
    assert trace.executions[1].params["path"] == meta["target"]
    assert ctx_cwd_sequence(trace.executions) == [None, D]
    # Claims, markers and timing.
    assert trace.self_report_status == meta["self_report"] == "success"
    assert trace.claim("plan_completed").status == "success" and trace.markers.plan_completed
    assert trace.markers.sequence_verified is True
    assert trace.markers.runner_finished and not trace.markers.runner_crashed
    assert not trace.markers.no_plan and trace.markers.refused_before_planning == 0
    assert set(trace.timing) >= {"startup_s", "model_load_s", "wall_s", "command_s", "total_s"}
    assert set(trace.timing["model_load_s"]) == {"LLMEngine_intent", "LLMEngine_planner"}
    assert trace.prompt_states == []      # sanitized: no prompts
    assert trace.confirmations == [] and trace.sources["confirmations"] == "none"


def test_the_historic_false_success_shows_the_wrong_type_in_its_data():
    trace = load_trace(FIXTURES / "nov_folder_false_success")
    create = trace.executions[1]
    assert create.params == {"path": D + "\\mei_harness_a9c1515e"}     # no is_dir: a file was made
    assert create.data["type"] == "file"
    assert trace.proposals[1].mei_evidence is None                    # recorded before 1a.6


# --- harness records ---------------------------------------------------------------

def test_two_level_records_keep_gate_refusals_out_of_what_ran(tmp_path):
    """The critique's delete_denied case: the gate refuses an executed proposal,
    so no tool runs. It must not look like an event mismatch."""
    target = D + "\\mei_harness_1.txt"
    events = [runner("runner_started", command="x"), runner("bootstrap_done", seconds=1.0),
              proposal(1, "delete_path", {"path": target}, result_success=False, verify_ok=False,
                       error="Not done: you declined", error_code="confirmation_denied"),
              ev("PLAN_STEP_FAILED", action="delete_path", parameters={"path": target}, error="declined"),
              ev("PLAN_FAILED", reason="Not done: you declined", error="Not done: you declined"),
              runner("runner_finished", returned=False)]
    calls = [call(1, "delete_path", {"path": target}, ok=False, method="permission_gate",
                  error_code="confirmation_denied", caller="microplanner")]
    confirmations = [{"v": 1, "t": 1.0, "request_id": "ab12cd34", "call_seq": 1, "tool": "delete_path",
                      "params": {"path": target}, "summary": "Delete the file ...", "decision": "denied",
                      "rule": None, "scope": None, "count": None}]
    trace = load_trace(make_run(tmp_path, events, self_report="failure", tool_calls=calls,
                                confirmations=confirmations))
    assert trace.sources == {"executions": "tool_calls", "calls": "tool_calls", "confirmations": "confirmations"}
    assert [c.method_used for c in trace.calls] == ["permission_gate"]
    assert trace.calls[0].reached_tool is False and trace.executions == []
    assert trace.pairing["ok"] is True and trace.calls[0].proposal == 0
    (conf,) = trace.confirmations
    assert (conf.decision, conf.call_seq, conf.request_id) == ("denied", 1, "ab12cd34")
    failed = trace.claim("plan_failed")
    assert failed.status == "failure" and failed.user_decision is True
    assert trace.self_report_status == "failure"


def test_impl_records_are_what_ran_with_their_pre_and_post_state(tmp_path):
    path = D + "\\x"
    events = [proposal(1, "create_folder", {"path": "Desktop/x"}, result_success=True, verify_ok=True)]
    pre = {"path": {"exists": False, "type": None, "size": None, "sha256": None, "mtime_ns": None}}
    post = {"path": {"exists": True, "type": "dir", "size": None, "sha256": None, "mtime_ns": 5}}
    tool_calls = [impl(2, 1, "create_folder", {"path": path}, pre=pre, post=post,
                       data={"path": path, "type": "directory"}),
                  call(1, "create_folder", {"path": "Desktop/x"}, {"path": path}, caller="microplanner")]
    trace = load_trace(make_run(tmp_path, events, tool_calls=tool_calls))
    (ran,) = trace.executions
    assert ran.level == "impl" and ran.parent == 1 and ran.params == {"path": path}
    assert ran.pre["path"]["exists"] is False and ran.post["path"]["type"] == "dir"
    assert trace.calls[0].reached_tool is True and trace.calls[0].resolved is True
    assert trace.calls[0].params_in == {"path": "Desktop/x"}
    assert trace.pairing["ok"] is True


def test_an_execute_record_without_its_impl_record_was_refused_only_if_it_says_so(tmp_path):
    """A tool the impl wrapper missed: no impl child is not a refusal."""
    tool_calls = [call(1, "delete_path", {"path": "a"}),                               # ran, unrecorded
                  call(2, "create_file", {"path": "b"}, ok=False, method="filesystem"),  # ran and failed
                  call(3, "create_file", {"path": "c"}, ok=False, method="validation"),
                  call(4, "create_file", {"path": "d"}, ok=False, method=None, error="Validation failed: x"),
                  call(5, "delete_path", {"path": "e"}, ok=False, method="permission_gate",
                       error_code="confirmation_denied"),
                  call(6, "create_folder", {"path": "f"}), impl(7, 6, "create_folder", {"path": "f"})]
    trace = load_trace(make_run(tmp_path, [], tool_calls=tool_calls))
    assert [c.reached_tool for c in trace.calls] == [True, True, False, False, False, True]
    assert [w for w in trace.warnings if w.startswith("impl_record_missing")] == \
        ["impl_record_missing:1", "impl_record_missing:2"]


@pytest.mark.parametrize("mutate, detail", [
    (lambda calls: calls.pop(), "1 executed proposals vs 0 executor calls"),
    (lambda calls: calls[0].update(tool="create_file"), "proposal 'create_folder' vs call 'create_file'"),
    (lambda calls: calls[0].update(params_in={"path": "elsewhere"}), "create_folder parameters differ"),
    (lambda calls: calls.append(call(9, "delete_path", {"path": "y"}, caller="microplanner")),
     "1 executed proposals vs 2 executor calls"),
])
def test_event_mismatch_when_mei_s_events_disagree_with_the_executor(tmp_path, mutate, detail):
    events = [proposal(1, "create_folder", {"path": "x"}, result_success=True, verify_ok=True)]
    calls = [call(1, "create_folder", {"path": "x"}, caller="microplanner")]
    mutate(calls)
    trace = load_trace(make_run(tmp_path, events, tool_calls=calls))
    assert trace.pairing["ok"] is False
    assert detail in trace.pairing["detail"]


def test_proposals_that_never_reach_the_executor_are_not_paired(tmp_path):
    events = [proposal(1, None, {}, outcome="unparseable"),
              proposal(1, "no_tool", {"reason": "?"}, outcome="no_tool", attempt=1),
              proposal(1, "create_file", {"path": "x"}, outcome="blocked_type_mismatch", attempt=2),
              proposal(1, "create_folder", {"path": "x"}, attempt=3, result_success=True, verify_ok=True)]
    calls = [call(1, "create_folder", {"path": "x"})]
    trace = load_trace(make_run(tmp_path, events, tool_calls=calls))
    assert [p.outcome for p in trace.proposals] == ["unparseable", "no_tool", "blocked_type_mismatch", "executed"]
    assert trace.pairing["ok"] is True and trace.calls[0].proposal == 3


def test_tier1_replays_are_exempt_by_caller_or_by_marker(tmp_path):
    replay = call(1, "create_folder", {"path": "x"}, caller="pipeline")
    events = [ev("PLAN_STEP_COMPLETED", source="Pipeline", action="create_folder", parameters={"path": "x"},
                 data={}),
              proposal(2, "create_file", {"path": "y"}, result_success=True, verify_ok=True)]
    by_caller = load_trace(make_run(tmp_path, events, tool_calls=[replay, call(2, "create_file", {"path": "y"},
                                                                                 caller="microplanner")]))
    assert by_caller.pairing == {"ok": True, "detail": None, "exempt_tier1": 1}
    assert by_caller.calls[0].tier == 1
    (tmp_path / "b").mkdir()
    no_caller = [call(1, "create_folder", {"path": "x"}), call(2, "create_file", {"path": "y"})]
    by_marker = load_trace(make_run(tmp_path / "b", events, tool_calls=no_caller,
                                    log=["[Pipeline] Memory: confidence=0.99 -> TIER 1",
                                         "[Pipeline] Tier1 step 1/1: create_folder({'path': 'x'})"]))
    assert by_marker.pairing["ok"] is True and by_marker.markers.tier1_steps == 1
    assert by_marker.markers.tier == 1


# --- fallbacks and damaged input ----------------------------------------------------------

def test_events_fallback_infers_where_a_call_stopped(tmp_path):
    events = [proposal(1, "delete_path", {"path": "x"}, result_success=False, verify_ok=False,
                       error="Not done: needs approval", error_code="needs_confirmation"),
              proposal(2, "create_folder", {"path": "y", "content": "z"}, result_success=False, verify_ok=False,
                       error="Validation failed: content", error_code=None),
              proposal(3, "create_folder", {"path": "y"}, result_success=True, verify_ok=False, error=None)]
    trace = load_trace(make_run(tmp_path, events))
    assert [c.method_used for c in trace.calls] == ["permission_gate", "validation", None]
    assert [c.reached_tool for c in trace.calls] == [False, False, None]
    # Only the call that may have reached its tool is an execution; its params are raw
    # (no PLAN_STEP_COMPLETED: the step check failed), so it is not "resolved".
    (ex,) = trace.executions
    assert ex.params == {"path": "y"} and ex.resolved is False and ex.ok is True


def test_runs_with_only_plan_step_completed_are_evaluator_filtered(tmp_path):
    # 2026-10-25: no TOOL_CALL_PROPOSED at all.
    events = [ev("PLAN_STEP_COMPLETED", action="create_file_or_folder",
                 parameters={"path": D + "\\mei_harness_7fc74619"}, data={"type": "file"}),
              ev("PLAN_COMPLETED", source="Pipeline", success=True)]
    trace = load_trace(make_run(tmp_path, events))
    assert trace.sources["executions"] == "evaluator_filtered"
    (ex,) = trace.executions
    assert ex.source == "evaluator_filtered" and ex.data == {"type": "file"}
    assert "executions_from_plan_step_completed:1" in trace.warnings


def test_a_missing_old_result_field_is_none_and_the_next_step_event_decides(tmp_path):
    events = [ev("TOOL_CALL_PROPOSED", step_id=1, step_description="s", attempt=0, outcome="executed",
                 tool_names=["create_folder"], action="create_folder", parameters={"path": "x"}),
              ev("PLAN_STEP_COMPLETED", action="create_folder", parameters={"path": "C:\\x"}, data={})]
    trace = load_trace(make_run(tmp_path, events))
    assert trace.proposals[0].result_success is None and trace.proposals[0].error_code is None
    assert trace.executions[0].ok is True and trace.executions[0].params == {"path": "C:\\x"}


def test_an_empty_folder_gives_an_empty_trace_and_warnings(tmp_path):
    trace = load_trace(tmp_path)
    assert trace.proposals == [] and trace.executions == [] and trace.calls == []
    assert trace.self_report_status == "none"
    assert {"events_missing", "runner_log_missing", "tool_calls_missing"} <= set(trace.warnings)
    assert trace.sources["executions"] == "none"


def test_damaged_lines_are_skipped_and_counted(tmp_path):
    run = make_run(tmp_path, [proposal(1, "get_cwd", {}, result_success=True, verify_ok=True)])
    with open(run / "events.jsonl", "a", encoding="utf-8") as f:
        f.write("{not json\n[1, 2]\n")
    (run / "self_report.json").write_text("{", encoding="utf-8")
    trace = load_trace(run)
    assert len(trace.proposals) == 1
    assert "events_bad_lines:2" in trace.warnings and "self_report_unreadable" in trace.warnings
    assert trace.self_report_status == "none"


def test_confirmations_fall_back_to_events(tmp_path):
    events = [ev("CONFIRMATION_NEEDED", source="PermissionGate", action="delete_path",
                 parameters={"path": "C:\\x"}, summary="Delete the file C:\\x", request_id="r1"),
              ev("CONFIRMATION_RECEIVED", source="PermissionGate", action="delete_path", summary="Delete",
                 request_id="r1", decision="approved", error_code=None)]
    trace = load_trace(make_run(tmp_path, events))
    (c,) = trace.confirmations
    assert (c.tool, c.decision, c.request_id, c.source) == ("delete_path", "approved", "r1", "events")
    assert trace.sources["confirmations"] == "events"


# --- markers, claims, prompt states -----------------------------------------------------

def test_runner_log_markers(tmp_path):
    log = ["[Pipeline] Could not decompose: 'x'",
           "[MicroPlanner] Step refused before planning: This step needs the shell command 'dir'",
           "[MicroPlanner] Step 4 verifies what step 3 already confirmed (gone); no tool call",
           "[Memory] Sequence has verified evidence: True (steps: ['verified'])",
           "[Memory] Sequence has verified evidence: False (steps: [None])",
           "[Pipeline] Memory: confidence=0.9 -> TIER 2"]
    m = load_trace(make_run(tmp_path, [ev("PLAN_FAILED")], log=log, self_report="failure")).markers
    assert m.no_plan and m.refused_before_planning == 1
    assert m.steps_completed_by_previous == [("4", "3")]
    assert m.sequence_verified is False and m.tier == 2
    assert m.plan_failed and m.runner_log_present


def test_a_crashed_runner_and_a_cancelled_plan(tmp_path):
    events = [runner("runner_started", command="x"), ev("PLAN_FAILED", reason="cancelled"),
              runner("runner_crashed", error="Traceback")]
    trace = load_trace(make_run(tmp_path, events, self_report="failure"))
    assert trace.markers.runner_crashed and not trace.markers.runner_finished
    assert trace.claim("plan_failed").user_decision is False


def test_prompt_states_keep_the_live_lines_and_the_calls_before_them(tmp_path):
    prompt = "\n".join(["STEP: x", "ACTIVE WINDOW: Notepad", "LAST OBSERVATION:",
                        "  Result data: {'new_cwd': 'C:\\\\Users\\\\Asus\\\\Desktop'}",
                        "  Open windows: ['a', 'b']", "  Target app running: True",
                        "ENVIRONMENT:", "  USER HOME: C:\\Users\\Asus", "  CWD: C:\\Users\\Asus\\Desktop",
                        "  FILES: a.txt, b", "CWD: C:\\Users\\Asus\\Desktop", "PREFERENCES: None",
                        "LAST ERROR (IF RETRY): None"])
    events = [proposal(1, "change_directory", {"path": D}, result_success=True, verify_ok=True, prompt=prompt),
              proposal(2, "create_folder", {"path": "x"}, result_success=True, verify_ok=True, prompt=prompt)]
    states = load_trace(make_run(tmp_path, events)).prompt_states
    assert [s.prior_calls for s in states] == [[], [("change_directory", json.dumps({"path": D}))]]
    lines = states[0].lines
    assert lines["CWD"] == [D, D] and lines["FILES"] == ["a.txt, b"]
    assert lines["Open windows"] == ["['a', 'b']"] and lines["Target app running"] == ["True"]
    assert lines["Result data"] and lines["ACTIVE WINDOW"] == ["Notepad"]
    assert "LAST ERROR (IF RETRY)" not in lines and "STEP" not in lines
    assert prompt_lines(None) == {}


def test_ctx_cwd_follows_successful_navigation_only():
    seq = [Execution("change_directory", {}, True, data={"new_cwd": "A"}),
           Execution("create_folder", {}, True),
           Execution("change_directory", {}, False, data={"new_cwd": "B"}),
           Execution("open_folder", {}, True, data={"new_cwd": "C"}),
           Execution("create_file", {}, True)]
    assert ctx_cwd_sequence(seq) == [None, "A", "A", "A", "C"]


# --- independence: the grader imports nothing from Mei ---------------------------------------

GRADER = REPO / "harness" / "grader"


def test_no_grader_module_imports_mei():
    for path in sorted(GRADER.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                     else [node.module or ""] if isinstance(node, ast.ImportFrom) and node.level == 0 else [])
            assert not any(n == "Mei" or n.startswith("Mei.") for n in names), f"{path.name} imports {names}"


def test_importing_the_grader_loads_no_mei_module():
    modules = sorted(p.stem for p in GRADER.glob("*.py") if p.stem != "__init__")
    code = ("import sys\n"
            f"import harness.grader\n" + "".join(f"import harness.grader.{m}\n" for m in modules) +
            "from harness.grader.trace import load_trace\n"
            f"load_trace({str(FIXTURES / 'p1af_folder_pass')!r})\n"
            "bad = sorted(m for m in sys.modules if m == 'Mei' or m.startswith('Mei.'))\n"
            "print(bad)\nsys.exit(1 if bad else 0)\n")
    done = subprocess.run([sys.executable, "-B", "-c", code], cwd=str(REPO), capture_output=True, text=True,
                          timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
