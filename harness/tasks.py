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
  mode mock             the family's trace (default: its reference) replayed
                        by harness.trace_runner in the sandbox (harness/sandbox.py);
                        no models, any OS.
  env sandbox for real runs is Phase 1b-07.
"""
from __future__ import annotations

import os
import shutil
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from . import explorer
from .families import FAMILIES, Family, get_family
from .families.base import VOLATILE_GAP_S, family_vars, fill_text, live_world, mei_env_of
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


def _mei_spec(name: str, run_dir: Path, command: str, timeout_s: float,
              memory: str, grammar: Optional[str] = None, **hooks) -> TaskSpec:
    events_path = run_dir / "events.jsonl"
    self_report_path = run_dir / "self_report.json"
    cmd = [
        sys.executable, "-m", "harness.mei_runner",
        "--command", command,
        "--events-out", str(events_path),
        "--self-report-out", str(self_report_path),
        "--memory", memory,
        "--kuzu-dir", str(run_dir / "kuzu_memory"),
        # Leave a few seconds for the dump to land before the hard kill.
        "--dump-stacks-after", str(max(timeout_s - 10, 1)),
    ]
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"  # Mei prints non-ASCII; cp1252 would crash on redirect
    env["PYTHONUNBUFFERED"] = "1"      # keep the log current if the run is killed
    if grammar:
        env["MEI_TOOL_GRAMMAR"] = grammar  # per_tool | name_only | off (see Mei/cognition/llm/tool_schema.py)
    # Phase 1b (H5): Mei's run log and execution logs go to the run's folder, not the repo's logs/.
    env["MEI_LOG_DIR"] = str(run_dir / "logs")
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
    if mode == "real" and env == "sandbox":
        raise ValueError("real runs in the sandbox profile arrive with Phase 1b-07; use --env live")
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
                 world_extra: Optional[Dict[str, Any]] = None, real_fs: bool = False) -> TaskSpec:
    """A legacy family's task: today's command, verifier, call scoring, stray
    check and teardown, plus (grade=True) the world, journal and grade.
    live: overrides for live_world() (tests: roots, pinned, home, recycle_bin).
    run_id: mock only, a given id (a recorded run's, replayed); default a new one.
    world_extra: added to world.json's extra keys (mock).
    real_fs: mock on Windows with no virtual paths: the trace's paths are the
    sandbox's own, deletes use the real send2trash and the real Recycle Bin
    is journaled (selftest --real)."""
    env = _check_mode(family, mode, env)
    check = family.legacy
    if run_id is not None and mode != "mock":
        raise ValueError("a given run id is for mock replays only (live ids are always new)")
    run_id = run_id or f"{NAME_PREFIX}{uuid.uuid4().hex[:8]}"
    name = fill_text(check.name, run_id)
    command = fill_text(family.command, run_id)
    is_target = (lambda p: p.is_dir()) if check.type == "dir" else (lambda p: p.is_file())
    identity = {"run_id": run_id, "family": family.name, "command": command, "mode": mode, "env": env,
                "seed": seed, "slot": slot}
    if mode == "mock":
        return _legacy_mock_task(family, run_dir, timeout_s, run_id, name, command, identity,
                                 trace, sandbox_root, grade, world_extra, real_fs)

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
                                    extra={"seed": seed, "slot": slot}, **(live or {}))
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


def _legacy_mock_task(family: Family, run_dir: Path, timeout_s: float, run_id: str, name: str, command: str,
                      identity: Dict[str, Any], trace: Optional[Path], sandbox_root: Optional[Path],
                      grade: bool, world_extra: Optional[Dict[str, Any]] = None,
                      real_fs: bool = False) -> TaskSpec:
    """Mock mode: the trace replayed in the sandbox; the legacy verdict judges the sandbox's Desktop.
    The mock models NTFS (world.case_insensitive), so the verifier finds the target
    whatever its letter case on disk (the fake tools keep the spelling a call used:
    'desktop\\{ID}' makes Desktop/MEI_HARNESS_...), as Windows would, and the call
    scorer compares paths ignoring case too."""
    from .sandbox import MEI_HOME, Sandbox, default_root
    if real_fs and os.name != "nt":
        raise ValueError("--real runs the traces on the real NTFS sandbox: Windows only")
    trace = Path(trace) if trace else family.trace_path("reference")
    root = Path(sandbox_root) if sandbox_root else default_root()
    state: Dict[str, Any] = {"sandbox": None, "target": None, "started": None,
                             "mei_target": f"{MEI_HOME}\\Desktop\\{name}"}
    events_path, self_report_path = run_dir / "events.jsonl", run_dir / "self_report.json"

    def setup(spec: TaskSpec) -> None:
        if not trace.is_file():
            raise RuntimeError(f"trace not found: {trace}")
        sb = Sandbox.create(root, run_id)
        state.update(sandbox=sb, target=sb.desktop / name, started=time.time())
        for rel, text in family.fixtures.items():
            p = sb.desktop / fill_text(rel, run_id)
            if text is None:
                p.mkdir(parents=True)
            else:
                p.write_text(fill_text(text, run_id), encoding="utf-8")
        spec.world = sb.mock_world(family.name, expect=family.expect_block(), vars=family_vars(run_id),
                                   extra={"run_dir": str(run_dir.absolute()), "seed": identity.get("seed"),
                                          "slot": identity.get("slot"), "trace": str(trace), **(world_extra or {})},
                                   mei_env=mei_env_of(spec.env))
        if real_fs:
            from .grader.journal import recycle_bin_dir
            spec.world.virtual, spec.world.os = {}, "nt"
            spec.world.recycle_bin = recycle_bin_dir()
            state["mei_target"] = str(state["target"])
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
        if spec.outcome.get("task_verdict") != "pass" or spec.outcome.get("grade_verdict") not in (None, "pass"):
            out["sandbox_after"] = sb.copy_after(run_dir / "sandbox_after")
        out.update(sb.teardown())
        return out

    run_dir.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-P", "-m", "harness.trace_runner", "--trace", str(trace),
           "--world", str(run_dir / "world.json"), "--events-out", str(events_path),
           "--self-report-out", str(self_report_path), "--tool-record", str(run_dir / "tool_calls.jsonl"),
           "--command", command] + (["--trash", "send2trash"] if real_fs else [])
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(REPO_ROOT)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    spec = TaskSpec(name=family.name, run_dir=run_dir, runner_cmd=cmd, timeout_s=timeout_s,
                    events_path=events_path, self_report_path=self_report_path, log_path=run_dir / "runner.log",
                    env=env, setup=setup, verifier=verifier, teardown=teardown,
                    scorer=_mock_scorer(lambda: state["mei_target"], name, family.legacy.tool),
                    side_effects=side_effects)
    spec.identity = identity
    if grade:
        spec.grader = _grader
    return spec


def _case_insensitive(spec: TaskSpec) -> bool:
    """A mock run's world says whether paths ignore case (the mock models NTFS: yes)."""
    return bool(getattr(spec.world, "case_insensitive", True))


def _mock_scorer(mei_target: Callable[[], str], name: str, tool: str) -> Callable[[TaskSpec], Dict[str, Any]]:
    """The legacy call scoring against the target's Mei path (what a mock run's calls
    name), ignoring case where the world does (the mock models NTFS)."""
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
    kw: mode, env, seed, trace, slot, grade, sandbox_root, live (see _legacy_task)."""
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
    raise NotImplementedError(f"family {family} has no task builder yet")


TASKS: Dict[str, Callable[..., TaskSpec]] = {
    "create_desktop_folder": create_desktop_folder,
    "create_desktop_file": create_desktop_file,
}
