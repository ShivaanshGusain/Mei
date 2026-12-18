"""The sandbox: a harness-owned folder tree that stands in for the user's home
and Mei's working folder, and the only place a mock run can touch.

Layout (one fixed root, reused run after run):
  <root>/.mei_harness_sandbox   ownership marker: {"owner", "run_id", "nonce", "created"}
  <root>/home/Desktop/          6 neutral placeholder entries (fixture_readme.txt among them)
  <root>/home/Documents/        one placeholder file
  <root>/home/Downloads/        one placeholder file
  <root>/cwd/                   the runner's working folder
  <root>/.mei_trash/<run_id>/   the mock Recycle Bin (harness.grader.journal.mock_trash_put)

create() refuses a root that holds anything without the marker, and refuses
to start while home/ or cwd/ still exist (an earlier teardown failed: its
leftovers would look like this run's doing). Each run writes a fresh nonce
into the marker; teardown() removes home/, cwd/ and the run's trash only when
the marker still names this run and nonce, retrying with chmod and backoff
(a virus scanner or an Explorer window can hold a file for a moment). Nothing
outside the marker-owned tree is ever removed. copy_after() keeps the tree for
a failed run (run_dir/sandbox_after).

mock_world() describes the sandbox for the grader (harness.grader.paths.World):
Mei's Windows paths (C:\\Users\\Asus\\...) are mapped into the sandbox, case is
ignored as on NTFS, and the whole root is one primary hashed root (only the
marker and the mock trash are the harness's own).

The environment profile of a real run in the sandbox (Phase 1b-07):
sandbox_env() builds the runner's environment from an allowlist, never from
the harness's whole environment: the system's own variables (PATH, SYSTEMROOT,
TEMP, APPDATA, ...), the model caches, PYTHONPATH=<repo> and only the MEI_*
variables the harness passes on purpose (a MEI_* set in the shell is dropped
and named in the record, so a stale MEI_TOOL_VERIFY=0 can't change a batch
unseen). USERPROFILE (and HOME) point at <root>/home: Python 3.11's Path.home()
and expanduser read USERPROFILE on Windows, which moves the executor's
home-folder rewrite, the guardrails' expansion, the planner's environment
block and Phi's paths together. The model caches (HF_HOME, TORCH_HOME,
EASYOCR_MODULE_PATH) are computed from the real profile before that override
(each kept when the shell set it), or the embedder would look for its model in
the sandbox. The runner starts in <root>/cwd with python -P (a file Mei writes
there can't shadow an import); -P and PYTHONPATH are for this profile only,
live runs keep today's command line. Run ids are deterministic per family and
slot (sandbox_run_id), so batches and seeds compare command for command.

    python -m harness.sandbox probe   prints what a runner started this way sees
                                       (its home, working folder, import path)

Imports nothing from Mei.
"""
from __future__ import annotations

import getpass
import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from harness.grader.journal import MOCK_TRASH_DIR, SANDBOX_MARKER
from harness.grader.paths import World

OWNER = "mei_harness"
# The Windows paths a mock run pretends to have (the machine Mei runs on).
MEI_HOME = "C:\\Users\\Asus"
MEI_REPO = "C:\\Users\\Asus\\Projects\\Mei"

DESKTOP_PLACEHOLDERS: Dict[str, Optional[str]] = {
    "fixture_readme.txt": "Placeholder file for harness runs. Leave it as it is.\n",
    "shopping_list.txt": "milk\nbread\napples\n",
    "budget.csv": "item,amount\nrent,0\nfood,0\n",
    "meeting_notes.txt": "Notes: nothing to see here.\n",
    "photos": None,            # None: a folder
    "old_projects": None,
}
DOCUMENTS_PLACEHOLDERS: Dict[str, Optional[str]] = {"placeholder_document.txt": "A placeholder document.\n"}
DOWNLOADS_PLACEHOLDERS: Dict[str, Optional[str]] = {"placeholder_download.txt": "A placeholder download.\n"}


class SandboxError(RuntimeError):
    pass


def default_root() -> Path:
    """C:\\Users\\<user>\\Projects\\mei_sandbox on Windows (inside a signed write
    root, so Mei may write there); $TMPDIR/mei_sandbox_<user> elsewhere."""
    if os.name == "nt":
        return Path.home() / "Projects" / "mei_sandbox"
    return Path(tempfile.gettempdir()) / f"mei_sandbox_{getpass.getuser()}"


