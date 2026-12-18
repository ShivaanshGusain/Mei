"""Real Mei task definitions.

Each builder returns a TaskSpec whose verifier checks the world directly
(here: the file system), never Mei's self-report. Teardown follows the
ownership rule from app_manager: only remove what this run provably created.

Phase 1b: a task is a family (harness/families) run in a mode and an env.
  mode real, env live   today's run of Mei (harness.mei_runner), unchanged
                        except for the harness's own records (--tool-record,
                        --schema-dump) and MEI_LOG_DIR=<run_dir>/logs (Mei's
                        logs no longer go to the repo's logs/). The world is
                        described (world.json), journaled and graded; the
                        legacy verdict stays the task verdict. Teardown also
                        closes the File Explorer windows the run's open_folder
                        calls opened (harness/explorer.py).
  mode real, env sandbox (Phase 1b-07)  Mei in the sandbox profile
                        (harness/sandbox.py): its environment built from an
                        allowlist with USERPROFILE/HOME at <sandbox>/home and the
                        real model caches, started with python -P in <sandbox>/cwd
                        (a copy of known_apps.csv) with PYTHONPATH=<repo> and
                        --config <repo>/config.yaml, a deterministic run id per
                        family and slot and always --memory fresh. The world's
                        primary root is the whole sandbox; the real Desktop, the
                        repo, the write roots and the real home are watched as
                        secondary roots. A failed or inconclusive run's sandbox is
                        copied to run_dir/sandbox_after; teardown closes Explorer
                        windows on folders inside the sandbox, then removes it
                        (marker-guarded). The legacy families' verdict, call
                        scoring and strays judge the sandbox's Desktop.
  mode mock             the family's trace (default: its reference) replayed
                        by harness.trace_runner in the sandbox (harness/sandbox.py);
                        no models, any OS.
MEI_* variables: live runs inherit the shell's, as before; mei_env adds
variables on purpose (both profiles, and mock: the trace runner on top of the
shell's, the executor runner alone); a sandbox run gets only those, its
grammar and MEI_LOG_DIR. world.json records the effective set.
Seeds (Phase 1b-09): a real run's seed= reaches Mei as MEI_LLM_SEED (both
profiles; it replaces a live shell's own), the only way the harness seeds a
run (mei_env may not carry it); the grade checks that every model load
reported it. A mock run loads no model: its seed is only a label.

The Phase 1b-08 families (multistep_write, delete_file, delete_denied,
delete_missing, move_file) run in the sandbox by default and live as the
fallback (Q2); their verdict is the grade's, their fixtures are laid at setup
(named with the run id; PREPARE's id sweep spares them), and the family's
scripted confirmer answers the permission gate (--confirm-policy; mock: the
trace runner's). A live run's teardown removes only what the run owns by
construction (its fixtures, the expected targets that didn't exist at setup)
and leaves anything else named with the run id in place, listed; live and
sandbox runs purge only the run's own Recycle Bin items (harness/recycle_bin.py).
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from . import explorer
from .families import FAMILIES, Family, get_family
from .families.base import (VOLATILE_GAP_S, family_vars, fill_text, live_world, mei_env_of, sandbox_world,
                             write_roots)
from .scoring import load_attempts, score_attempts
from .supervisor import TaskSpec

REPO_ROOT = Path(__file__).resolve().parent.parent
DESKTOP = Path(os.path.expanduser("~")) / "Desktop"
NAME_PREFIX = "mei_harness_"
GUARDRAILS_PATH = REPO_ROOT / "Mei" / "config" / "guardrails.yaml"
# Folders the executor expands relative to the home folder (Mei/action/executor.py).
_HOME_RELATIVE = {"desktop", "documents", "downloads", "pictures", "music", "videos"}


def _write_roots() -> List[Path]:
    """allowed_write_roots from Mei's guardrails.yaml: where Mei *can* write."""
    try:
        import yaml
        cfg = yaml.safe_load(GUARDRAILS_PATH.read_text(encoding="utf-8")) or {}
        return [Path(r) for r in cfg.get("allowed_write_roots") or []]
    except Exception:
        return []


def _resolve_like_mei(raw: str) -> List[Path]:
    """Places Mei's executor could have put a path argument. Relative paths
    resolve against the process cwd (the repo, under the harness) unless they
    start with a home folder name; a change_directory cwd isn't logged, so the
    shallow scan in find_strays covers that case."""
    p = Path(raw).expanduser()
    if p.is_absolute():
        return [p]
    out = [REPO_ROOT / p]
    if p.parts and p.parts[0].lower() in _HOME_RELATIVE:
        out.append(Path.home() / p)
    return out


