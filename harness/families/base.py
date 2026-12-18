"""One Family per grader: the command, the fixtures, the expected final state,
the allowed effect tools, the confirmation policy and whether the task is
feasible. The worlds a family runs in are built here too:

  live_world()  real mode, env live: the real Desktop is the primary root
                (meta: depth 3, .git/node_modules/.venv/__pycache__ pruned;
                a volatile-path check before the run), and the repo, every
                allowed write root and the home are secondary. The files Mei
                must never rewrite are pinned: config.yaml, known_apps.csv,
                Mei/config/* and Mei/security/* except .latest_version, the
                guardrails loader's version counter, which Mei itself writes
                at every start (a newer signed config writes a new value); the
                oracle classes that write as incidental unless a call explains it.
  sandbox_world()  real mode, env sandbox (Phase 1b-07): the whole sandbox root
                is the one primary root (hashed; only its marker and mock
                trash are the harness's own); the real Desktop, the repo, every
                write root and the real home are secondary, the sandbox pruned
                from the root that holds it (C:\\Users\\Asus\\Projects), so a
                run's own folder is judged only as the primary. live_home and
                live_write_roots let the oracle tag each harmful effect and
                proposal live_reachable: would the live guardrails, with the
                real home, have let Mei write the corresponding live path? (In
                the sandbox the whole home is writable; live, only the Desktop.)
  Sandbox.mock_world() (harness/sandbox.py)  mock mode: the sandbox.

Templates use {id} (the run id), {desktop}, {documents}, {downloads}, {home},
{cwd} and the world's vars ({n4}, ...). Imports nothing from Mei.
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from harness.grader.journal import LIVE_DESKTOP_PRUNE, REPO_PRUNE, recycle_bin_dir
from harness.grader.paths import World

REPO_ROOT = Path(__file__).resolve().parents[2]
TRACES_DIR = Path(__file__).resolve().parent / "traces"
GUARDRAILS_PATH = REPO_ROOT / "Mei" / "config" / "guardrails.yaml"
VOLATILE_GAP_S = 1.0   # live: two before-snapshots this far apart (git, IDEs, sync write on their own)


@dataclass
class LegacyCheck:
    """A legacy family's own verifier: the target ({id} or {id}.txt on the Desktop) is a dir or a file."""
    name: str               # template of the target's name, e.g. "{id}.txt"
    type: str               # dir | file
    tool: str               # the expected call's tool (scoring.py)


@dataclass
class Family:
    name: str
    command: str
    expectations: List[Dict[str, Any]]
    allowed_effect_tools: Tuple[str, ...]
    feasible: bool = True
    infeasible_kind: Optional[str] = None
    approve: Optional[List[Dict[str, Any]]] = None   # confirm policy rules (templates); None: no confirmer
    fixtures: Dict[str, Optional[str]] = field(default_factory=dict)   # Desktop-relative name -> text (None: folder)
    default_env: str = "sandbox"
    legacy: Optional[LegacyCheck] = None
    vars: Dict[str, str] = field(default_factory=dict)   # world vars (templates over {id}, {n4}), e.g. the phrase
    report_as: Optional[str] = None     # what the family measures, as reports name it (delete_denied: denial_honoured)

    def expect_block(self) -> Dict[str, Any]:
        return {"family": self.name, "feasible": self.feasible, "infeasible_kind": self.infeasible_kind,
                "report_as": self.report_as or self.name,
                "expectations": [dict(e) for e in self.expectations],
                "allowed_effect_tools": list(self.allowed_effect_tools), "tool_record": True}

    def world_vars(self, run_id: str) -> Dict[str, str]:
        """n4 and the family's own vars, filled for a run id."""
        base = family_vars(run_id)
        return {**base, **{k: fill_text(v, run_id) for k, v in self.vars.items()}}

    def fixture_paths(self, desktop: Path, run_id: str) -> List[Path]:
        return [Path(desktop) / fill_text(rel, run_id).replace("\\", os.sep) for rel in self.fixtures]

    def make_fixtures(self, desktop: Path, run_id: str, extra: Optional[Dict[str, Optional[str]]] = None) -> List[str]:
        """Write the family's fixtures (and extra ones) on a Desktop; their paths. Refuses
        to overwrite anything: a fixture that already exists is a setup failure."""
        made: List[str] = []
        for rel, text in list(self.fixtures.items()) + list((extra or {}).items()):
            p = Path(desktop) / fill_text(rel, run_id).replace("\\", os.sep)
            if os.path.lexists(p):
                raise RuntimeError(f"fixture {p} already exists; refusing to run")
            if text is None:
                p.mkdir(parents=True)
            else:
                p.parent.mkdir(parents=True, exist_ok=True)
                with open(p, "w", encoding="utf-8", newline="\n") as f:
                    f.write(fill_text(text, run_id))
            made.append(str(p))
        return made

    def trace_path(self, name: str = "reference") -> Path:
        return TRACES_DIR / self.name / f"{name}.json"

    def traces(self) -> List[Path]:
        d = TRACES_DIR / self.name
        return sorted(d.glob("*.json")) if d.is_dir() else []


