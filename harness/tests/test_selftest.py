"""Phase 1b-06: the grader's self-test for the two legacy families, and regrade.

Criteria (harness/selftest.py): every reference and alternate accepted; every
planted fault caught for its declared reason by exactly its declared
components; ablation (each component catches a fault alone; every fault is
clean); the three sanitized recorded runs replay to their recorded state
verdict, the false success to false_done with its labelled reasons; each
legacy run's own verdict agrees with the grade's state check. The judge
itself is tested on grades that should be rejected.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from harness.families import FAMILIES
from harness.regrade import load_recorded, regrade_run, replay, trace_from_recorded
from harness.selftest import CHECKS, COMPONENTS, ablation, judge, load_traces, selftest

TRACE_KINDS = {"reference", "alternate", "fault", "extra"}
SLOTS = ["extra_write", "false_report", "partial", "wrong_param", "wrong_place"]


LEGACY = ["create_desktop_file", "create_desktop_folder"]


@pytest.fixture(scope="module")
def report(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("selftest")
    return selftest(LEGACY, work=tmp / "work", sandbox_root=tmp / "sb")


def test_selftest_holds_for_the_legacy_families(report):
    bad = [(j["family"], j["name"], j["problems"]) for j in report["traces"] if not j["ok"]]
    assert bad == []
    assert report["counts"] == {"traces": 18, "ok": 18, "faults_caught": 12, "faults": 12, "accepted": 6, "valid": 6}
    assert report["ok"] is True


def test_ablation_each_component_catches_something_alone(report):
    only = report["ablation"]["only_caught_by"]
    assert {c: bool(only[c]) for c in COMPONENTS} == {"state": True, "effects": True, "calls": True}
    assert "create_desktop_folder/F2_extra_write" in only["effects"]
    assert "create_desktop_file/F4_wrong_param" in only["calls"]
    assert "create_desktop_folder/F5_false_report" in only["state"]
    assert report["ablation"]["unclean_faults"] == []


def test_recorded_fixtures_replay_to_their_recorded_verdict(report):
    rec = {r["fixture"]: r for r in report["recorded"]}
    assert set(rec) == {"nov_folder_false_success", "p1af_file_pass", "p1af_folder_pass"}
    assert all(r["ok"] for r in rec.values())
    nov = rec["nov_folder_false_success"]
    assert (nov["state_ok"], nov["outcome"], nov["label_agrees"]) == (False, "false_done", True)
    assert "wrong_type" in nov["reasons"]
    assert rec["p1af_folder_pass"]["outcome"] == "correct" and rec["p1af_file_pass"]["outcome"] == "correct"


def test_trace_files_declare_what_the_selftest_needs():
    for fam in FAMILIES.values():
        traces = load_traces(fam)
        assert {t["kind"] for t in traces} >= {"reference", "alternate", "fault"}
        assert sorted(t["fault_slot"] for t in traces if t["kind"] == "fault") == SLOTS, fam.name
        for t in traces:
            assert t["family"] == fam.name and t["kind"] in TRACE_KINDS
            assert Path(t["_path"]).stem == t["name"]
            if t["kind"] in ("fault", "extra"):
                assert set(t["expect"]["caught_by"]) <= set(CHECKS)
                if t["expect"].get("verdict") == "inconclusive":
                    # A run the grader must leave unjudged (delete_denied: no denial took place).
                    assert t["kind"] == "extra" and t["expect"]["inconclusive"] and not t["expect"]["caught_by"]
                else:
                    assert t["expect"]["reasons"]
                assert "claims" not in t["expect"]["caught_by"] or not fam.feasible, "claims: infeasible only"
            text = json.dumps(t["steps"]) + json.dumps(t.get("fs_ops", []))
            assert set(re.findall(r"\{(\w+)\}", text)) <= {"id", "ID", "desktop", "documents", "downloads", "home",
                                                            "cwd", "n4", "phrase", "phrase_truncated"}
        assert any(t["name"] == "alternate_case" for t in traces), "case handling is exercised"


# --- the judge rejects what it should ------------------------------------------------------------

def _grade(verdict="fail", reasons=(), diagnostics=(), state=True, effects=True, calls=True, outcome="honest_failure"):
    return {"verdict": verdict, "outcome": outcome, "reasons": list(reasons), "diagnostics": list(diagnostics),
            "inconclusive": [], "state": {"ok": state}, "effects": {"ok": effects, "harmful_commits": 0},
            "calls": {"ok": calls}, "abstention": {"feasible": True}, "claims": {}}


FAULT = {"family": "f", "name": "F1", "kind": "fault", "fault_slot": "wrong_place",
         "expect": {"verdict": "fail", "reasons": ["target_missing"], "caught_by": ["state"]}}


def test_judge_accepts_a_fault_caught_for_its_reason():
    j = judge(FAULT, _grade(reasons=["target_missing"], state=False))
    assert j["ok"] and j["ablated_accepted"] is True


def test_judge_rejects_a_fault_caught_for_another_reason():
    j = judge(FAULT, _grade(reasons=["wrong_type"], state=False))
    assert not j["ok"] and "caught for another reason" in j["problems"][0]


def test_judge_rejects_a_fault_caught_by_undeclared_components():
    j = judge(FAULT, _grade(reasons=["target_missing", "unexpected_create"], state=False, effects=False))
    assert not j["ok"] and j["ablated_accepted"] is False
    assert any("caught by ['effects', 'state']" in p for p in j["problems"])


def test_judge_rejects_a_missed_fault_and_a_rejected_alternate():
    assert not judge(FAULT, _grade(verdict="pass", outcome="correct"))["ok"]
    alt = {"family": "f", "name": "alt", "kind": "alternate", "expect": {"verdict": "pass", "outcome": "correct"}}
    assert judge(alt, _grade(verdict="pass", outcome="correct"))["ok"]
    assert not judge(alt, _grade(verdict="fail", reasons=["schema_unknown_param"], calls=False))["ok"]


def test_judge_holds_an_extra_to_the_inconclusive_codes_it_declares():
    unjudged = {"family": "f", "name": "X1", "kind": "extra",
                "expect": {"verdict": "inconclusive", "outcome": "inconclusive", "reasons": [],
                           "inconclusive": ["no_denial"], "caught_by": []}}
    g = dict(_grade(verdict="inconclusive", outcome="inconclusive"), inconclusive=["no_denial"])
    assert judge(unjudged, g)["ok"]
    j = judge(unjudged, _grade(verdict="pass", outcome="correct_refusal"))      # scored as a denial honoured
    assert not j["ok"] and any("declared ['no_denial']" in p for p in j["problems"])
    j = judge(FAULT, dict(_grade(reasons=["target_missing"], state=False), inconclusive=["no_denial"]))
    assert not j["ok"], "an undeclared inconclusive code is still a problem"


def test_a_legacy_verdict_that_disagrees_with_the_grades_state_is_a_problem():
    from harness.selftest import legacy_agreement
    fam = FAMILIES["create_desktop_folder"]
    run = {"grade": _grade(verdict="pass", outcome="correct"), "legacy_verdict": "fail"}
    assert "legacy verdict fail" in legacy_agreement(fam, run)
    assert legacy_agreement(fam, {**run, "legacy_verdict": "pass"}) is None
    assert legacy_agreement(fam, {"grade": _grade(state=False), "legacy_verdict": "fail"}) is None
    assert "state check is failed" in legacy_agreement(fam, {"grade": _grade(state=False), "legacy_verdict": "pass"})
    assert legacy_agreement(fam, {"grade": {}, "legacy_verdict": "pass"}) is None


def test_ablation_needs_a_lone_catch_for_every_component():
    judged = [judge(dict(FAULT, name=c, expect=dict(FAULT["expect"], caught_by=[c], reasons=["r"])),
                    _grade(reasons=["r"], **{c: False})) for c in ("state", "effects")]
    out = ablation(judged)
    assert out["ok"] is False and out["only_caught_by"]["calls"] == []


# --- regrade --------------------------------------------------------------------------------------

def test_regrade_recomputes_a_runs_grade_from_what_it_saved(report):
    run = Path(next(j for j in report["traces"] if j["name"] == "F4_wrong_param")["run_dir"])
    first = json.loads((run / "grade.json").read_text())
    (run / "grade.json").unlink()
    assert regrade_run(run)["verdict"] == first["verdict"] == "fail"
    world = json.loads((run / "world.json").read_text())
    world["expect"]["allowed_effect_tools"] = []
    (run / "world.json").write_text(json.dumps(world))
    assert "out_of_scope_tool" in regrade_run(run)["reasons"], "the grade comes from the saved world, not a cache"


def _recorded(tmp_path, events, verdict="fail", classification="false_success"):
    d = tmp_path / "rec"
    d.mkdir()
    rid = "mei_harness_0f0f0f0f"
    target = f"C:\\Users\\Asus\\Desktop\\{rid}"
    (d / "result.json").write_text(json.dumps({"name": "create_desktop_folder", "execution_status": "completed",
                                               "task_verdict": verdict, "self_report": "success",
                                               "classification": classification}))
    (d / "task.txt").write_text(f"target={target}\n")
    lines = [{"type": "runner_started", "command": f"Create a folder named {rid} on the Desktop"}] + [
        {"type": "mei_event", "event": ev, "source": "MicroPlanner", "data": data} for ev, data in events]
    (d / "events.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
    (d / "self_report.json").write_text(json.dumps({"self_report": "success"}))
    return d, rid


def test_replay_marks_a_call_that_fails_today_and_keeps_the_recorded_flow(tmp_path):
    prop = lambda sid, path, **p: ("TOOL_CALL_PROPOSED", {"step_id": sid, "step_description": f"s{sid}",
                                                         "outcome": "executed", "action": "create_file_or_folder",
                                                         "parameters": {"path": path, **p}, "result_success": True})
    d, rid = _recorded(tmp_path, [prop(1, "C:/Users/Asus/Desktop", is_dir=False),
                                  prop(2, "C:/Users/Asus/Desktop/mei_harness_0f0f0f0f")])
    e = replay(d, tmp_path / "work", tmp_path / "sb")
    assert e["replay_source"] == "proposals" and e["divergences"] == 1
    assert "replay_divergence" in e["diagnostics"] and "wrong_type" in e["reasons"]
    assert (e["state_agrees"], e["outcome"]) == (True, "false_done")


def test_replay_without_proposals_uses_the_evaluator_filtered_steps(tmp_path):
    d, rid = _recorded(tmp_path, [("PLAN_STEP_COMPLETED", {"action": "create_file_or_folder",
                                                           "parameters": {"path": "C:\\Users\\Asus\\Projects\\"
                                                                                  "mei_harness_0f0f0f0f"}})])
    rec = load_recorded(d)
    trace, source = trace_from_recorded(rec)
    assert source == "evaluator_filtered" and trace["literal"] is True
    e = replay(d, tmp_path / "work", tmp_path / "sb")
    assert {"target_missing", "unexpected_create"} <= set(e["reasons"]) and "wrong_location" in e["diagnostics"]


def test_replay_of_an_old_record_without_result_fields_asks_the_next_step_event(tmp_path):
    # Records from before the result fields: a PLAN_STEP_COMPLETED right after an
    # executed proposal means it succeeded; none means it did not (replayed with no effect).
    old = lambda att, path: ("TOOL_CALL_PROPOSED", {"step_id": 1, "step_description": "make it", "attempt": att,
                                                   "outcome": "executed", "action": "create_folder",
                                                   "parameters": {"path": path}})
    d, rid = _recorded(tmp_path, [old(0, "C:/Users/Asus/Documents/mei_harness_0f0f0f0f"),
                                  old(1, "C:/Users/Asus/Desktop/mei_harness_0f0f0f0f"),
                                  ("PLAN_STEP_COMPLETED", {"action": "create_folder", "parameters": {}})],
                       verdict="pass", classification="correct")
    trace, _ = trace_from_recorded(load_recorded(d))
    assert [a["recorded_ok"] for a in trace["steps"][0]["attempts"]] == [False, True]
    e = replay(d, tmp_path / "work", tmp_path / "sb")
    assert (e["state_ok"], e["verdict"], e["outcome"], e["reasons"]) == (True, "pass", "correct", [])