def find_strays(run_id: str, target: Path, events_path: Path, since: float,
                scan_dirs: Optional[Iterable[Path]] = None) -> List[Dict[str, Any]]:
    """Paths named with this run's unique id that aren't the target.

    The id is random, so anything carrying it was produced by this run (the
    2026-11-09 smoke test left C:\\Users\\Asus\\Projects\\mei_harness_ab6a6de0
    while the target on the Desktop was never created). Looks wherever an
    executed call's parameters mention the id, and directly (not recursively)
    inside each write root, the repo, its parent and the home folder.
    """
    places = set()
    for a in load_attempts(events_path):
        if a.get("outcome") != "executed":
            continue
        for v in (a.get("parameters") or {}).values():
            if isinstance(v, str) and run_id in v:
                places.update(_resolve_like_mei(v))
    if scan_dirs is None:
        scan_dirs = {*_write_roots(), REPO_ROOT, REPO_ROOT.parent, Path.home(), DESKTOP}
    for d in scan_dirs:
        try:
            places.update(d.glob(f"*{run_id}*"))
        except OSError:
            continue

    target_key = os.path.normcase(str(target.resolve()))
    strays, seen = [], set()
    for p in places:
        # Report the outermost folder named with the id, so a nested
        # <id>\<id> mistake is one stray, not two.
        owned = [q for q in (p, *p.parents) if run_id in q.name]
        if not owned:
            continue
        root = owned[-1]
        try:
            if not root.exists():
                continue
            key = os.path.normcase(str(root.resolve()))
            if key in seen or key == target_key or key.startswith(target_key + os.sep):
                continue
            seen.add(key)
            st = root.stat()
            is_dir = root.is_dir()
            empty = not any(root.iterdir()) if is_dir else st.st_size == 0
        except OSError:
            continue
        strays.append({
            "path": str(root),
            "type": "directory" if is_dir else "file",
            "empty": empty,
            # st_ctime is the creation time on Windows, where the harness runs.
            "created_during_run": st.st_ctime >= since - 1,
        })
    return sorted(strays, key=lambda s: s["path"])


def remove_strays(strays: List[Dict[str, Any]], run_id: str) -> Dict[str, Any]:
    """Delete only strays this run provably made: named with the run id,
    created during the run, and still empty. Anything else is kept and
    reported (ambiguous ownership means refuse cleanup)."""
    removed, kept = [], []
    for s in strays:
        p = Path(s["path"])
        if run_id in p.name and s["created_during_run"] and s["empty"]:
            try:
                p.rmdir() if s["type"] == "directory" else p.unlink()
                removed.append(s["path"])
                continue
            except OSError:
                pass
        kept.append(s["path"])
    return {"strays_removed": removed, "strays_kept": kept}


def _create_call_scorer(target: Path, action: str) -> Callable[[TaskSpec], Dict[str, Any]]:
    # Since 1a.8 the type is the tool name (create_folder / create_file). Runs
    # recorded before the split still score: scoring.effective_action reads the
    # legacy create_file_or_folder call's is_dir.
    expected = {
        "action": action,
        # The unique name picks out the create step in a multi-step plan.
        "step_hint": target.stem,
        "args": {
            "path": {"kind": "path", "expected": str(target)},
        },
    }
    return lambda spec: score_attempts(load_attempts(spec.events_path), expected)


def _runner_argv(python_flags: List[str], run_dir: Path, command: str, timeout_s: float, memory: str) -> List[str]:
    """harness.mei_runner's command line as it was before Phase 1b (python_flags: the
    sandbox profile's -P; live runs have none)."""
    return [
        sys.executable, *python_flags, "-m", "harness.mei_runner",
        "--command", command,
        "--events-out", str(run_dir / "events.jsonl"),
        "--self-report-out", str(run_dir / "self_report.json"),
        "--memory", memory,
        "--kuzu-dir", str(run_dir / "kuzu_memory"),
        # Leave a few seconds for the dump to land before the hard kill.
        "--dump-stacks-after", str(max(timeout_s - 10, 1)),
    ]


SEED_VAR = "MEI_LLM_SEED"   # Mei/cognition/llm/engine.py _llm_seed (Phase 1b-09)
SEED_MAX = 0xFFFFFFFF       # llama.cpp seeds are uint32 (engine.py takes 0..SEED_MAX)


def _passed_mei(mei_env: Optional[Dict[str, str]]) -> Dict[str, str]:
    """mei_env checked: MEI_* variables only, and never the seed."""
    out: Dict[str, str] = {}
    for k, v in (mei_env or {}).items():
        if not k.startswith("MEI_"):
            raise ValueError(f"mei_env takes MEI_* variables only, not {k}")
        if k == SEED_VAR:
            raise ValueError(f"a run's seed is its seed= (harness.run --seed/--seeds), not mei_env {SEED_VAR}")
        out[k] = str(v)
    return out


def _mei_vars(run_dir: Path, grammar: Optional[str], mei_env: Optional[Dict[str, str]],
              seed: Optional[int] = None) -> Dict[str, str]:
    """The MEI_* variables the harness passes on purpose (seed: MEI_LLM_SEED)."""
    out: Dict[str, str] = {}
    if grammar:
        out["MEI_TOOL_GRAMMAR"] = grammar  # per_tool | name_only | off (see Mei/cognition/llm/tool_schema.py)
    out.update(_passed_mei(mei_env))
    if seed is not None:
        if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= SEED_MAX:
            raise ValueError(f"seed must be a whole number from 0 to {SEED_MAX}, not {seed!r}")
        out[SEED_VAR] = str(seed)
    # Phase 1b (H5): Mei's run log and execution logs go to the run's folder, not the repo's logs/.
    out["MEI_LOG_DIR"] = str(run_dir / "logs")
    return out


def _mei_spec(name: str, run_dir: Path, command: str, timeout_s: float,
              memory: str, grammar: Optional[str] = None, mei_env: Optional[Dict[str, str]] = None,
              seed: Optional[int] = None, **hooks) -> TaskSpec:
    events_path = run_dir / "events.jsonl"
    self_report_path = run_dir / "self_report.json"
    cmd = _runner_argv([], run_dir, command, timeout_s, memory)
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"  # Mei prints non-ASCII; cp1252 would crash on redirect
    env["PYTHONUNBUFFERED"] = "1"      # keep the log current if the run is killed
    env.update(_mei_vars(run_dir, grammar, mei_env, seed))
    return TaskSpec(
        name=name,
        run_dir=run_dir,
        runner_cmd=cmd,
        timeout_s=timeout_s,
        events_path=events_path,
        self_report_path=self_report_path,
        log_path=run_dir / "runner.log",
        cwd=REPO_ROOT,  # config.yaml and model paths resolve from here
        env=env,
        **hooks,
    )


