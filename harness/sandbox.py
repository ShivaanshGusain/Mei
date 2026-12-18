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

The environment profile that runs real Mei inside the sandbox (USERPROFILE,
model caches, -P) is Phase 1b-07. Imports nothing from Mei.
"""
from __future__ import annotations

import getpass
import json
import os
import shutil
import stat
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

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