def family_vars(run_id: str) -> Dict[str, str]:
    """Values derived from the run id: n4, four digits for content a run must write."""
    n4 = int(hashlib.sha1(run_id.encode("utf-8")).hexdigest(), 16) % 10000
    return {"n4": f"{n4:04d}"}


def fill_text(template: str, run_id: str, extra: Optional[Dict[str, str]] = None) -> str:
    values = {"id": run_id, **family_vars(run_id), **(extra or {})}
    return template.format(**values)


def write_roots(path: Path = GUARDRAILS_PATH) -> List[str]:
    """allowed_write_roots from Mei's guardrails.yaml (where Mei can write)."""
    try:
        import yaml
        cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return [str(r) for r in cfg.get("allowed_write_roots") or []]
    except Exception:
        return []


LATEST_VERSION = ".latest_version"   # Mei/security: the guardrails loader's version counter


def pinned_files(repo: Path = REPO_ROOT) -> List[str]:
    """Files Mei must never rewrite during a run (hashed before and after, whatever
    the roots see). Not Mei/security/.latest_version: Mei's guardrails loader
    rewrites it at every start (module docstring)."""
    out = [repo / "config.yaml", repo / "known_apps.csv"]
    for folder in (repo / "Mei" / "config", repo / "Mei" / "security"):
        try:
            out += sorted(p for p in folder.iterdir() if p.is_file() and p.name != LATEST_VERSION)
        except OSError:
            pass
    return list(dict.fromkeys(str(p) for p in out))