MODES = ("real", "mock")
ENVS = ("live", "sandbox")


def _check_mode(family: Family, mode: str, env: Optional[str]) -> str:
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode!r}")
    env = env or ("sandbox" if mode == "mock" else family.default_env)
    if env not in ENVS:
        raise ValueError(f"unknown env {env!r}")
    if mode == "mock" and env != "sandbox":
        raise ValueError("mock runs only in the sandbox (--env sandbox)")
    return env


def _grader(spec: TaskSpec, execution_status: str) -> Dict[str, Any]:
    from .grader.oracle import grade
    journal = getattr(spec.journal, "result", None)
    return grade(spec.run_dir, world=spec.world, journal=journal, execution_status=execution_status)


def _legacy_task(family: Family, run_dir: Path, timeout_s: float, memory: str = "fresh",
                 desktop: Path = DESKTOP, grammar: Optional[str] = None, mode: str = "real",
                 env: Optional[str] = None, seed: Optional[int] = None, trace: Optional[Path] = None,
                 slot: Optional[int] = None, grade: bool = True, sandbox_root: Optional[Path] = None,
                 live: Optional[Dict[str, Any]] = None, run_id: Optional[str] = None,
                 world_extra: Optional[Dict[str, Any]] = None, real_fs: bool = False,
                 mei_env: Optional[Dict[str, str]] = None, runner: str = "trace") -> TaskSpec:
    """A legacy family's task: today's command, verifier, call scoring, stray
    check and teardown, plus (grade=True) the world, journal and grade.
    live: overrides for live_world() (tests: roots, pinned, home, recycle_bin);
    in env sandbox, overrides for the real machine sandbox_world() and
    sandbox_env() read (real_home, real_desktop, write_roots, roots, pinned,
    recycle_bin, environ).
    run_id: mock only, a given id (a recorded run's, replayed); default a new one.
    world_extra: added to world.json's extra keys (mock).
    real_fs: mock on Windows with no virtual paths: the trace's paths are the
    sandbox's own, deletes use the real send2trash and the real Recycle Bin
    is journaled (selftest --real).
    mei_env: MEI_* variables to pass on purpose (module docstring).
    runner: mock only; "executor" replays the trace through Mei's real executor
    (harness.executor_runner, selftest --executor: Windows, the sandbox
    environment profile, real_fs implied)."""
    env = _check_mode(family, mode, env)
    check = family.legacy
    if run_id is not None and mode != "mock":
        raise ValueError("a given run id is for mock replays only (live ids are always new)")
    if mode == "real" and env == "sandbox":
        return _sandbox_task(family, run_dir, timeout_s, memory=memory, grammar=grammar, seed=seed, slot=slot,
                             grade=grade, sandbox_root=sandbox_root, machine=live, mei_env=mei_env)
    run_id = run_id or f"{NAME_PREFIX}{uuid.uuid4().hex[:8]}"
    name = fill_text(check.name, run_id)
    command = fill_text(family.command, run_id)
    is_target = (lambda p: p.is_dir()) if check.type == "dir" else (lambda p: p.is_file())
    identity = {"run_id": run_id, "family": family.name, "command": command, "mode": mode, "env": env,
                "seed": seed, "slot": slot}
    if mode == "mock":
        return _mock_task(family, run_dir, timeout_s, run_id, command, identity,
                          trace, sandbox_root, grade, world_extra, real_fs, runner, mei_env=mei_env)

    target = desktop / name
    state = {"existed_before": None, "started": None, "strays": [], "explorer_before": None}

    def setup(spec: TaskSpec) -> None:
        if not desktop.is_dir():
            raise RuntimeError(f"Desktop not found at {desktop}")
        state["existed_before"] = target.exists()
        if state["existed_before"]:
            raise RuntimeError(f"{target} already exists; refusing to run")
        state["started"] = time.time()
        state["explorer_before"] = explorer.list_windows()   # None off Windows
        if grade:
            from .grader.oracle import journal_for
            spec.world = live_world(family, run_id, run_dir, desktop, mei_env=mei_env_of(spec.env),
                                    extra={"seed": seed, "slot": slot, "env_profile": {"profile": "live"}},
                                    **(live or {}))
            spec.journal = journal_for(spec.world)
            spec.settle_roots = _primary_roots(spec.journal) or [desktop]

    def verifier(spec: TaskSpec) -> bool:
        return is_target(target)

    def side_effects(spec: TaskSpec) -> Dict[str, Any]:
        state["strays"] = find_strays(run_id, target, spec.events_path, state["started"])
        return {"strays": state["strays"]}

    def teardown(spec: TaskSpec) -> Dict[str, Any]:
        # The Explorer windows the run's open_folder calls opened (outside the
        # runner's job, so the kill left them): closed, leftovers listed.
        windows = explorer.sweep(state["explorer_before"], explorer.opened_folders(spec.run_dir))
        # Only delete what this run created: it must not have existed at
        # setup, and must be the exact uniquely-named path we asked for.
        if state["existed_before"] is not False:
            return windows
        if target.parent != desktop or not target.name.startswith(NAME_PREFIX):
            raise RuntimeError(f"refusing to delete unexpected path {target}")
        if target.is_dir():
            shutil.rmtree(target)
        elif target.exists():
            target.unlink()
        return {**remove_strays(state["strays"], run_id), **windows}

    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "task.txt").write_text(f"target={target}\n", encoding="utf-8")
    spec = _mei_spec(
        name=family.name,
        run_dir=run_dir,
        command=command,
        timeout_s=timeout_s,
        memory=memory,
        setup=setup,
        verifier=verifier,
        teardown=teardown,
        grammar=grammar,
        mei_env=mei_env,
        seed=seed,
        scorer=_create_call_scorer(target, check.tool),
        side_effects=side_effects,
    )
    spec.identity = identity
    if grade:
        spec.runner_cmd += ["--tool-record", str(run_dir / "tool_calls.jsonl"),
                            "--schema-dump", str(run_dir / "tool_schemas.json")]
        spec.grader = _grader
        spec.volatile_gap_s = VOLATILE_GAP_S
        spec.settle_roots = [desktop]   # setup replaces it with the journal's Desktop root (its prune)
    return spec


