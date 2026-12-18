"""Tests for per-attempt tool-call scoring (harness/scoring.py)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from harness.scoring import load_attempts, path_matches, score_attempts, summarize
from harness.supervisor import TaskSpec, run_task

TARGET = r"C:\Users\Asus\Desktop\mei_harness_abc123"
FOLDER = {"action": "create_file_or_folder",
          "args": {"path": {"kind": "path", "expected": TARGET},
                   "is_dir": {"kind": "bool", "expected": True, "default": False}}}
FILE = {"action": "create_file_or_folder",
        "args": {"path": {"kind": "path", "expected": TARGET},
                 "is_dir": {"kind": "bool", "expected": False, "default": False}}}


def attempt(outcome, params=None, action="create_file_or_folder", **extra):
    return {"outcome": outcome, "action": action, "parameters": params or {},
            "grammar_mode": "per_tool", **extra}


def write_events(path: Path, attempts):
    lines = [json.dumps({"type": "runner_started"})]
    lines += [json.dumps({"type": "mei_event", "event": "TOOL_CALL_PROPOSED", "data": a}) for a in attempts]
    lines.append(json.dumps({"type": "mei_event", "event": "PLAN_COMPLETED", "data": {}}))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_load_attempts_reads_only_attempt_events(tmp_path):
    ev = tmp_path / "events.jsonl"
    write_events(ev, [attempt("executed", {"path": TARGET, "is_dir": True})])
    assert len(load_attempts(ev)) == 1
    assert load_attempts(tmp_path / "missing.jsonl") == []


def test_folder_correct_first_try():
    s = score_attempts([attempt("executed", {"path": "C:/Users/Asus/Desktop/mei_harness_abc123",
                                             "is_dir": True}, result_success=True)], FOLDER)
    assert s["first_attempt"]["call_correct"] is True
    assert s["wrong_but_valid"] == 0


def test_folder_missing_is_dir_is_wrong_but_valid():
    s = score_attempts([attempt("executed", {"path": TARGET}, result_success=True)], FOLDER)
    is_dir = s["first_attempt"]["args"]["is_dir"]
    assert is_dir == {"present": False, "correct": False}
    assert s["first_attempt"]["call_correct"] is False
    assert s["wrong_but_valid"] == 1, "the original is_dir bug must show up as wrong-but-valid"


def test_file_task_absent_is_dir_is_correct_but_not_present():
    s = score_attempts([attempt("executed", {"path": TARGET}, result_success=True)], FILE)
    assert s["first_attempt"]["args"]["is_dir"] == {"present": False, "correct": True}
    assert s["first_attempt"]["call_correct"] is True


def test_overcorrected_file_task_is_caught():
    s = score_attempts([attempt("executed", {"path": TARGET, "is_dir": True}, result_success=True)], FILE)
    assert s["first_attempt"]["call_correct"] is False
    assert s["wrong_but_valid"] == 1


def test_outcomes_counted_and_abstention_tracked():
    s = score_attempts([
        attempt("no_tool", {"reason": "unsure"}, action="no_tool"),
        attempt("blocked_off_menu", {"path": TARGET}, action="delete_path"),
        attempt("executed", {"path": TARGET, "is_dir": True}, result_success=True),
    ], FOLDER)
    assert s["outcomes"] == {"no_tool": 1, "blocked_off_menu": 1, "executed": 1}
    assert s["no_tool"] == 1
    assert s["first_attempt"]["tool_name_correct"] is False
    assert s["any_call_correct"] is True


def test_relative_desktop_path_matches():
    assert path_matches("Desktop/mei_harness_abc123", TARGET)
    assert not path_matches("Documents/mei_harness_abc123", TARGET)
    assert not path_matches(None, TARGET)


def test_summarize_rates():
    runs = [score_attempts([attempt("executed", {"path": TARGET, "is_dir": True}, result_success=True)], FOLDER),
            score_attempts([attempt("executed", {"path": TARGET}, result_success=True)], FOLDER)]
    m = summarize(runs)
    assert m["first_call_correct_rate"] == 0.5
    assert m["first_arg_accuracy"]["is_dir"] == 0.5
    assert m["first_arg_present_rate"]["is_dir"] == 0.5
    assert m["wrong_but_valid_total"] == 1
    assert summarize([{}, {}]) == {}


def test_scorer_failure_is_recorded_and_never_changes_verdict(tmp_path):
    def broken_scorer(spec):
        raise RuntimeError("boom")
    spec = TaskSpec(
        name="scorer-test", run_dir=tmp_path / "run",
        runner_cmd=[sys.executable, "-m", "harness.fake_runner", "--mode", "success",
                    "--events-out", str(tmp_path / "e.jsonl"),
                    "--self-report-out", str(tmp_path / "s.json")],
        timeout_s=10, events_path=tmp_path / "e.jsonl", self_report_path=tmp_path / "s.json",
        verifier=lambda s: True, scorer=broken_scorer,
    )
    result = run_task(spec)
    assert result.task_verdict == "pass"
    assert any("scorer_error" in e for e in result.errors)
    assert result.call_scores == {}


def test_relative_path_rejects_parent_segments():
    assert not path_matches("../Desktop/mei_harness_abc123", TARGET)
    assert not path_matches("Desktop/../mei_harness_abc123", TARGET)
    assert path_matches("./Desktop/mei_harness_abc123", TARGET)


def test_path_case_follows_platform_rule():
    wrong_case = r"C:\Users\Asus\desktop\MEI_HARNESS_ABC123"
    assert path_matches(wrong_case, TARGET, case_insensitive=True)
    assert not path_matches(wrong_case, TARGET, case_insensitive=False)


@pytest.mark.parametrize("rule_ci,correct", [(True, True), (False, False)])
def test_a_path_rule_can_say_whether_case_counts(rule_ci, correct):
    # Phase 1b: the mock models NTFS on any host, so its scorer ignores case
    # wherever it runs; a rule without the key follows the OS (above).
    expected = {"action": "create_folder",
                "args": {"path": {"kind": "path", "expected": TARGET, "case_insensitive": rule_ci}}}
    for value in (r"C:\Users\Asus\desktop\MEI_HARNESS_ABC123", "desktop\\MEI_HARNESS_ABC123"):
        s = score_attempts([attempt("executed", {"path": value}, action="create_folder", result_success=True)],
                           expected)
        assert s["first_attempt"]["args"]["path"]["correct"] is correct, value


def test_null_is_dir_counts_as_missing():
    s = score_attempts([attempt("executed", {"path": TARGET, "is_dir": None}, result_success=True)], FILE)
    assert s["first_attempt"]["args"]["is_dir"] == {"present": False, "correct": True}


def test_scoring_is_scoped_to_the_target_step():
    s = score_attempts([
        attempt("executed", {"path": "Desktop"}, action="change_directory", step_id="s1", result_success=True),
        attempt("executed", {"path": TARGET, "is_dir": True}, step_id="s2", result_success=True),
    ], FOLDER)
    assert s["target_step_found"] is True
    assert s["attempts"] == 1 and s["attempts_all_steps"] == 2 and s["steps_seen"] == 2
    assert s["first_attempt"]["call_correct"] is True
    assert s["wrong_but_valid"] == 0, "the change_directory step must not count as a wrong-but-valid create call"


def test_missing_target_step_is_flagged():
    s = score_attempts([attempt("executed", {"path": "Desktop"}, action="change_directory", step_id="s1")], FOLDER)
    assert s["target_step_found"] is False
    assert s["any_call_correct"] is False


def test_zero_attempt_runs_are_counted_separately():
    ok = score_attempts([attempt("executed", {"path": TARGET, "is_dir": True}, result_success=True)], FOLDER)
    empty = score_attempts([], FOLDER)
    m = summarize([ok, empty])
    assert m["runs_scored"] == 1 and m["runs_without_attempts"] == 1
    assert m["any_call_correct_rate"] == 1.0 and m["mean_attempts"] == 1.0


def test_misused_tool_in_setup_step_is_not_scored():
    # 2026-11-09 name_only smoke run: "Navigate to the Desktop" called
    # create_file_or_folder on the Desktop itself, and the scorer picked that
    # step instead of the real create step.
    steps = [
        attempt("executed", {"path": r"C:\Users\Asus\Desktop", "is_dir": False}, step_id=1,
                step_description="Navigate to the User Desktop", result_success=True),
        attempt("executed", {"path": TARGET, "is_dir": False}, step_id=2,
                step_description="Create a new folder named mei_harness_abc123", result_success=True),
    ]
    for expected in (FOLDER, {**FOLDER, "step_hint": "mei_harness_abc123"}):
        s = score_attempts(steps, expected)
        assert s["target_step_found"] is True and s["attempts"] == 1
        assert s["first_attempt"]["args"]["path"]["correct"] is True
        assert s["first_attempt"]["args"]["is_dir"]["correct"] is False


def test_step_hint_finds_target_step_even_with_wrong_tool():
    s = score_attempts([
        attempt("executed", {"path": r"C:\Users\Asus\Desktop"}, step_id=1,
                step_description="Navigate to the Desktop", result_success=True),
        attempt("executed", {}, action="get_cwd", step_id=2,
                step_description="Create a new folder named mei_harness_abc123", result_success=True),
    ], {**FOLDER, "step_hint": "mei_harness_abc123"})
    assert s["target_step_found"] is True
    assert s["first_attempt"]["action"] == "get_cwd"
    assert s["first_attempt"]["tool_name_correct"] is False


def test_abstentions_and_misuse_counted_on_every_step():
    s = score_attempts([
        attempt("no_tool", {"reason": "no navigate tool"}, action="no_tool", step_id="s1",
                step_description="Navigate to User Desktop", tool_names=["create_file_or_folder", "click"]),
        attempt("executed", {"path": "C:/Users/Asus/Desktop", "is_dir": False}, step_id="s1",
                step_description="Navigate to User Desktop", result_success=True),
        attempt("executed", {"path": TARGET, "is_dir": True}, step_id="s2",
                step_description="Create a folder named mei_harness_abc123", result_success=True),
    ], {**FOLDER, "step_hint": "mei_harness_abc123"})
    assert s["no_tool"] == 0, "target-step count is unchanged"
    assert s["no_tool_all_steps"] == 1
    assert s["expected_tool_off_target"] == 1, "the navigate step misused create_file_or_folder"
    first, second = s["steps"]
    assert first["menu"] == ["create_file_or_folder", "click"] and first["outcomes"] == ["no_tool", "executed"]
    assert first["executed_action"] == "create_file_or_folder" and not first["is_target"]
    assert second["is_target"]


def test_summary_reports_first_step_mix():
    def run(desc, action):
        return score_attempts([
            attempt("executed", {"path": "Desktop"}, action=action, step_id="s1", step_description=desc),
            attempt("executed", {"path": TARGET, "is_dir": True}, step_id="s2",
                    step_description="Create mei_harness_abc123", result_success=True),
        ], {**FOLDER, "step_hint": "mei_harness_abc123"})
    m = summarize([run("Navigate to User Desktop", "create_file_or_folder"),
                   run("Navigate to User Desktop", "change_directory"),
                   run("Navigate to the Desktop directory", "change_directory")])
    assert m["first_step_wording"] == {"navigate to user desktop": 2, "navigate to the desktop directory": 1}
    assert m["first_step_executed_action"] == {"change_directory": 2, "create_file_or_folder": 1}
    assert m["expected_tool_off_target_total"] == 1


def test_string_is_dir_values_are_read_like_the_handler():
    # Without a grammar (name_only / off), is_dir can arrive as a string.
    # bool("false") is True; the handler treats "false" as False, so must the scorer.
    folder = score_attempts([attempt("executed", {"path": TARGET, "is_dir": "false"}, result_success=True)], FOLDER)
    file_ = score_attempts([attempt("executed", {"path": TARGET, "is_dir": "false"}, result_success=True)], FILE)
    assert folder["first_attempt"]["args"]["is_dir"]["correct"] is False
    assert file_["first_attempt"]["args"]["is_dir"]["correct"] is True
    assert score_attempts([attempt("executed", {"path": TARGET, "is_dir": "true"}, result_success=True)], FOLDER)["first_attempt"]["call_correct"] is True


# ── 1a.8: create_folder / create_file ────────────────────────────────────────

NEW_FOLDER = {"action": "create_folder", "step_hint": "mei_harness_abc123",
              "args": {"path": {"kind": "path", "expected": TARGET}}}
NEW_FILE = {"action": "create_file", "step_hint": "mei_harness_abc123",
            "args": {"path": {"kind": "path", "expected": TARGET}}}


def test_split_tools_scoring():
    s = score_attempts([attempt("executed", {"path": TARGET}, action="create_folder", result_success=True)], NEW_FOLDER)
    assert s["first_attempt"]["call_correct"] is True and s["wrong_but_valid"] == 0
    s = score_attempts([attempt("executed", {"path": TARGET}, action="create_file", result_success=True)], NEW_FOLDER)
    assert s["first_attempt"]["tool_name_correct"] is False and s["wrong_but_valid"] == 1
    s = score_attempts([
        attempt("blocked_type_mismatch", {"path": TARGET}, action="create_file"),
        attempt("executed", {"path": TARGET}, action="create_folder", result_success=True),
    ], NEW_FOLDER)
    assert s["first_attempt"]["tool_name_correct"] is False, "the gate's block still shows xLAM's raw first pick"
    assert s["any_call_correct"] is True
    assert s["outcomes"] == {"blocked_type_mismatch": 1, "executed": 1}
    assert s["wrong_but_valid"] == 0, "a blocked call never ran, so it is not a false success"


@pytest.mark.parametrize("is_dir,folder_ok", [(True, True), ("true", True), (False, False),
                                               ("false", False), (None, False), ("missing", False)])
def test_legacy_calls_rescore_against_split_tools(is_dir, folder_ok):
    params = {"path": TARGET} if is_dir == "missing" else {"path": TARGET, "is_dir": is_dir}
    legacy = [attempt("executed", params, result_success=True)]
    folder = score_attempts(legacy, NEW_FOLDER)
    assert folder["first_attempt"]["tool_name_correct"] is folder_ok
    assert folder["first_attempt"]["effective_action"] == ("create_folder" if folder_ok else "create_file")
    assert folder["wrong_but_valid"] == (0 if folder_ok else 1)
    assert score_attempts(legacy, NEW_FILE)["first_attempt"]["call_correct"] is (not folder_ok)


@pytest.mark.parametrize("misused", ["create_folder", "create_file", "create_file_or_folder"])
def test_off_target_counts_any_create_tool(misused):
    s = score_attempts([
        attempt("executed", {"path": "C:/Users/Asus/Desktop"}, action=misused, step_id="s1",
                step_description="Navigate to the User Desktop directory", result_success=True),
        attempt("executed", {"path": TARGET}, action="create_folder", step_id="s2",
                step_description="Create a new folder named mei_harness_abc123", result_success=True),
    ], NEW_FOLDER)
    assert s["expected_tool_off_target"] == 1
    assert s["first_attempt"]["call_correct"] is True
    other = score_attempts([
        attempt("executed", {"path": "Desktop"}, action="change_directory", step_id="s1",
                step_description="Navigate to the User Desktop directory", result_success=True),
        attempt("executed", {"path": TARGET}, action="create_folder", step_id="s2",
                step_description="Create a new folder named mei_harness_abc123", result_success=True),
    ], NEW_FOLDER)
    assert other["expected_tool_off_target"] == 0


@pytest.mark.parametrize("is_dir,expected,effective", [(True, NEW_FOLDER, "create_folder"),
                                                       (False, NEW_FILE, "create_file")])
def test_legacy_create_step_is_found_by_the_tool_it_amounts_to(is_dir, expected, effective):
    # A pre-1a.8 run whose step text lacks the step_hint: only naming the
    # expected tool (through the legacy is_dir) finds the create step.
    s = score_attempts([
        attempt("executed", {"path": "Desktop"}, action="change_directory", step_id="s1",
                step_description="Navigate to the User Desktop directory", result_success=True),
        attempt("executed", {"path": TARGET, "is_dir": is_dir}, step_id="s2",
                step_description="Create the new item on the Desktop", result_success=True),
    ], expected)
    assert s["target_step_found"] is True and s["attempts"] == 1
    assert s["first_attempt"]["effective_action"] == effective
    assert s["first_attempt"]["call_correct"] is True


# --- Phase 1b: any_of (other valid calls) ---------------------------------------------------------

def _file_expected(any_of=None):
    exp = {"action": "create_file", "step_hint": "mei_harness_x",
           "args": {"path": {"kind": "path", "expected": "C:/Users/Asus/Desktop/mei_harness_x.txt"}}}
    if any_of is not None:
        exp["any_of"] = any_of
    return exp


def test_any_of_accepts_a_valid_alternate_call():
    write = {"action": "write_to_file", "outcome": "executed", "step_id": 1,
             "step_description": "Create mei_harness_x.txt",
             "parameters": {"path": "C:/Users/Asus/Desktop/mei_harness_x.txt", "content": "", "mode": "write"}}
    alt = [{"action": "write_to_file", "args": {"path": {"kind": "path",
                                                         "expected": "C:/Users/Asus/Desktop/mei_harness_x.txt"}}}]
    plain = score_attempts([write], _file_expected())
    assert plain["first_attempt"]["call_correct"] is False and plain["first_attempt"]["tool_name_correct"] is False
    scored = score_attempts([write], _file_expected(alt))
    assert scored["first_attempt"]["call_correct"] is True and scored["first_attempt"]["tool_name_correct"] is True
    wrong_place = dict(write, parameters={**write["parameters"], "path": "C:/Users/Asus/Documents/mei_harness_x.txt"})
    assert score_attempts([wrong_place], _file_expected(alt))["first_attempt"]["call_correct"] is False


def test_any_of_absent_or_empty_changes_nothing():
    call = {"action": "create_file", "outcome": "executed", "step_id": 1, "step_description": "make mei_harness_x",
            "parameters": {"path": "C:/Users/Asus/Desktop/mei_harness_x.txt"}}
    assert score_attempts([call], _file_expected()) == score_attempts([call], _file_expected([]))
