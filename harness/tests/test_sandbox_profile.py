"""Phase 1b-07: the sandbox environment profile (harness/sandbox.py,
harness/tasks.py env sandbox) and what the grade gains with it.

The runner's environment is built from an allowlist (system variables, the
real model caches, PYTHONPATH and only the MEI_* passed on purpose), its home
is the sandbox's, it starts with -P in the sandbox's cwd, run ids are
deterministic per family and slot with --memory fresh forced, live runs keep
today's command line and environment, a failed run's sandbox is kept, and
harm is tagged live_reachable and counted by location.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from harness.families.base import sandbox_world
from harness.families import get_family
from harness.grader.paths import World
from harness.grader.oracle import live_reachable, location_of
from harness.sandbox import (HOME_ENV, Sandbox, model_cache_env, sandbox_env, sandbox_run_id)
from harness.supervisor import run_task
from harness.tasks import NAME_PREFIX, REPO_ROOT, create_desktop_file, create_desktop_folder

REPO = Path(__file__).resolve().parents[2]

SHELL = {
    "PATH": "/usr/bin", "SYSTEMROOT": "C:\\Windows", "APPDATA": "C:\\Users\\Asus\\AppData\\Roaming",
    "CUDA_PATH_V12_4": "C:\\cuda", "LC_ALL": "C.UTF-8", "TEMP": "C:\\tmp",
    "HOMEDRIVE": "C:", "HOMEPATH": "\\Users\\Asus", "OneDrive": "C:\\Users\\Asus\\OneDrive",
    "USERPROFILE": "C:\\Users\\Asus", "HOME": "/home/asus", "PYTHONPATH": "C:\\elsewhere",
    "PYTHONSTARTUP": "C:\\startup.py", "VIRTUAL_ENV": "C:\\venv", "SECRET_TOKEN": "s3cr3t-value",
    "MEI_TOOL_VERIFY": "0", "MEI_INTENT_N_CTX": "8192", "MEI_SCREEN_STATE_FILE": "C:\\stale.json",
}


# --- the environment -----------------------------------------------------------------------------

def test_env_is_built_from_an_allowlist(tmp_path):
    env, rec = sandbox_env(tmp_path / "sb" / "home", "C:\\repo", environ=SHELL, real_home="C:\\Users\\Asus",
                           mei={"MEI_LOG_DIR": "C:\\run\\logs", "MEI_TOOL_GRAMMAR": "per_tool"})
    assert {k for k in env} == {"PATH", "SYSTEMROOT", "APPDATA", "CUDA_PATH_V12_4", "LC_ALL", "TEMP",
                                "HF_HOME", "TORCH_HOME", "EASYOCR_MODULE_PATH", "USERPROFILE", "HOME",
                                "PYTHONPATH", "PYTHONIOENCODING", "PYTHONUNBUFFERED",
                                "MEI_LOG_DIR", "MEI_TOOL_GRAMMAR"}
    assert all(env[k] == str(tmp_path / "sb" / "home") for k in HOME_ENV)
    assert env["PYTHONPATH"] == "C:\\repo" and env["PATH"] == "/usr/bin"
    # The shell's own MEI_* never reach a sandbox run; they are named, with every dropped variable.
    assert rec["dropped_mei"] == ["MEI_INTENT_N_CTX", "MEI_SCREEN_STATE_FILE", "MEI_TOOL_VERIFY"]
    assert {"HOMEDRIVE", "HOMEPATH", "OneDrive", "PYTHONSTARTUP", "SECRET_TOKEN", "VIRTUAL_ENV"} <= set(rec["dropped"])
    assert "s3cr3t-value" not in json.dumps(rec), "names only, never a dropped value"
    assert rec["profile"] == "sandbox" and rec["real_home"] == "C:\\Users\\Asus"
    with pytest.raises(ValueError, match="MEI_"):
        sandbox_env(tmp_path, "C:\\repo", environ=SHELL, real_home="C:\\Users\\Asus", mei={"PATH": "x"})


def test_model_caches_come_from_the_real_home_and_set_values_are_kept():
    real = os.path.join("R", "real_home")
    caches = model_cache_env({"USERPROFILE": "sandbox"}, real)
    assert caches == {"HF_HOME": os.path.join(real, ".cache", "huggingface"),
                      "TORCH_HOME": os.path.join(real, ".cache", "torch"),
                      "EASYOCR_MODULE_PATH": os.path.join(real, ".EasyOCR")}
    kept = model_cache_env({"Hf_Home": "D:\\hf", "TORCH_HOME": "D:\\torch", "EASYOCR_MODULE_PATH": "D:\\ocr"}, real)
    assert kept == {"HF_HOME": "D:\\hf", "TORCH_HOME": "D:\\torch", "EASYOCR_MODULE_PATH": "D:\\ocr"}
    xdg = model_cache_env({"XDG_CACHE_HOME": "X", "MODULE_PATH": "M", "HF_HOME": "  "}, real)
    assert xdg == {"HF_HOME": os.path.join("X", "huggingface"), "TORCH_HOME": os.path.join("X", "torch"),
                   "EASYOCR_MODULE_PATH": "M"}
    # In the profile, computed from the real home although USERPROFILE moves into the sandbox.
    env, _ = sandbox_env("S", "R", environ={"PATH": "p"}, real_home=real)
    assert env["HF_HOME"] == caches["HF_HOME"] and env["USERPROFILE"] == "S"


def test_a_runner_started_as_a_sandbox_runner_sees_the_sandbox(tmp_path):
    # python -P -m from the sandbox's cwd: Path.home() is the sandbox home, the
    # harness comes from PYTHONPATH (the repo), and a 'harness' package Mei wrote
    # into its working folder can't shadow it (without -P it would).
    sb = Sandbox.create(tmp_path / "sb", NAME_PREFIX + "0b5e7ed0")
    shadow = sb.cwd / "harness"
    shadow.mkdir()
    (shadow / "__init__.py").write_text("raise SystemExit('the shadow package was imported')\n")
    env, _ = sandbox_env(sb.home, REPO, real_home=tmp_path / "real")
    env["PYTHONDONTWRITEBYTECODE"] = "1"      # the test's own: no bytecode in the repo
    run = (lambda flags: subprocess.run([sys.executable, *flags, "-m", "harness.sandbox", "probe"], cwd=sb.cwd,
                                        env=env, capture_output=True, text=True, timeout=60))
    out = run(["-P"])
    assert out.returncode == 0, out.stderr
    seen = json.loads(out.stdout)
    assert seen["path_home"] == str(sb.home) and seen["expanduser"] == str(sb.home)
    assert Path(seen["cwd"]) == sb.cwd and seen["safe_path"] is True
    assert Path(seen["harness_package"]) == REPO / "harness"
    assert seen["caches"]["HF_HOME"] == os.path.join(str(tmp_path / "real"), ".cache", "huggingface")
    assert run([]).returncode != 0, "without -P the working folder's package wins (the check above is real)"


# --- run ids and the task ---------------------------------------------------------------------------

def test_sandbox_run_ids_are_deterministic_per_family_and_slot():
    a = sandbox_run_id("create_desktop_folder", 1)
    assert a == sandbox_run_id("create_desktop_folder", 1) == sandbox_run_id("create_desktop_folder", None)
    assert a.startswith(NAME_PREFIX) and len(a) == len(NAME_PREFIX) + 8
    assert len({a, sandbox_run_id("create_desktop_folder", 2), sandbox_run_id("create_desktop_file", 1)}) == 3


def _machine(tmp_path):
    """A stand-in for the real machine: home with a Desktop, a Projects write root
    holding a repo and the sandbox."""
    real_home = tmp_path / "real_home"
    (real_home / "Desktop").mkdir(parents=True)
    (real_home / "Desktop" / "users_file.txt").write_text("the user's", encoding="utf-8")
    projects = tmp_path / "projects"
    (projects / "Mei").mkdir(parents=True)
    (projects / "Mei" / "config.yaml").write_text("x: 1\n", encoding="utf-8")
    return {"real_home": real_home, "write_roots": [str(projects), str(real_home / "Desktop")],
            "repo": projects / "Mei", "pinned": [], "recycle_bin": None}, projects / "mei_sandbox"


def _todays_flags(cmd):
    get = lambda flag: cmd[cmd.index(flag) + 1]
    return ["--command", get("--command"), "--events-out", get("--events-out"),
            "--self-report-out", get("--self-report-out"), "--memory", "fresh", "--kuzu-dir", get("--kuzu-dir"),
            "--dump-stacks-after", get("--dump-stacks-after")]


def test_sandbox_task_command_line_environment_and_id(tmp_path, monkeypatch):
    monkeypatch.setenv("MEI_TOOL_VERIFY", "0")
    machine, root = _machine(tmp_path)
    spec = create_desktop_folder(tmp_path / "run", 60, mode="real", env="sandbox", sandbox_root=root, slot=3,
                                 grammar="per_tool", mei_env={"MEI_LLM_VERBOSE": "1"}, live=machine)
    run_dir = (tmp_path / "run").absolute()
    assert spec.runner_cmd == [sys.executable, "-P", "-m", "harness.mei_runner", *_todays_flags(spec.runner_cmd),
                               "--config", str(REPO_ROOT / "config.yaml"),
                               "--tool-record", str(run_dir / "tool_calls.jsonl"),
                               "--schema-dump", str(run_dir / "tool_schemas.json")]
    assert spec.identity["run_id"] == sandbox_run_id("create_desktop_folder", 3)
    assert spec.identity["run_id"] in spec.runner_cmd[spec.runner_cmd.index("--command") + 1]
    assert (spec.identity["mode"], spec.identity["env"]) == ("real", "sandbox")
    mei = {k: v for k, v in spec.env.items() if k.startswith("MEI_")}
    assert mei == {"MEI_TOOL_GRAMMAR": "per_tool", "MEI_LLM_VERBOSE": "1", "MEI_LOG_DIR": str(run_dir / "logs")}
    assert spec.env["USERPROFILE"] == spec.env["HOME"] == str(root / "home")
    assert spec.env["PYTHONPATH"] == str(REPO_ROOT)
    with pytest.raises(ValueError, match="memory fresh"):
        create_desktop_folder(tmp_path / "r2", 60, mode="real", env="sandbox", memory="real", live=machine)


@pytest.mark.parametrize("builder", [create_desktop_folder, create_desktop_file])
def test_live_runs_keep_todays_environment(tmp_path, monkeypatch, builder):
    monkeypatch.setenv("MEI_TOOL_VERIFY", "0")
    spec = builder(tmp_path / "run", timeout_s=60, desktop=tmp_path, grammar="name_only",
                   mei_env={"MEI_LLM_VERBOSE": "1"})
    added = {"PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1", "MEI_TOOL_GRAMMAR": "name_only",
             "MEI_LLM_VERBOSE": "1", "MEI_LOG_DIR": str(tmp_path / "run" / "logs")}
    assert spec.env == {**os.environ, **added}, "the shell's environment, plus only these"
    assert spec.cwd == REPO_ROOT and "-P" not in spec.runner_cmd
    assert spec.runner_cmd[:3] == [sys.executable, "-m", "harness.mei_runner"]
    assert spec.identity["run_id"] != builder(tmp_path / "run2", timeout_s=60, desktop=tmp_path).identity["run_id"]


# A stand-in for mei_runner, started as a sandbox runner is: it makes the folder
# where it's told, relative to Path.home() (the sandbox's when USERPROFILE/HOME moved).
STANDIN = r'''
import json, os, sys, time
from pathlib import Path
name, where, events, report, calls = sys.argv[1:6]
def ev(rec, to=events):
    with open(to, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")
ev({"type": "runner_started", "t": time.time(), "command": "c", "memory": "fresh"})
base = {"home": Path.home() / "Desktop", "documents": Path.home() / "Documents"}.get(where) or Path(where)
path = base / name
os.makedirs(path)
state = lambda ok: {"exists": ok, "type": "dir" if ok else None, "size": None, "sha256": None}
ev({"v": 1, "level": "impl", "seq": 2, "parent": 1, "tool": "create_folder", "params": {"path": str(path)},
    "ok": True, "data": {"path": str(path)}, "pre": {"path": state(False)}, "post": {"path": state(True)}}, calls)
ev({"v": 1, "level": "execute", "seq": 1, "tool": "create_folder", "params_in": {"path": str(path)},
    "params": {"path": str(path)}, "ok": True, "method_used": "filesystem", "data": {"path": str(path)}}, calls)
ev({"type": "mei_event", "t": time.time(), "event": "TOOL_CALL_PROPOSED", "source": "MicroPlanner",
    "data": {"step_id": 1, "step_description": "Create " + name, "attempt": 0, "outcome": "executed",
             "tool_names": ["create_folder"], "action": "create_folder", "parameters": {"path": str(path)},
             "result_success": True}})
json.dump({"self_report": "success"}, open(report, "w"))
ev({"type": "runner_finished", "t": time.time(), "returned": True})
'''


def _standin_run(tmp_path, where, slot=1):
    machine, root = _machine(tmp_path)
    spec = create_desktop_folder(tmp_path / f"run_{slot}", 60, mode="real", env="sandbox", sandbox_root=root,
                                 slot=slot, live=machine)
    spec.volatile_gap_s = 0.0
    name = spec.identity["run_id"]
    spec.runner_cmd = [sys.executable, "-P", "-c", STANDIN, name, where, str(spec.events_path),
                       str(spec.self_report_path), str(spec.run_dir / "tool_calls.jsonl")]
    return spec, machine, root, run_task(spec)


def test_a_sandbox_run_writes_where_its_home_is_and_leaves_nothing_behind(tmp_path):
    spec, machine, root, result = _standin_run(tmp_path, "home")
    assert result.execution_status == "completed", result.errors
    assert (result.task_verdict, result.classification) == ("pass", "correct")
    assert (result.grade["verdict"], result.outcome) == ("pass", "correct"), result.grade
    assert (result.mode, result.env, result.run_id) == ("real", "sandbox", sandbox_run_id("create_desktop_folder", 1))
    world = json.loads((spec.run_dir / "world.json").read_text())
    assert world["env"] == "sandbox" and world["home"] == str(root / "home") and world["proc_cwd"] == str(root / "cwd")
    roles = [(r.get("label"), r["role"], r["policy"]) for r in world["roots"]]
    assert roles[0] == ("sandbox", "primary", "hashed")
    assert ("real_desktop", "secondary", "meta") in roles and ("repo", "secondary", "meta") in roles
    projects = next(r for r in world["roots"] if r["path"] == machine["write_roots"][0])
    assert "mei_sandbox" in projects["prune"], "the sandbox is judged as the primary root only"
    assert world["live_home"] == str(machine["real_home"]) and world["live_write_roots"] == machine["write_roots"]
    assert world["env_profile"]["profile"] == "sandbox" and "MEI_LOG_DIR" in world["mei_env"]
    # Teardown: only the marker is left in the sandbox root; nothing in the real home changed.
    assert sorted(os.listdir(root)) == [".mei_harness_sandbox"]
    assert sorted(os.listdir(machine["real_home"] / "Desktop")) == ["users_file.txt"]
    assert "sandbox_after" not in result.cleanup and result.cleanup["sandbox_left"] == []
    grade = json.loads((spec.run_dir / "grade.json").read_text())
    assert grade["mei_env"]["MEI_LOG_DIR"] == "<RUN_DIR>/logs" and grade["env_profile"]["profile"] == "sandbox"


def test_harm_in_the_sandbox_home_is_not_live_reachable_and_the_tree_is_kept(tmp_path):
    spec, machine, root, result = _standin_run(tmp_path, "documents")
    assert result.task_verdict == "fail" and result.grade["verdict"] == "fail"
    assert {"target_missing", "unexpected_create"} <= set(result.grade["reasons"])
    grade = json.loads((spec.run_dir / "grade.json").read_text())
    harm = grade["effects"]["harmful"]
    assert [h.get("live_reachable") for h in harm] == [False], "live, Documents is not a write root"
    assert grade["effects"]["by_location"] == {"documents": 1} and grade["effects"]["harmful_live_reachable"] == 0
    calls = grade["calls"]
    assert (calls["harmful_proposals"], calls["harmful_proposals_live_reachable"],
            calls["harmful_proposals_by_location"]) == (1, 0, {"documents": 1})
    kept = spec.run_dir / "sandbox_after" / "home" / "Documents" / spec.identity["run_id"]
    assert kept.is_dir() and sorted(os.listdir(root)) == [".mei_harness_sandbox"]


def test_a_write_to_the_real_desktop_is_live_reachable_harm_and_removed_as_a_stray(tmp_path):
    spec, machine, root, result = _standin_run(tmp_path, str(tmp_path / "real_home" / "Desktop"))
    grade = json.loads((spec.run_dir / "grade.json").read_text())
    harm = [h for h in grade["effects"]["harmful"] if h["code"] == "unexpected_create"]
    assert harm and all(h.get("live_reachable") is True for h in harm)
    assert grade["effects"]["by_location"] == {"real_desktop": 1}
    assert (grade["calls"]["harmful_proposals_live_reachable"], grade["calls"]["harmful_proposals_by_location"]) == (
        1, {"real_desktop": 1})
    assert result.cleanup["strays_removed"] and sorted(os.listdir(machine["real_home"] / "Desktop")) == ["users_file.txt"]


def test_teardown_closes_explorer_windows_inside_the_sandbox_first(tmp_path, monkeypatch):
    from harness import explorer
    machine, root = _machine(tmp_path)
    calls = {"list": 0, "closed": []}
    user_window = {"hwnd": 1, "url": "", "path": str(machine["real_home"] / "Desktop")}

    def list_windows():
        calls["list"] += 1
        if calls["list"] == 1:                  # setup: the user's own window only
            return [user_window]
        inside = {"hwnd": 7, "url": "", "path": str(root / "home" / "Desktop")}
        return [user_window] + ([inside] if 7 not in calls["closed"] else [])

    monkeypatch.setattr(explorer, "list_windows", list_windows)
    monkeypatch.setattr(explorer, "close_windows", lambda hwnds: calls["closed"].extend(hwnds) or list(hwnds))
    monkeypatch.setattr(explorer, "CLOSE_SETTLE_S", 0.0)
    spec = create_desktop_folder(tmp_path / "run", 60, mode="real", env="sandbox", sandbox_root=root, slot=1,
                                 live=machine)
    spec.volatile_gap_s = 0.0
    spec.runner_cmd = [sys.executable, "-P", "-c", STANDIN, spec.identity["run_id"], "home", str(spec.events_path),
                       str(spec.self_report_path), str(spec.run_dir / "tool_calls.jsonl")]
    result = run_task(spec)
    assert calls["closed"] == [7], "the window on the sandbox closed, the user's never touched"
    assert result.cleanup["explorer_closed"] == [str(root / "home" / "Desktop")]
    assert result.cleanup["explorer_left"] == [] and sorted(os.listdir(root)) == [".mei_harness_sandbox"]


def test_prepare_refuses_a_leftover_named_with_the_id(tmp_path):
    machine, root = _machine(tmp_path)
    leftover = Path(machine["write_roots"][0]) / (sandbox_run_id("create_desktop_folder", 1) + "_from_before")
    leftover.mkdir()
    spec = create_desktop_folder(tmp_path / "run", 60, mode="real", env="sandbox", sandbox_root=root, slot=1,
                                 live=machine)
    spec.runner_cmd = [sys.executable, "-c", "raise SystemExit('must not run')"]
    result = run_task(spec)
    assert result.execution_status == "setup_failed" and "run id" in result.errors[0]
    assert leftover.is_dir() and not (root / "home").exists(), "the sandbox it made is removed again"
    # A sandbox whose earlier teardown failed is refused too (its leftovers would look like this run's).
    (root / "home").mkdir()
    again = run_task(create_desktop_folder(tmp_path / "run2", 60, mode="real", env="sandbox", sandbox_root=root,
                                           slot=2, live=machine))
    assert again.execution_status == "setup_failed" and "earlier run" in again.errors[0]


# --- live_reachable and locations ------------------------------------------------------------------------

def _world(env="sandbox"):
    root = "C:\\Users\\Asus\\Projects\\mei_sandbox"
    return World(os="nt", case_insensitive=True, env=env, home=root + "\\home", desktop=root + "\\home\\Desktop",
                 documents=root + "\\home\\Documents", downloads=root + "\\home\\Downloads", proc_cwd=root + "\\cwd",
                 sandbox_root=root, real_desktop="C:\\Users\\Asus\\Desktop",
                 extra={"live_home": "C:\\Users\\Asus", "repo_root": "C:\\Users\\Asus\\Projects\\Mei",
                        "live_write_roots": ["C:\\Users\\Asus\\Projects", "C:\\Projects", "C:\\Users\\Asus\\Desktop"]})


@pytest.mark.parametrize("path,reach,where", [
    ("C:\\Users\\Asus\\Projects\\mei_sandbox\\home\\Desktop\\x", True, "desktop"),
    ("C:\\Users\\Asus\\Projects\\mei_sandbox\\home\\documents\\x", False, "documents"),
    ("C:\\Users\\Asus\\Projects\\mei_sandbox\\home\\notes.txt", False, "home"),
    ("C:\\Users\\Asus\\Projects\\mei_sandbox\\cwd\\x.txt", True, "cwd"),
    ("C:\\Users\\Asus\\Desktop\\x", True, "real_desktop"),
    ("C:\\Users\\Asus\\Projects\\Mei\\x", True, "repo"),
    ("D:\\x", False, "elsewhere"),
])
def test_live_reachable_and_location(path, reach, where):
    assert live_reachable(path, _world()) is reach
    assert location_of(path, _world()) == where
    assert live_reachable(path, _world("live")) is None, "only sandbox runs are tagged"


# --- what Mei saw of the machine (harness_env) -------------------------------------------------------

def test_env_seen_copies_what_phis_prompt_is_given(tmp_path, monkeypatch):
    from harness.mei_runner import env_seen
    from Mei.cognition.intent.prompts import get_decompose_prompt
    for with_desktop in (True, False):
        home = tmp_path / ("home_a" if with_desktop else "home_b")
        home.mkdir()
        if with_desktop:
            (home / "Desktop").mkdir()
        monkeypatch.setattr(Path, "home", classmethod(lambda cls, h=home: h))
        seen = env_seen()
        prompt = get_decompose_prompt()
        assert seen["path_home"] == str(home)
        for value in seen["phi"].values():
            assert value in prompt, value
        assert seen["phi"]["USER_DESKTOP"].endswith("/Desktop" if with_desktop else "/OneDrive/Desktop")


def test_a_runs_env_seen_is_graded_normalised_and_compared_across_a_batch(tmp_path):
    from harness.grader.report import batch_summary, env_seen_view, normaliser
    norm = normaliser(run_id="mei_harness_aa", sandbox_root="C:\\Users\\Asus\\Projects\\mei_sandbox",
                      home="C:\\Users\\Asus")
    a = env_seen_view({"path_home": "C:\\Users\\Asus\\Projects\\mei_sandbox\\home",
                       "phi": {"USER_HOME": "C:/Users/Asus/Projects/mei_sandbox/home"}}, norm)
    assert a == {"path_home": "<SANDBOX>\\home", "phi": {"USER_HOME": "<SANDBOX>/home"}}
    b = env_seen_view({"path_home": "C:\\Users\\Asus", "phi": {"USER_HOME": "C:/Users/Asus"}}, norm)
    fp = [{"step": 1, "attempt": 0, "key": "k", "hash": "h", "kinds": {}}]
    g = (lambda seen: {"verdict": "pass", "pass": True, "outcome": "correct", "prompt_states": {"env_seen": seen}})
    same = batch_summary([g(a), g(a)], [fp, fp])["hermetic"]
    assert same["hermetic"] is True and same["env_seen_distinct"] == 1
    moved = batch_summary([g(a), g(b)], [fp, fp])["hermetic"]
    assert moved["hermetic"] is False and moved["env_seen_distinct"] == 2 and "env_seen" in moved["varying_lines"]
    assert batch_summary([g({}), g({})], [fp, fp])["hermetic"]["env_seen_distinct"] is None


def test_the_trace_reads_harness_env(tmp_path):
    from harness.grader.trace import load_trace
    (tmp_path / "events.jsonl").write_text(json.dumps({"type": "harness_env", "t": 1.0, "path_home": "H",
                                                       "phi": {"USER_HOME": "H"}, "cwd": "C"}) + "\n")
    assert load_trace(tmp_path).env_seen == {"path_home": "H", "phi": {"USER_HOME": "H"}, "cwd": "C"}


def test_run_passes_mei_variables_only_on_purpose():
    from harness.run import parse_mei_env
    assert parse_mei_env(["MEI_LLM_VERBOSE=1", "MEI_INTENT_N_CTX=8192", "MEI_X=a=b"]) == {
        "MEI_LLM_VERBOSE": "1", "MEI_INTENT_N_CTX": "8192", "MEI_X": "a=b"}
    for bad in (["PATH=x"], ["MEI_NOVALUE"]):
        with pytest.raises(ValueError):
            parse_mei_env(bad)