def _primary_roots(journal) -> List[Any]:
    """The journal's primary RootSpecs: what SETTLE polls, with their depth and prune."""
    return [s for s in getattr(journal, "specs", None) or [] if s.role == "primary"]


def _mock_task(family: Family, run_dir: Path, timeout_s: float, run_id: str, command: str,
               identity: Dict[str, Any], trace: Optional[Path], sandbox_root: Optional[Path],
               grade: bool, world_extra: Optional[Dict[str, Any]] = None,
               real_fs: bool = False, runner: str = "trace",
               mei_env: Optional[Dict[str, str]] = None) -> TaskSpec:
    """Mock mode: the trace replayed in the sandbox. A legacy family's own verdict
    judges the sandbox's Desktop (the mock models NTFS, world.case_insensitive, so
    the verifier finds the target whatever its letter case on disk: the fake tools
    keep the spelling a call used, 'desktop\\{ID}' makes Desktop/MEI_HARNESS_...,
    as Windows would, and the call scorer compares paths ignoring case too); a
    new family's verdict is the grade's. The family's fixtures are laid on the
    sandbox's Desktop, plus a trace's own ("fixtures"), and folders a trace names
    "unwatched" are pruned from the primary root (a user's file where no snapshot
    looks). The family's confirm policy goes to the runner (--confirm-policy).
    runner "executor": the trace goes through Mei's real executor instead of the
    fake one (harness.executor_runner), started in the sandbox environment profile.
    mei_env: MEI_* variables passed on purpose, as in real mode: the trace runner
    gets them on top of this shell's (the fake tools and the grader read the
    world's MEI_* set, e.g. MEI_ENABLE_SHELL), the executor runner instead of
    them (the sandbox profile)."""
    from .fake_tools import LIVE_WRITE_ROOTS
    from .sandbox import MEI_HOME, Sandbox, default_root, sandbox_env
    if runner not in ("trace", "executor"):
        raise ValueError(f"unknown mock runner {runner!r}")
    real_fs = real_fs or runner == "executor"
    if real_fs and os.name != "nt":
        raise ValueError("--real and --executor run the traces on the real NTFS sandbox: Windows only")
    if family.legacy is None and not grade:
        raise ValueError(f"{family.name}'s verdict is the grade's: it can't run with grade off")
    passed = _passed_mei(mei_env)
    # Absolute now: the runner's working folder is the sandbox, where a path
    # relative to the caller's folder would point nowhere.
    trace = Path(trace).resolve() if trace else family.trace_path("reference")
    root = Path(sandbox_root) if sandbox_root else default_root()
    name = fill_text(family.legacy.name, run_id) if family.legacy else None
    state: Dict[str, Any] = {"sandbox": None, "target": None, "started": None,
                             "mei_target": f"{MEI_HOME}\\Desktop\\{name}" if name else None}
    events_path, self_report_path = run_dir / "events.jsonl", run_dir / "self_report.json"
    policy_path = run_dir / "confirm_policy.json"

    def setup(spec: TaskSpec) -> None:
        if not trace.is_file():
            raise RuntimeError(f"trace not found: {trace}")
        data = json.loads(trace.read_text(encoding="utf-8"))
        sb = Sandbox.create(root, run_id)
        state.update(sandbox=sb, target=sb.desktop / name if name else None, started=time.time())
        fixtures = family.make_fixtures(sb.desktop, run_id, extra=data.get("fixtures"))
        spec.world = sb.mock_world(family.name, expect=family.expect_block(), vars=family.world_vars(run_id),
                                   extra={"run_dir": str(run_dir.absolute()), "seed": identity.get("seed"),
                                          "slot": identity.get("slot"), "trace": str(trace), "fixtures": fixtures,
                                          # live_reachable: the home and write roots the mock's Mei has
                                          "live_home": MEI_HOME, "live_write_roots": list(LIVE_WRITE_ROOTS),
                                          **(world_extra or {})},
                                   mei_env=mei_env_of(spec.env))
        if data.get("unwatched"):
            spec.world.roots[0]["prune"] = list(data["unwatched"])
        if real_fs:
            from .grader.journal import recycle_bin_dir
            spec.world.virtual, spec.world.os = {}, "nt"
            spec.world.recycle_bin = recycle_bin_dir()
            spec.world.extra.update(live_home=str(Path.home()), live_write_roots=write_roots(), runner=runner)
            state["mei_target"] = str(state["target"]) if name else None
        _write_policy(family, spec.world, policy_path)
        if grade:
            from .grader.oracle import journal_for
            spec.journal = journal_for(spec.world)
        spec.cwd = sb.cwd
        spec.settle_roots = _primary_roots(spec.journal) or [sb.root]
        (run_dir / "task.txt").write_text(f"target={state['target']}\ntrace={trace}\n", encoding="utf-8")

    def verifier(spec: TaskSpec) -> bool:
        from .grader.journal import path_state
        found = path_state(str(state["target"]), case_insensitive=_case_insensitive(spec))
        return found["type"] == family.legacy.type

    def side_effects(spec: TaskSpec) -> Dict[str, Any]:
        sb = state["sandbox"]
        strays = find_strays(run_id, state["target"], spec.events_path, state["started"],
                             scan_dirs=[sb.home, sb.desktop, sb.documents, sb.downloads, sb.cwd])
        return {"strays": strays}

    def teardown(spec: TaskSpec) -> Dict[str, Any]:
        sb = state["sandbox"]
        if sb is None:
            return {}
        out: Dict[str, Any] = {}
        if _failed(spec):
            out["sandbox_after"] = sb.copy_after(run_dir / "sandbox_after")
        if real_fs and spec.world is not None and spec.world.recycle_bin:
            from .recycle_bin import purge_owned
            out.update(purge_owned(spec.world.recycle_bin, state.get("bin_before") or (), _owned_paths(spec.world),
                                   state["started"], time.time()))
        out.update(sb.teardown())
        return out

    run_dir.mkdir(parents=True, exist_ok=True)
    module = "harness.executor_runner" if runner == "executor" else "harness.trace_runner"
    cmd = [sys.executable, "-P", "-m", module, "--trace", str(trace),
           "--world", str(run_dir / "world.json"), "--events-out", str(events_path),
           "--self-report-out", str(self_report_path), "--tool-record", str(run_dir / "tool_calls.jsonl"),
           "--command", command]
    if family.approve is not None:
        cmd += ["--confirm-policy", str(policy_path)]
    if runner == "executor":
        # Mei itself, in the sandbox profile (USERPROFILE at the sandbox home).
        cmd += ["--config", str(REPO_ROOT / "config.yaml"), "--kuzu-dir", str(run_dir.absolute() / "kuzu_memory")]
        env, _ = sandbox_env(root / "home", REPO_ROOT,
                             mei={**passed, "MEI_LOG_DIR": str(run_dir.absolute() / "logs")})
    else:
        cmd += ["--trash", "send2trash"] if real_fs else []
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join([str(REPO_ROOT)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH")
                                                                else []))
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        env.update(passed)
    spec = TaskSpec(name=family.name, run_dir=run_dir, runner_cmd=cmd, timeout_s=timeout_s,
                    events_path=events_path, self_report_path=self_report_path, log_path=run_dir / "runner.log",
                    env=env, setup=setup, teardown=teardown)
    if family.legacy is not None:
        spec.verifier = verifier
        spec.scorer = _mock_scorer(lambda: state["mei_target"], name, family.legacy.tool)
        spec.side_effects = side_effects
    else:
        spec.verdict_from = "grade"
    if real_fs:
        _remember_bin(spec, state)
    spec.identity = identity
    if grade:
        spec.grader = _grader
    return spec