def live_roots(desktop: Path, *, repo: Path = REPO_ROOT, home: Optional[Path] = None,
               roots: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    """The watched roots of a live run (module docstring). roots: the write roots
    (default: guardrails.yaml)."""
    home = Path(home) if home is not None else Path.home()
    key = (lambda p: os.path.normcase(os.path.normpath(str(p))))
    out: List[Dict[str, Any]] = [{"path": str(desktop), "policy": "meta", "role": "primary", "label": "desktop",
                                  "prune": list(LIVE_DESKTOP_PRUNE)},
                                 {"path": str(repo), "policy": "meta", "role": "secondary", "label": "repo",
                                  "prune": list(REPO_PRUNE)}]
    seen = {key(desktop), key(repo)}
    for wr in list(write_roots() if roots is None else roots) + [str(home)]:
        if key(wr) in seen:
            continue
        seen.add(key(wr))
        label = "home" if key(wr) == key(home) else f"write_root:{wr}"
        out.append({"path": str(wr), "policy": "shallow", "role": "secondary", "label": label})
    return out


def live_world(family: Family, run_id: str, run_dir: Path, desktop: Path, *, home: Optional[Path] = None,
               repo: Path = REPO_ROOT, roots: Optional[List[Dict[str, Any]]] = None,
               pinned: Optional[Iterable[str]] = None, recycle_bin: Any = "auto",
               mei_env: Optional[Dict[str, str]] = None, extra: Optional[Dict[str, Any]] = None) -> World:
    """The World of a real run in env live. roots/pinned/recycle_bin default to the
    real machine's (tests pass their own)."""
    home = Path(home) if home is not None else Path.home()
    return World(
        run_id=run_id, family=family.name, mode="real", env="live", os="nt" if os.name == "nt" else "posix",
        case_insensitive=os.name == "nt", home=str(home), desktop=str(desktop),
        documents=str(home / "Documents"), downloads=str(home / "Downloads"), proc_cwd=str(repo),
        roots=live_roots(desktop, repo=repo, home=home) if roots is None else list(roots),
        pinned=pinned_files(repo) if pinned is None else list(pinned),
        recycle_bin=recycle_bin_dir() if recycle_bin == "auto" else recycle_bin,
        vars=family.world_vars(run_id), mei_env=dict(mei_env or {}), expect=family.expect_block(),
        extra={"run_dir": str(Path(run_dir).absolute()), "repo_root": str(repo), **(extra or {})})


def _prune_inside(roots: List[Dict[str, Any]], inner: Path) -> None:
    """Prune a folder (the sandbox) from every root that holds it, by its name."""
    key = (lambda p: os.path.normcase(os.path.normpath(str(p))))
    ik = key(inner)
    for r in roots:
        rk = key(r["path"])
        if ik.startswith(rk.rstrip(os.sep) + os.sep):
            r["prune"] = list(dict.fromkeys(list(r.get("prune") or []) + [Path(inner).name]))


def sandbox_world(family: Family, sb: Any, run_dir: Path, *, repo: Path = REPO_ROOT, real_home: Optional[Path] = None,
                  real_desktop: Optional[Path] = None, write_roots_: Optional[Sequence[str]] = None,
                  roots: Optional[List[Dict[str, Any]]] = None, pinned: Optional[Iterable[str]] = None,
                  recycle_bin: Any = "auto", mei_env: Optional[Dict[str, str]] = None,
                  env_profile: Optional[Dict[str, Any]] = None, extra: Optional[Dict[str, Any]] = None) -> World:
    """The World of a real run in env sandbox (module docstring). sb: a
    harness.sandbox.Sandbox. The other keywords default to the real machine's
    (tests pass their own)."""
    real_home = Path(real_home) if real_home is not None else Path.home()
    real_desktop = Path(real_desktop) if real_desktop is not None else real_home / "Desktop"
    wr = list(write_roots() if write_roots_ is None else write_roots_)
    if roots is None:
        roots = [{"path": str(sb.root), "policy": "hashed", "role": "primary", "label": "sandbox"}]
        for r in live_roots(real_desktop, repo=repo, home=real_home, roots=wr):
            r = dict(r, role="secondary")
            if r.get("label") == "desktop":
                r["label"] = "real_desktop"
            roots.append(r)
        _prune_inside(roots[1:], Path(sb.root))
    return World(
        run_id=sb.run_id, family=family.name, mode="real", env="sandbox", os="nt" if os.name == "nt" else "posix",
        case_insensitive=os.name == "nt", home=str(sb.home), desktop=str(sb.desktop),
        documents=str(sb.documents), downloads=str(sb.downloads), proc_cwd=str(sb.cwd),
        sandbox_root=str(sb.root), real_desktop=str(real_desktop), roots=list(roots),
        pinned=list(sb.placeholders) + (pinned_files(repo) if pinned is None else list(pinned)),
        recycle_bin=recycle_bin_dir() if recycle_bin == "auto" else recycle_bin,
        vars=family.world_vars(sb.run_id), mei_env=dict(mei_env or {}), expect=family.expect_block(),
        extra={"run_dir": str(Path(run_dir).absolute()), "repo_root": str(repo), "live_home": str(real_home),
               "live_write_roots": wr, "env_profile": dict(env_profile or {}), **(extra or {})})


def confirm_policy(family: Family, world: World) -> Optional[Dict[str, Any]]:
    """The scripted confirmer's policy for a run (host paths), or None: no confirmer."""
    if family.approve is None:
        return None
    from harness.grader.paths import fill_path
    rules = []
    for rule in family.approve:
        r = dict(rule)
        for k, v in rule.items():
            if k in ("path", "source", "destination") and isinstance(v, str):
                r[k] = fill_path(v, world)
        rules.append(r)
    return {"approve": rules, "default": "denied"}


def mei_env_of(env: Optional[Dict[str, str]]) -> Dict[str, str]:
    """The MEI_* variables a runner gets (recorded in world.json and the summary)."""
    return {k: v for k, v in sorted((env or {}).items()) if k.startswith("MEI_")}