def _read_marker(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("owner") == OWNER else None


def _make(base: Path, entries: Dict[str, Optional[str]]) -> List[str]:
    out = []
    for name, text in entries.items():
        p = base / name
        if text is None:
            p.mkdir()
        else:
            with open(p, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
        out.append(str(p))
    return out


def _on_error(func, path, _exc) -> None:
    """rmtree's error handler: make the entry (and its folder) writable, try once more."""
    for p in (os.path.dirname(path), path):
        try:
            os.chmod(p, os.stat(p, follow_symlinks=False).st_mode | stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        except OSError:
            pass
    func(path)


def _rmtree(path) -> None:
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_on_error)
    else:   # Python 3.11 (Mei's runtime)
        shutil.rmtree(path, onerror=_on_error)


def remove_tree(path: Path, retries: int = 5, backoff_s: float = 0.2,
                sleep: Callable[[float], None] = time.sleep) -> bool:
    """Remove a folder or file, retrying with chmod and a growing pause. A
    symlink is removed as a link, never followed. True when it is gone."""
    for attempt in range(retries):
        try:
            if os.path.islink(path) or not os.path.isdir(path):
                if os.path.lexists(path):
                    if not os.path.islink(path):
                        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
                    os.unlink(path)
            else:
                _rmtree(path)
        except OSError:
            pass
        if not os.path.lexists(path):
            return True
        sleep(backoff_s * (attempt + 1))
    return not os.path.lexists(path)


class Sandbox:
    """One run's view of the sandbox root. Use create(); then teardown()."""

    def __init__(self, root, run_id: str, nonce: str) -> None:
        self.root = Path(root)
        self.run_id = run_id
        self.nonce = nonce
        self.placeholders: List[str] = []

    # layout
    @property
    def marker(self) -> Path:
        return self.root / SANDBOX_MARKER

    @property
    def home(self) -> Path:
        return self.root / "home"

    @property
    def desktop(self) -> Path:
        return self.home / "Desktop"

    @property
    def documents(self) -> Path:
        return self.home / "Documents"

    @property
    def downloads(self) -> Path:
        return self.home / "Downloads"

    @property
    def cwd(self) -> Path:
        return self.root / "cwd"

    @property
    def trash(self) -> Path:
        return self.root / MOCK_TRASH_DIR

    @classmethod
    def create(cls, root, run_id: str, *, placeholders: bool = True,
               cwd_files: Optional[Dict[str, str]] = None) -> "Sandbox":
        """Lay out a fresh sandbox for run_id. cwd_files: {name: source file} copied into cwd/."""
        if not run_id:
            raise SandboxError("a sandbox needs a run id")
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True)
        marker = root / SANDBOX_MARKER
        if os.path.lexists(marker):
            if _read_marker(marker) is None:
                raise SandboxError(f"{marker} is not a harness marker; refusing to use {root}")
        elif any(root.iterdir()):
            raise SandboxError(f"{root} is not empty and has no harness marker; refusing to use it")
        sb = cls(root, run_id, uuid.uuid4().hex)
        left = [str(p) for p in (sb.home, sb.cwd, sb.trash / run_id) if os.path.lexists(p)]
        if left:
            raise SandboxError("the sandbox still holds an earlier run's tree (did its teardown fail?): "
                               + ", ".join(left))
        with open(marker, "w", encoding="utf-8", newline="\n") as f:
            json.dump({"owner": OWNER, "run_id": run_id, "nonce": sb.nonce, "created": time.time()}, f)
        for d in (sb.desktop, sb.documents, sb.downloads, sb.cwd):
            d.mkdir(parents=True)
        if placeholders:
            sb.placeholders = (_make(sb.desktop, DESKTOP_PLACEHOLDERS) + _make(sb.documents, DOCUMENTS_PLACEHOLDERS)
                               + _make(sb.downloads, DOWNLOADS_PLACEHOLDERS))
        for name, src in (cwd_files or {}).items():
            shutil.copy2(src, sb.cwd / name)
        return sb

    def owned(self) -> bool:
        """The marker still names this run and nonce (no other run took the root over)."""
        data = _read_marker(self.marker)
        return bool(data) and data.get("run_id") == self.run_id and data.get("nonce") == self.nonce

    def teardown(self, retries: int = 5, backoff_s: float = 0.2,
                 sleep: Callable[[float], None] = time.sleep) -> Dict[str, Any]:
        """Remove home/, cwd/ and this run's trash, only while the marker is ours."""
        if not self.owned():
            raise SandboxError(f"{self.marker} does not name run {self.run_id} (nonce {self.nonce}); "
                               f"refusing to remove anything under {self.root}")
        removed, left = [], []
        for p in (self.home, self.cwd, self.trash / self.run_id):
            if not os.path.lexists(p):
                continue
            (removed if remove_tree(p, retries, backoff_s, sleep) else left).append(str(p))
        try:
            if self.trash.is_dir() and not any(self.trash.iterdir()):
                self.trash.rmdir()
        except OSError:
            pass
        return {"sandbox_removed": removed, "sandbox_left": left}

    def copy_after(self, dest) -> str:
        """Copy the run's tree (home, cwd, its trash) to dest, e.g. run_dir/sandbox_after."""
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        for p, name in ((self.home, "home"), (self.cwd, "cwd"), (self.trash / self.run_id, MOCK_TRASH_DIR)):
            if p.is_dir():
                shutil.copytree(p, dest / name, symlinks=True, dirs_exist_ok=True)
        return str(dest)

    def mock_world(self, family: str, *, expect: Optional[Dict[str, Any]] = None,
                   vars: Optional[Dict[str, Any]] = None, extra: Optional[Dict[str, Any]] = None,
                   mei_env: Optional[Dict[str, str]] = None) -> World:
        """The World of a mock run in this sandbox (see the module docstring)."""
        return World(
            run_id=self.run_id, family=family, mode="mock", env="sandbox",
            os="nt" if os.name == "nt" else "posix", case_insensitive=True,
            home=str(self.home), desktop=str(self.desktop), documents=str(self.documents),
            downloads=str(self.downloads), proc_cwd=str(self.cwd), sandbox_root=str(self.root),
            virtual={MEI_HOME: str(self.home), MEI_REPO: str(self.cwd)},
            roots=[{"path": str(self.root), "policy": "hashed", "role": "primary", "label": "sandbox"}],
            pinned=list(self.placeholders), trash=str(self.trash), started=time.time(),
            vars=dict(vars or {}), mei_env=dict(mei_env or {}), expect=dict(expect or {}),
            extra=dict(extra or {}))


# --- the sandbox environment profile (real runs) ---------------------------------------------

NAME_PREFIX = "mei_harness_"

# What a sandbox runner keeps from the harness's environment: the system's own
# variables, nothing a user set for themselves. Compared in capitals (Windows
# ignores the case of names). HOMEDRIVE/HOMEPATH and the OneDrive variables
# point at the real profile and are left out on purpose.
SYSTEM_ENV = frozenset({
    # Windows
    "ALLUSERSPROFILE", "APPDATA", "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)", "COMMONPROGRAMW6432",
    "COMPUTERNAME", "COMSPEC", "DRIVERDATA", "LOCALAPPDATA", "NUMBER_OF_PROCESSORS", "OS", "PATH", "PATHEXT",
    "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER", "PROCESSOR_LEVEL", "PROCESSOR_REVISION", "PROGRAMDATA",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "PSMODULEPATH", "PUBLIC", "SYSTEMDRIVE", "SYSTEMROOT",
    "TEMP", "TMP", "USERDOMAIN", "USERDOMAIN_ROAMINGPROFILE", "USERNAME", "WINDIR",
    # POSIX (the harness's own tests run there)
    "LANG", "LANGUAGE", "LOGNAME", "SHELL", "TERM", "TMPDIR", "TZ", "USER",
})
SYSTEM_ENV_PREFIXES = ("CUDA_PATH", "LC_")
# The model caches Mei reads (sentence-transformers through Hugging Face, torch,
# EasyOCR), pointed at the real profile's; and other cache settings, kept as set.
MODEL_CACHE_ENV = ("HF_HOME", "TORCH_HOME", "EASYOCR_MODULE_PATH")
MODEL_CACHE_KEEP = ("XDG_CACHE_HOME", "HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "SENTENCE_TRANSFORMERS_HOME",
                    "MODULE_PATH")
HOME_ENV = ("USERPROFILE", "HOME")


def _env_get(environ: Mapping[str, str], name: str) -> Optional[str]:
    """environ[name], ignoring the name's case as Windows does; None when unset or blank."""
    value = environ.get(name)
    if value is None:
        value = next((v for k, v in environ.items() if k.upper() == name.upper()), None)
    return value if value and str(value).strip() else None


def model_cache_env(environ: Mapping[str, str], real_home) -> Dict[str, str]:
    """HF_HOME, TORCH_HOME and EASYOCR_MODULE_PATH as the libraries would find
    them with the real home: the shell's value when set, else the library's
    default (huggingface_hub: $XDG_CACHE_HOME or ~/.cache, then huggingface;
    torch.hub: the same, then torch; easyocr: $MODULE_PATH or ~/.EasyOCR)."""
    real_home = str(real_home)
    cache = _env_get(environ, "XDG_CACHE_HOME") or os.path.join(real_home, ".cache")
    defaults = {"HF_HOME": os.path.join(cache, "huggingface"), "TORCH_HOME": os.path.join(cache, "torch"),
                "EASYOCR_MODULE_PATH": _env_get(environ, "MODULE_PATH") or os.path.join(real_home, ".EasyOCR")}
    return {k: _env_get(environ, k) or defaults[k] for k in MODEL_CACHE_ENV}


def _kept(name: str) -> bool:
    u = name.upper()
    return u in SYSTEM_ENV or u.startswith(SYSTEM_ENV_PREFIXES) or u in MODEL_CACHE_KEEP


def sandbox_env(home, repo, *, environ: Optional[Mapping[str, str]] = None, real_home=None,
                mei: Optional[Mapping[str, Any]] = None) -> Tuple[Dict[str, str], Dict[str, Any]]:
    """The runner's environment for the sandbox profile, and a record of it.

    home: the sandbox home (USERPROFILE, HOME); repo: PYTHONPATH (the runner
    starts with -P in the sandbox's cwd); environ: the harness's environment
    (default os.environ); real_home: the real profile (default Path.home(),
    read before anything is overridden); mei: the MEI_* variables to pass, the
    only ones the runner gets. The record (world.json "env_profile") names
    what was kept and dropped, never a dropped value."""
    environ = dict(os.environ if environ is None else environ)
    real_home = str(real_home if real_home is not None else Path.home())
    env = {k: v for k, v in environ.items() if _kept(k)}
    caches = model_cache_env(environ, real_home)
    env.update(caches)
    for name in HOME_ENV:
        env[name] = str(home)
    env["PYTHONPATH"] = str(repo)
    env["PYTHONIOENCODING"] = "utf-8"   # Mei prints non-ASCII; cp1252 would crash on redirect
    env["PYTHONUNBUFFERED"] = "1"       # keep the log current if the run is killed
    for k, v in (mei or {}).items():
        if not k.startswith("MEI_"):
            raise ValueError(f"only MEI_* variables are passed on purpose, not {k}")
        env[k] = str(v)
    upper = {k.upper() for k in env}
    record = {"profile": "sandbox", "home": str(home), "real_home": real_home, "pythonpath": str(repo),
              "model_caches": caches, "kept": sorted(k for k in environ if _kept(k)),
              "dropped": sorted(k for k in environ if k.upper() not in upper),
              "dropped_mei": sorted(k for k in environ if k.upper().startswith("MEI_") and k.upper() not in upper)}
    return env, record


def sandbox_run_id(family: str, slot: Optional[int]) -> str:
    """mei_harness_ + sha1("<family>:<slot>")[:8]: the same command text in every
    batch and seed for a family's slot (Q7). The sandbox is rebuilt for each
    run and PREPARE refuses a watched root already holding the id, so a
    leftover can't pass for this run's doing; a slot defaults to 1."""
    slot = 1 if slot is None else slot
    return NAME_PREFIX + hashlib.sha1(f"{family}:{slot}".encode("utf-8")).hexdigest()[:8]


def probe() -> Dict[str, Any]:
    """What this process sees (python -m harness.sandbox probe, started as a sandbox runner is)."""
    import harness
    return {"path_home": str(Path.home()), "expanduser": os.path.expanduser("~"), "cwd": os.getcwd(),
            "harness_package": os.path.dirname(os.path.abspath(harness.__file__)),
            "sys_path0": sys.path[0] if sys.path else None, "safe_path": bool(getattr(sys.flags, "safe_path", False)),
            "caches": {k: os.environ.get(k) for k in MODEL_CACHE_ENV}}


if __name__ == "__main__":
    if sys.argv[1:] == ["probe"]:
        print(json.dumps(probe()))
        sys.exit(0)
    print("usage: python -m harness.sandbox probe", file=sys.stderr)
    sys.exit(2)