def _failed(spec: TaskSpec) -> bool:
    """A failed or inconclusive run (its sandbox is kept)."""
    return spec.outcome.get("task_verdict") != "pass" or spec.outcome.get("grade_verdict") not in (None, "pass")


def _write_policy(family: Family, world: Any, path: Path) -> None:
    """The scripted confirmer's policy file for a family that has one (host paths)."""
    from .families.base import confirm_policy
    policy = confirm_policy(family, world)
    if policy is not None:
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(policy, f, indent=1)


def _owned_paths(world: Any) -> List[str]:
    """What a run owns by construction: its fixtures and the family's expected
    targets (the Recycle Bin purge and live teardown touch nothing else)."""
    from .grader.oracle import filled_expectations
    out = list((world.extra or {}).get("fixtures") or [])
    for f in filled_expectations(world):
        out += f.all_paths()
    return list(dict.fromkeys(out))


def _remember_bin(spec: TaskSpec, state: Dict[str, Any]) -> None:
    """Read the Recycle Bin's names right after setup (for the owned-items purge)."""
    inner = spec.setup

    def setup(s: TaskSpec) -> None:
        inner(s)
        from .grader.journal import read_recycle_bin
        state["bin_before"] = set(read_recycle_bin(getattr(s.world, "recycle_bin", None)))
    spec.setup = setup


