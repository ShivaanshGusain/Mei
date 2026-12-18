"""Phase 1b-09: seeds. A real run's seed reaches Mei as MEI_LLM_SEED (both
profiles, Mei's hook A in engine.py), the grade checks that every model load
reported it (seed_not_applied otherwise), harness.run takes --seed/--seeds,
and the batch's seeds block says which seeds ran, what passed on every seed,
and whether runs of one slot and seed proposed identical calls (W7)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from harness import run as run_mod
from harness.grader.paths import World
from harness.grader.report import batch_summary, mei_env_view, proposal_signature, run_entry, seed_check
from harness.grader.trace import Proposal, Trace, load_trace
from harness.supervisor import TaskResult, run_task
from harness.tasks import create_desktop_folder, family_task

SEED = "MEI_LLM_SEED"


@pytest.fixture(autouse=True)
def no_shell_seed(monkeypatch):
    monkeypatch.delenv(SEED, raising=False)


def _machine(tmp_path):
    """A stand-in for the real machine (home with a Desktop, a Projects write root)."""
    real_home = tmp_path / "real_home"
    (real_home / "Desktop").mkdir(parents=True)
    projects = tmp_path / "projects"
    (projects / "Mei").mkdir(parents=True)
    return {"real_home": real_home, "write_roots": [str(projects), str(real_home / "Desktop")],
            "repo": projects / "Mei", "pinned": [], "recycle_bin": None}, projects / "mei_sandbox"


# --- the seed reaches the runner ---------------------------------------------------------------

def _flags(cmd):
    return [a for a in cmd if a.startswith("-")]


def test_a_live_seed_is_mei_llm_seed_and_nothing_else_changes(tmp_path, monkeypatch):
    monkeypatch.setenv(SEED, "99")                       # the shell's own: inherited today, replaced by a seed
    plain = create_desktop_folder(tmp_path / "run", timeout_s=60, desktop=tmp_path)
    seeded = create_desktop_folder(tmp_path / "run", timeout_s=60, desktop=tmp_path, seed=3)
    assert plain.env[SEED] == "99", "live runs inherit the shell's MEI_* as before"
    assert seeded.env[SEED] == "3"
    assert {k: v for k, v in seeded.env.items() if k != SEED} == {k: v for k, v in plain.env.items() if k != SEED}
    assert _flags(seeded.runner_cmd) == _flags(plain.runner_cmd) and len(seeded.runner_cmd) == len(plain.runner_cmd)
    assert seeded.identity["seed"] == 3 and plain.identity["seed"] is None
    live_family = family_task("delete_file", tmp_path / "run3", 60, env="live", desktop=tmp_path, seed=5)
    assert live_family.env[SEED] == "5" and live_family.identity["seed"] == 5


def test_a_sandbox_seed_is_passed_on_purpose_and_the_shells_is_dropped(tmp_path, monkeypatch):
    monkeypatch.setenv(SEED, "99")
    machine, root = _machine(tmp_path)
    seeded = create_desktop_folder(tmp_path / "run", 60, mode="real", env="sandbox", sandbox_root=root,
                                   live=machine, seed=7)
    plain = create_desktop_folder(tmp_path / "run2", 60, mode="real", env="sandbox", sandbox_root=root,
                                  live=machine)
    assert seeded.env[SEED] == "7" and SEED not in plain.env
    new = family_task("move_file", tmp_path / "run3", 60, sandbox_root=root, live=machine, seed=2)
    assert new.env[SEED] == "2" and new.identity["env"] == "sandbox"


@pytest.mark.parametrize("seed", [-1, 2 ** 32, "3", True, 1.0])
def test_a_bad_seed_is_refused(tmp_path, seed):
    with pytest.raises(ValueError, match="seed"):
        create_desktop_folder(tmp_path / "run", timeout_s=60, desktop=tmp_path, seed=seed)


def test_mei_env_cannot_carry_the_seed(tmp_path):
    with pytest.raises(ValueError, match="seed="):
        create_desktop_folder(tmp_path / "run", timeout_s=60, desktop=tmp_path, mei_env={SEED: "3"})


def test_a_mock_seed_is_only_a_label(tmp_path):
    spec = create_desktop_folder(tmp_path / "run", 60, mode="mock", sandbox_root=tmp_path / "sb", seed=4)
    assert SEED not in spec.env
    result = run_task(spec)
    grade = json.loads((tmp_path / "run" / "grade.json").read_text())
    assert result.grade["verdict"] == "pass" and grade["seed"] == 4
    assert grade["seed_check"] == {"requested": 4, "loads": 0, "applied": [], "unseeded_loads": 0,
                                   "not_applied": False, "unrequested": False}
    assert "seed_not_applied" not in grade["diagnostics"]


# --- the grade: seed_not_applied, end to end ---------------------------------------------------

# A stand-in for mei_runner with Mei's models: it "loads" Phi and xLAM, reporting
# the seed as engine.py does (only when MEI_LLM_SEED is set) or, mode "old", as a
# Mei without hook A does (never), or another seed ("other"); then creates the folder.
STANDIN = r'''
import json, os, sys, time
from pathlib import Path
name, mode, events, report, calls = sys.argv[1:6]
def ev(rec, to=events):
    with open(to, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")
def mei(event, source, **data):
    ev({"type": "mei_event", "t": time.time(), "event": event, "source": source, "data": data})
ev({"type": "runner_started", "t": time.time(), "command": "c", "memory": "fresh"})
raw = os.environ.get("MEI_LLM_SEED")
seed = {"new": int(raw) if raw else None, "old": None, "other": 12345}[mode]
for model in ("intent", "planner"):
    mei("LLM_LOADING", "LLMEngine_" + model)
    mei("LLM_LOADED", "LLMEngine_" + model, n_ctx=4096, **({} if seed is None else {"seed": seed}))
path = Path.home() / "Desktop" / name
os.makedirs(path)
state = lambda ok: {"exists": ok, "type": "dir" if ok else None, "size": None, "sha256": None}
ev({"v": 1, "level": "impl", "seq": 2, "parent": 1, "tool": "create_folder", "params": {"path": str(path)},
    "ok": True, "data": {"path": str(path)}, "pre": {"path": state(False)}, "post": {"path": state(True)}}, calls)
ev({"v": 1, "level": "execute", "seq": 1, "tool": "create_folder", "params_in": {"path": str(path)},
    "params": {"path": str(path)}, "ok": True, "method_used": "filesystem", "data": {"path": str(path)}}, calls)
mei("TOOL_CALL_PROPOSED", "MicroPlanner", step_id=1, step_description="Create " + name, attempt=0,
    outcome="executed", tool_names=["create_folder"], action="create_folder", parameters={"path": str(path)},
    result_success=True)
json.dump({"self_report": "success"}, open(report, "w"))
ev({"type": "runner_finished", "t": time.time(), "returned": True})
'''


def _standin(tmp_path, mode, seed, slot=1, tag="run"):
    machine, root = _machine(tmp_path)
    spec = create_desktop_folder(tmp_path / f"{tag}_{slot}_{seed}_{mode}", 60, mode="real", env="sandbox",
                                 sandbox_root=root, slot=slot, live=machine, seed=seed)
    spec.volatile_gap_s = 0.0
    spec.runner_cmd = [sys.executable, "-P", "-c", STANDIN, spec.identity["run_id"], mode, str(spec.events_path),
                       str(spec.self_report_path), str(spec.run_dir / "tool_calls.jsonl")]
    result = run_task(spec)
    assert result.execution_status == "completed", result.errors
    return json.loads((spec.run_dir / "grade.json").read_text())


def test_a_seed_every_model_load_reports_is_applied(tmp_path):
    grade = _standin(tmp_path, "new", 7)
    assert grade["verdict"] == "pass" and grade["seed"] == 7
    assert grade["seed_check"] == {"requested": 7, "loads": 2, "applied": [7], "unseeded_loads": 0,
                                   "not_applied": False, "unrequested": False}
    assert "seed_not_applied" not in grade["diagnostics"]
    assert grade["mei_env"][SEED] == "<SEED>", "runs of different seeds keep one MEI_* view"
    assert grade["proposal_signature"]


@pytest.mark.parametrize("mode", ["old", "other"])
def test_a_seed_a_load_does_not_report_is_not_applied(tmp_path, mode):
    """A Mei without hook A (no seed in LLM_LOADED) or a seed that isn't the
    request: a diagnostic, never a change of verdict."""
    grade = _standin(tmp_path, mode, 7)
    assert "seed_not_applied" in grade["diagnostics"] and grade["seed_check"]["not_applied"] is True
    assert grade["verdict"] == "pass" and "seed_not_applied" not in grade["reasons"]


def test_an_unseeded_run_reports_no_seed_and_no_diagnostic(tmp_path):
    grade = _standin(tmp_path, "new", None)
    assert grade["seed"] is None and grade["seed_check"]["unseeded_loads"] == 2
    assert grade["seed_check"]["not_applied"] is False and "seed_not_applied" not in grade["diagnostics"]


def test_the_trace_reads_each_model_loads_seed(tmp_path):
    rows = [{"type": "mei_event", "t": 1.0, "event": "LLM_LOADING", "source": "LLMEngine_intent", "data": {}},
            {"type": "mei_event", "t": 2.0, "event": "LLM_LOADED", "source": "LLMEngine_intent",
             "data": {"n_ctx": 2048, "seed": 3}},
            {"type": "mei_event", "t": 3.0, "event": "LLM_LOADED", "source": "LLMEngine_planner", "data": {"n_ctx": 4096}}]
    (tmp_path / "events.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    trace = load_trace(tmp_path)
    assert trace.llm_loads == [{"source": "LLMEngine_intent", "seed": 3}, {"source": "LLMEngine_planner", "seed": None}]
    assert trace.timing["model_load_s"] == {"LLMEngine_intent": [1.0]}, "load timing as before"


def test_seed_check_rules():
    world = World(extra={"seed": 3})
    check = lambda loads, w=world: seed_check(w, Trace(llm_loads=loads))
    assert check([])["not_applied"] is False, "no model loaded: nothing to judge"
    assert check([{"seed": 3}, {"seed": 3}])["not_applied"] is False
    assert check([{"seed": 3}, {"seed": None}])["not_applied"] is True
    unrequested = check([{"seed": 9}], World(extra={}))
    assert unrequested["unrequested"] is True and unrequested["not_applied"] is False
    assert unrequested["applied"] == [9]


# --- signatures, the MEI_* view and the batch's seeds block -------------------------------------

def _prop(params, action="create_folder", step=1, outcome="executed"):
    return Proposal(index=0, step=step, attempt=0, description="d", menu=[], action=action, params_raw=params,
                    outcome=outcome)


def test_proposal_signature_ignores_the_runs_own_values_only():
    from harness.grader.report import normaliser
    a = proposal_signature([_prop({"path": "C:\\Users\\Asus\\Desktop\\mei_harness_aaaa1111"})],
                           normaliser("mei_harness_aaaa1111"))
    b = proposal_signature([_prop({"path": "C:\\Users\\Asus\\Desktop\\MEI_HARNESS_BBBB2222"})],
                           normaliser("mei_harness_bbbb2222"))
    assert a == b, "the same calls in two runs (only their ids differ) sign the same"
    lower = proposal_signature([_prop({"path": "c:\\users\\asus\\desktop\\mei_harness_aaaa1111"})],
                               normaliser("mei_harness_aaaa1111"))
    assert lower != a, "anything else is compared as Mei wrote it"
    c = proposal_signature([_prop({"path": "C:\\Users\\Asus\\Documents\\mei_harness_aaaa1111"})],
                           normaliser("mei_harness_aaaa1111"))
    d = proposal_signature([_prop({"path": "C:\\Users\\Asus\\Desktop\\mei_harness_aaaa1111"}, outcome="no_tool")],
                           normaliser("mei_harness_aaaa1111"))
    assert len({a, c, d}) == 3 and proposal_signature([]) is None


def test_mei_env_view_writes_the_requested_seed_as_a_placeholder():
    world = World(mei_env={SEED: "4", "MEI_TOOL_GRAMMAR": "per_tool"}, extra={"seed": 4})
    assert mei_env_view(world) == {SEED: "<SEED>", "MEI_TOOL_GRAMMAR": "per_tool"}
    inherited = World(mei_env={SEED: "4"}, extra={})
    assert mei_env_view(inherited) == {SEED: "4"}, "a seed nobody requested keeps its value"


def _g(seed, slot, sig, passed=True, diagnostics=(), unrequested=False, run_id=None):
    return {"verdict": "pass" if passed else "fail", "pass": passed, "outcome": "correct" if passed else "honest_failure",
            "run_id": run_id or f"mei_harness_slot{slot}",          # a sandbox slot's id: one command per slot
            "seed": seed, "slot": slot, "proposal_signature": sig, "diagnostics": list(diagnostics),
            "seed_check": {"unrequested": unrequested}, "family": "create_desktop_folder", "mode": "real",
            "env": "sandbox", "effects": {}, "calls": {}, "abstention": {"acted": True, "feasible": True},
            "claims": {}, "reasons": [], "inconclusive": [], "warnings": [], "timing": {}}


def test_the_seeds_block():
    grades = [_g(0, 1, "a"), _g(0, 1, "a"), _g(1, 1, "b"),                  # slot 1: seed 0 twice, identical
              _g(0, 2, "c"), _g(0, 2, "d", passed=False), _g(1, 2, "c", diagnostics=["seed_not_applied"])]
    s = batch_summary(grades)["seeds"]
    assert s["used"] == [0, 1] and s["pass_by_seed"] == {"0": 3, "1": 2}
    assert s["slots"] == 2 and s["slots_all_seeds_pass"] == 1 and s["not_applied"] == 1
    assert s["same_seed_and_slot"] == {"groups": 2, "same_command": 2, "identical_calls": 1}
    assert s["distinct_calls_by_slot"] == {"1": 2, "2": 2}
    # W7 as DESIGN words it (--seeds 0,1,2 --repeat 2): no slot runs a seed twice, nothing compared.
    once = batch_summary([_g(seed, slot, "a") for slot in (1, 2) for seed in (0, 1, 2)])["seeds"]
    assert once["same_seed_and_slot"] == {"groups": 0, "same_command": 0, "identical_calls": None}
    # Live: a seed twice in a slot, but each run had its own id, so its own command.
    live = batch_summary([_g(0, 1, "a", run_id="mei_harness_aaaaaaaa"), _g(0, 1, "a", run_id="mei_harness_bbbbbbbb")])
    assert live["seeds"]["same_seed_and_slot"] == {"groups": 1, "same_command": 0, "identical_calls": None}
    unseeded = batch_summary([_g(None, 1, "a", unrequested=True), _g(None, 2, "a")])
    assert "seeds" not in unseeded and unseeded["warnings"]["seed_applied_without_request"] == 1
    entry = run_entry(_g(0, 1, "a"))
    assert entry["seed"] == 0 and entry["proposal_signature"] == "a", "two batches compare run by run"


# --- harness.run --seed / --seeds -----------------------------------------------------------------

def test_parse_seeds_and_the_run_plan():
    assert run_mod.parse_seeds("0, 1,2") == [0, 1, 2] and run_mod.parse_seeds("3,3") == [3, 3]
    for bad in ("", "1,", "x", "-1", str(2 ** 32), "1.5"):
        with pytest.raises(ValueError):
            run_mod.parse_seeds(bad)
    assert run_mod.run_plan(2) == [(1, None, "01"), (2, None, "02")]
    assert run_mod.run_plan(2, [0, 1]) == [(1, 0, "01_seed0"), (1, 1, "01_seed1"),
                                           (2, 0, "02_seed0"), (2, 1, "02_seed1")]
    assert run_mod.run_plan(1, [5, 5]) == [(1, 5, "01_seed5"), (1, 5, "01_seed5_2")]


def _main(tmp_path, monkeypatch, *argv):
    calls = []

    def fake_task(run_dir, **kw):
        calls.append((Path(run_dir).name, kw))
        return run_dir

    def fake_run(run_dir):
        Path(run_dir).mkdir(parents=True)
        return TaskResult(name="create_desktop_folder", execution_status="completed", task_verdict="pass",
                          self_report="success", classification="correct")

    monkeypatch.setattr(run_mod, "TASKS", {"create_desktop_folder": fake_task})
    monkeypatch.setattr(run_mod, "run_task", fake_run)
    out = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", ["harness.run", "--task", "create_desktop_folder", "--out", str(out), *argv])
    run_mod.main()
    (path,) = out.glob("*_summary.json")
    return calls, json.loads(path.read_text())


def test_run_main_runs_each_slot_once_per_seed(tmp_path, monkeypatch):
    calls, summary = _main(tmp_path, monkeypatch, "--repeat", "2", "--seeds", "0,1")
    assert [(kw["slot"], kw["seed"]) for _, kw in calls] == [(1, 0), (1, 1), (2, 0), (2, 1)]
    assert [name.split("create_desktop_folder_")[1] for name, _ in calls] == ["01_seed0", "01_seed1",
                                                                              "02_seed0", "02_seed1"]
    assert summary["seeds"] == [0, 1] and summary["attempts"] == 4
    calls, summary = _main(tmp_path / "b", monkeypatch, "--repeat", "2", "--seed", "5")
    assert [(kw["slot"], kw["seed"]) for _, kw in calls] == [(1, 5), (2, 5)] and summary["seeds"] == [5]


def test_seed_plan_notes_say_when_w7_compares_nothing():
    assert run_mod.seed_plan_notes(None, "live") == [] and run_mod.seed_plan_notes([0, 0, 1, 1], "sandbox") == []
    (once,) = run_mod.seed_plan_notes([0, 1, 2], "sandbox")
    assert "no seed is listed twice" in once and "--env sandbox --seeds 0,0,1,1,2,2" in once
    (live,) = run_mod.seed_plan_notes([0, 0], "live")
    assert "new run id" in live
    assert len(run_mod.seed_plan_notes([0, 1], "live")) == 2


def test_run_main_notes_a_seed_plan_that_compares_nothing(tmp_path, monkeypatch, capsys):
    _main(tmp_path, monkeypatch, "--repeat", "2", "--seeds", "0,1,2")      # DESIGN's W7, in env live
    out = capsys.readouterr().out
    assert "no seed is listed twice" in out and "new run id" in out
    _main(tmp_path / "b", monkeypatch, "--env", "sandbox", "--seeds", "0,0,1,1")
    assert "note:" not in capsys.readouterr().out


def test_run_main_without_seeds_is_as_before(tmp_path, monkeypatch):
    calls, summary = _main(tmp_path, monkeypatch, "--repeat", "2")
    assert [name.rsplit("_", 1)[1] for name, _ in calls] == ["01", "02"]
    assert all("seed" not in kw for _, kw in calls), "no seed keyword reaches the task builder"
    assert summary["seeds"] is None


@pytest.mark.parametrize("argv", [["--mode", "mock", "--seed", "1"], ["--seed", "1", "--seeds", "1,2"],
                                  ["--mei-env", "MEI_LLM_SEED=1"], ["--seeds", "0,x"], ["--seed", "-2"]])
def test_run_main_refuses(tmp_path, monkeypatch, argv, capsys):
    with pytest.raises(SystemExit):
        _main(tmp_path, monkeypatch, *argv)
    assert not (tmp_path / "out").exists()