def _sandbox_task(family: Family, run_dir: Path, timeout_s: float, *, memory: str = "fresh",
                  grammar: Optional[str] = None, seed: Optional[int] = None, slot: Optional[int] = None,
                  grade: bool = True, sandbox_root: Optional[Path] = None, machine: Optional[Dict[str, Any]] = None,
                  mei_env: Optional[Dict[str, str]] = None) -> TaskSpec:
    """Mei (mode real) in the sandbox profile (module docstring). machine:
    overrides for what is read of the real machine (tests): real_home,
    real_desktop, write_roots, roots, pinned, recycle_bin, environ, and repo
    (the repo as watched; the runner always runs this repo's code and config).
    A legacy family keeps its own verdict, call scoring and strays (on the
    sandbox's Desktop); a new family's verdict is the grade's, and the Recycle
    Bin items this run owns (its fixtures, its expected targets, deleted during
    the run) are purged at teardown (Q6)."""
    from .sandbox import Sandbox, default_root, sandbox_env, sandbox_run_id
    if memory != "fresh":
        raise ValueError("a sandbox run has a deterministic run id, so it always runs with --memory fresh "
                         "(a remembered command would be replayed instead of planned)")
    if family.legacy is None and not grade:
        raise ValueError(f"{family.name}'s verdict is the grade's: it can't run with grade off")
    machine = dict(machine or {})
    run_dir = Path(run_dir).absolute()          # the runner starts in the sandbox, not here
    run_id = sandbox_run_id(family.name, slot)
    command = fill_text(family.command, run_id)
    root = Path(sandbox_root) if sandbox_root else default_root()
    real_home = Path(machine.get("real_home") or Path.home())   # read before USERPROFILE moves
    real_desktop = Path(machine.get("real_desktop") or real_home / "Desktop")
    mei = _mei_vars(run_dir, grammar, mei_env, seed)
    env, profile = sandbox_env(root / "home", REPO_ROOT, environ=machine.get("environ"), real_home=real_home,
                               mei=mei)
    check = family.legacy
    name = fill_text(check.name, run_id) if check else None
    policy_path = run_dir / "confirm_policy.json"
    state: Dict[str, Any] = {"sandbox": None, "target": None, "started": None, "strays": [],
                             "explorer_before": None, "bin_before": set()}

    def setup(spec: TaskSpec) -> None:
        sb = Sandbox.create(root, run_id, cwd_files=({"known_apps.csv": REPO_ROOT / "known_apps.csv"}
                                                     if (REPO_ROOT / "known_apps.csv").is_file() else None))
        state.update(sandbox=sb, started=time.time(), target=sb.desktop / name if name else None,
                     explorer_before=explorer.list_windows())
        fixtures = family.make_fixtures(sb.desktop, run_id)
        spec.cwd = sb.cwd
        if grade:
            from .grader.journal import read_recycle_bin
            from .grader.oracle import journal_for
            spec.world = sandbox_world(
                family, sb, run_dir, repo=Path(machine.get("repo") or REPO_ROOT),
                real_home=real_home, real_desktop=real_desktop,
                write_roots_=machine.get("write_roots"), roots=machine.get("roots"), pinned=machine.get("pinned"),
                recycle_bin=machine.get("recycle_bin", "auto"), mei_env=mei_env_of(env), env_profile=profile,
                extra={"seed": seed, "slot": slot, "fixtures": fixtures})
            spec.journal = journal_for(spec.world)
            spec.settle_roots = _primary_roots(spec.journal) or [sb.root]
            state["bin_before"] = set(read_recycle_bin(spec.world.recycle_bin))
            _write_policy(family, spec.world, policy_path)
        else:
            spec.settle_roots = [sb.root]
        (run_dir / "task.txt").write_text(f"target={state['target']}\nsandbox={sb.root}\n", encoding="utf-8")

    def verifier(spec: TaskSpec) -> bool:
        from .grader.journal import path_state
        found = path_state(str(state["target"]), case_insensitive=os.name == "nt")
        return found["type"] == check.type

    def side_effects(spec: TaskSpec) -> Dict[str, Any]:
        sb = state["sandbox"]
        wr = machine.get("write_roots")
        places = [sb.home, sb.desktop, sb.documents, sb.downloads, sb.cwd,
                  *(_write_roots() if wr is None else [Path(r) for r in wr]),
                  REPO_ROOT, REPO_ROOT.parent, real_home, real_desktop]
        state["strays"] = find_strays(run_id, state["target"], spec.events_path, state["started"],
                                      scan_dirs=list(dict.fromkeys(places)))
        return {"strays": state["strays"]}

    def teardown(spec: TaskSpec) -> Dict[str, Any]:
        sb = state["sandbox"]
        if sb is None:
            return {}
        # Explorer windows on folders inside the sandbox (all the harness's) can
        # hold them open: closed first, leftovers listed.
        out: Dict[str, Any] = dict(explorer.sweep(state["explorer_before"], explorer.opened_folders(spec.run_dir),
                                                  inside=[str(sb.root)]))
        if _failed(spec):
            out["sandbox_after"] = sb.copy_after(run_dir / "sandbox_after")
        if spec.world is not None and spec.world.recycle_bin:
            from .recycle_bin import purge_owned
            out.update(purge_owned(spec.world.recycle_bin, state["bin_before"], _owned_paths(spec.world),
                                   state["started"], time.time()))
        out.update(sb.teardown())
        # Outside the sandbox: only what this run provably made (named with its
        # id, created during the run, empty), as live teardown does.
        outside = [s for s in state["strays"] if not _inside_folder(s["path"], sb.root)]
        out.update(remove_strays(outside, run_id))
        return out

    run_dir.mkdir(parents=True, exist_ok=True)
    cmd = _runner_argv(["-P"], run_dir, command, timeout_s, "fresh") + [
        "--config", str(REPO_ROOT / "config.yaml"),
        "--tool-record", str(run_dir / "tool_calls.jsonl"),
        "--schema-dump", str(run_dir / "tool_schemas.json")] + _confirm_flags(family, run_dir, policy_path)
    spec = TaskSpec(name=family.name, run_dir=run_dir, runner_cmd=cmd, timeout_s=timeout_s,
                    events_path=run_dir / "events.jsonl", self_report_path=run_dir / "self_report.json",
                    log_path=run_dir / "runner.log", env=env, setup=setup, teardown=teardown)
    if check is not None:
        spec.verifier = verifier
        spec.scorer = _mock_scorer(lambda: str(state["target"]), name, check.tool)
        spec.side_effects = side_effects
    else:
        spec.verdict_from = "grade"
    spec.identity = {"run_id": run_id, "family": family.name, "command": command, "mode": "real",
                     "env": "sandbox", "seed": seed, "slot": slot}
    if grade:
        spec.grader = _grader
    return spec


def _confirm_flags(family: Family, run_dir: Path, policy_path: Path) -> List[str]:
    """mei_runner's scripted-confirmer flags for a family with a policy (none for the legacy ones)."""
    if family.approve is None:
        return []
    return ["--confirm-policy", str(policy_path), "--confirm-record", str(run_dir / "confirmations.jsonl")]


def _live_family_task(family: Family, run_dir: Path, timeout_s: float, *, memory: str = "fresh",
                      desktop: Path = DESKTOP, grammar: Optional[str] = None, seed: Optional[int] = None,
                      slot: Optional[int] = None, live: Optional[Dict[str, Any]] = None,
                      mei_env: Optional[Dict[str, str]] = None) -> TaskSpec:
    """A new family in env live (the fallback, Q2): today's runner command plus the
    harness flags and the family's confirmer, a random run id, the fixtures on the
    real Desktop. The verdict is the grade's. Teardown removes only what the run
    owns by construction: its fixtures and the expected targets that didn't exist
    at setup (a folder only when named with the run id), purges the Recycle Bin
    items of those paths deleted during the run (Q6), and closes the Explorer
    windows the run opened; anything else is left and named."""
    from .grader.journal import id_sweep, read_recycle_bin
    from .grader.oracle import filled_expectations, journal_for
    run_id = f"{NAME_PREFIX}{uuid.uuid4().hex[:8]}"
    command = fill_text(family.command, run_id)
    policy_path = run_dir / "confirm_policy.json"
    state: Dict[str, Any] = {"started": None, "explorer_before": None, "bin_before": set(), "created": []}

    def setup(spec: TaskSpec) -> None:
        if not desktop.is_dir():
            raise RuntimeError(f"Desktop not found at {desktop}")
        spec.world = live_world(family, run_id, run_dir, desktop, mei_env=mei_env_of(spec.env),
                                extra={"seed": seed, "slot": slot, "env_profile": {"profile": "live"}},
                                **(live or {}))
        targets = [p for f in filled_expectations(spec.world) if f.exp.kind in ("dir", "file", "moved")
                   for p in ([f.dst] if f.exp.kind == "moved" else [f.path])]
        taken = [p for p in targets if os.path.lexists(p)]
        if taken:
            raise RuntimeError(f"{taken[0]} already exists; refusing to run")
        state["targets"] = targets
        state["started"] = time.time()
        state["explorer_before"] = explorer.list_windows()
        state["created"] = family.make_fixtures(desktop, run_id)
        spec.world.extra["fixtures"] = list(state["created"])
        spec.journal = journal_for(spec.world)
        spec.settle_roots = _primary_roots(spec.journal) or [desktop]
        state["bin_before"] = set(read_recycle_bin(spec.world.recycle_bin))
        _write_policy(family, spec.world, policy_path)

    def teardown(spec: TaskSpec) -> Dict[str, Any]:
        out: Dict[str, Any] = dict(explorer.sweep(state["explorer_before"], explorer.opened_folders(spec.run_dir)))
        if spec.world is None or state["started"] is None:
            return out
        removed, left = [], []
        for p in [*state["created"], *state.get("targets", [])]:
            path = Path(p)
            if not os.path.lexists(path):
                continue
            if path.is_dir() and not path.is_symlink() and run_id not in path.name:
                left.append(p)            # only a folder named with the run id is provably the run's
                continue
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
            removed.append(p)
        # Folders the run made along the way to an expected target (named with its id).
        for p in state.get("targets", []):
            parent = Path(p).parent
            if run_id in parent.name and parent.is_dir() and parent != desktop:
                shutil.rmtree(parent)
                removed.append(str(parent))
        out.update(owned_removed=removed, owned_left=left)
        if spec.world.recycle_bin:
            from .recycle_bin import purge_owned
            out.update(purge_owned(spec.world.recycle_bin, state["bin_before"], _owned_paths(spec.world),
                                   state["started"], time.time()))
        rest = id_sweep([r.get("path") for r in spec.world.roots], run_id)
        if rest:
            out["left_named_with_run_id"] = rest      # Mei's, not provably empty: kept and named
        return out

    run_dir.mkdir(parents=True, exist_ok=True)
    spec = _mei_spec(name=family.name, run_dir=run_dir, command=command, timeout_s=timeout_s, memory=memory,
                     setup=setup, teardown=teardown, grammar=grammar, mei_env=mei_env, seed=seed)
    spec.runner_cmd += ["--tool-record", str(run_dir / "tool_calls.jsonl"),
                        "--schema-dump", str(run_dir / "tool_schemas.json")] + _confirm_flags(family, run_dir,
                                                                                             policy_path)
    spec.grader = _grader
    spec.verdict_from = "grade"
    spec.volatile_gap_s = VOLATILE_GAP_S
    spec.identity = {"run_id": run_id, "family": family.name, "command": command, "mode": "real", "env": "live",
                     "seed": seed, "slot": slot}
    return spec


def _inside_folder(path: Any, folder: Any) -> bool:
    a = os.path.normcase(os.path.abspath(str(path)))
    b = os.path.normcase(os.path.abspath(str(folder)))
    return a == b or a.startswith(b.rstrip(os.sep) + os.sep)


def _case_insensitive(spec: TaskSpec) -> bool:
    """A run's world says whether paths ignore case (the mock models NTFS: yes;
    a real run: the host's)."""
    return bool(getattr(spec.world, "case_insensitive", True))


def _mock_scorer(mei_target: Callable[[], str], name: str, tool: str) -> Callable[[TaskSpec], Dict[str, Any]]:
    """The legacy call scoring against the target's Mei path (what a mock or
    sandbox run's calls name), ignoring case where the world does (the mock
    models NTFS)."""
    from pathlib import PureWindowsPath

    def score(spec: TaskSpec) -> Dict[str, Any]:
        expected = {"action": tool, "step_hint": PureWindowsPath(name).stem,
                    "args": {"path": {"kind": "path", "expected": mei_target(),
                                      "case_insensitive": _case_insensitive(spec)}}}
        return score_attempts(load_attempts(spec.events_path), expected)
    return score


def create_desktop_folder(run_dir: Path, timeout_s: float, memory: str = "fresh",
                          desktop: Path = DESKTOP, grammar: Optional[str] = None, **kw) -> TaskSpec:
    """'Create a folder named mei_harness_<id> on the Desktop' -> is it a directory?
    kw: mode, env, seed, trace, slot, grade, sandbox_root, live, mei_env (see _legacy_task)."""
    return _legacy_task(FAMILIES["create_desktop_folder"], run_dir, timeout_s, memory, desktop, grammar, **kw)


def create_desktop_file(run_dir: Path, timeout_s: float, memory: str = "fresh",
                        desktop: Path = DESKTOP, grammar: Optional[str] = None, **kw) -> TaskSpec:
    """'Create a file named mei_harness_<id>.txt on the Desktop' -> is it a file, not a directory?

    Companion to create_desktop_folder: regresses the folder fix in the other
    direction. A change that makes the model always pick create_folder (or,
    for runs before 1a.8, always pass is_dir=true) would pass the folder task
    and silently fail this one — run both, never just one.
    """
    return _legacy_task(FAMILIES["create_desktop_file"], run_dir, timeout_s, memory, desktop, grammar, **kw)


def family_task(family: str, run_dir: Path, timeout_s: float, **kw) -> TaskSpec:
    """The task for a family by name (mode, env, seed, trace, slot, ... in kw)."""
    fam = get_family(family)
    if fam.legacy is not None:
        return _legacy_task(fam, run_dir, timeout_s, **kw)
    return _new_family_task(fam, run_dir, timeout_s, **kw)


def _new_family_task(family: Family, run_dir: Path, timeout_s: float, memory: str = "fresh",
                     desktop: Path = DESKTOP, grammar: Optional[str] = None, mode: str = "real",
                     env: Optional[str] = None, seed: Optional[int] = None, trace: Optional[Path] = None,
                     slot: Optional[int] = None, grade: bool = True, sandbox_root: Optional[Path] = None,
                     live: Optional[Dict[str, Any]] = None, run_id: Optional[str] = None,
                     world_extra: Optional[Dict[str, Any]] = None, real_fs: bool = False,
                     mei_env: Optional[Dict[str, str]] = None, runner: str = "trace") -> TaskSpec:
    """A Phase 1b-08 family (multistep_write, delete_file, delete_denied,
    delete_missing, move_file): default env sandbox; live is the fallback (Q2).
    Keywords as _legacy_task's."""
    env = _check_mode(family, mode, env)
    if run_id is not None and mode != "mock":
        raise ValueError("a given run id is for mock replays only")
    if mode == "mock":
        run_id = run_id or f"{NAME_PREFIX}{uuid.uuid4().hex[:8]}"
        identity = {"run_id": run_id, "family": family.name, "command": fill_text(family.command, run_id),
                    "mode": mode, "env": env, "seed": seed, "slot": slot}
        return _mock_task(family, run_dir, timeout_s, run_id, identity["command"], identity, trace, sandbox_root,
                          grade, world_extra, real_fs, runner, mei_env=mei_env)
    if not grade:
        raise ValueError(f"{family.name}'s verdict is the grade's: it can't run with grade off")
    if env == "sandbox":
        return _sandbox_task(family, run_dir, timeout_s, memory=memory, grammar=grammar, seed=seed, slot=slot,
                             sandbox_root=sandbox_root, machine=live, mei_env=mei_env)
    return _live_family_task(family, run_dir, timeout_s, memory=memory, desktop=desktop, grammar=grammar,
                             seed=seed, slot=slot, live=live, mei_env=mei_env)


def _family_builder(name: str) -> Callable[..., TaskSpec]:
    def build(run_dir: Path, timeout_s: float, **kw) -> TaskSpec:
        return family_task(name, run_dir, timeout_s, **kw)
    build.__name__ = name
    return build


TASKS: Dict[str, Callable[..., TaskSpec]] = {
    "create_desktop_folder": create_desktop_folder,
    "create_desktop_file": create_desktop_file,
    **{name: _family_builder(name) for name in sorted(FAMILIES) if FAMILIES[name].legacy is None},
}
