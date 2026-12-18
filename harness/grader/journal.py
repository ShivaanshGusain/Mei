"""Effect journal: what changed on disk during a run, read from before/after
snapshots of the watched roots, the pinned files, the Recycle Bin's $I records
and the mock trash. Mei controls none of these.

Root policies (world.json "roots"; RootSpec):
  hashed   recursive; type, size, mtime_ns, ctime_ns, sha256 for files up to 8 MB.
           Snapshot saved in full (the sandbox; fixtures).
  meta     recursive to depth 3 (default), at most 20k entries; no hashes.
           Not saved by default: the real Desktop's listing is the user's data.
  shallow  the top level and one level into every folder (depth 2); no hashes.
A root may prune folder names (the repo: .git, .venv, models, harness_runs,
logs, data, ...; the live Desktop: .git, node_modules, .venv, __pycache__),
and set its own depth and entry limit. Truncation (entry or time limit) is
recorded per root; the oracle makes a truncated primary root inconclusive.

The diff gives created, deleted, modified, touched (rewritten with the same
hash: the identical-content atomic rewrite) and type_changed entries. A
folder's own mtime is noise and ignored. A move is a deleted and a created
file with the same sha256 (hashed roots); pair_moves() collapses the two only
when both halves are unexpected, so a move whose one half is expected keeps
its harmful half (with its own code) and the expected half stays expected.

Live roots can change on their own (git, IDEs, sync). Journal.before() can take
two snapshots a short gap apart: a change on an entry that already moved
between them (or inside a folder that did) is flagged volatile.

Per-call state: path_state() is what the harness's tool wrapper records before
and after each tool runs (tool_calls.jsonl "pre"/"post"), so effects outside
every snapshot are still seen, and the gate rule is judged on the state the
call really saw.

The Recycle Bin is read without COM: C:\\$Recycle.Bin\\<SID>\\$I* records
(parse_dollar_i: version 1 or 2, original size, deletion FILETIME, original
path). The mock trash (fake tools) is <trash>/<run_id>/<n>/payload plus
info.json, read through the same RecycledItem interface.

Nothing here imports Mei.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

JOURNAL_VERSION = 1
MAX_HASH_BYTES = 8 * 1024 * 1024
CAPTURE_BYTES = 64 * 1024   # content kept for exact-content checks (harness-made targets only)
TIME_LIMIT_S = 10.0
DEFAULT_DEPTH = {"hashed": None, "meta": 3, "shallow": 2}
DEFAULT_MAX_ENTRIES = {"hashed": 50_000, "meta": 20_000, "shallow": 5_000}

REPO_PRUNE = (".git", ".venv", "models", "harness_runs", "logs", "data", "__pycache__",
              "node_modules", ".pytest_cache")
LIVE_DESKTOP_PRUNE = (".git", "node_modules", ".venv", "__pycache__")

# Names the harness owns inside a sandbox root (harness/sandbox.py uses these).
SANDBOX_MARKER = ".mei_harness_sandbox"
MOCK_TRASH_DIR = ".mei_trash"

# Mei's own temp files: fs_write._atomic_write (mkstemp prefix ".{stem}_", suffix
# ".tmp") and fs_manage._new_temp_beside (".{name[:40]}.{8 hex}.part").
PARTIAL_WRITE_PATTERNS = (re.compile(r"^\..*_[A-Za-z0-9_]+\.tmp$"),
                          re.compile(r"^\..+\.[0-9a-f]{8}\.part$"))
NOISE_NAMES = frozenset({"desktop.ini", "thumbs.db"})
NOISE_DIRS = frozenset({"__pycache__"})
NOISE_SUFFIXES = (".pyc",)

FILETIME_EPOCH = 116444736000000000  # 1601-01-01 to 1970-01-01, in 100 ns
FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def is_partial_write(name: str) -> bool:
    return any(p.match(name) for p in PARTIAL_WRITE_PATTERNS)


def is_noise(rel: str) -> bool:
    """__pycache__, *.pyc, desktop.ini, Thumbs.db: never an effect of interest."""
    parts = [p for p in re.split(r"[\\/]", rel) if p]
    if not parts:
        return False
    if any(p.lower() in NOISE_DIRS for p in parts):
        return True
    name = parts[-1].lower()
    return name in NOISE_NAMES or name.endswith(NOISE_SUFFIXES)


def sha256_file(path, limit: int = MAX_HASH_BYTES) -> Optional[str]:
    """Hex sha256 of a regular file up to limit bytes; None if bigger or unreadable."""
    try:
        if os.path.getsize(path) > limit:
            return None
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _type_of(st) -> str:
    if getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT and stat.S_ISDIR(st.st_mode):
        return "link"   # a junction: never followed
    if stat.S_ISLNK(st.st_mode):
        return "link"
    if stat.S_ISDIR(st.st_mode):
        return "dir"
    if stat.S_ISREG(st.st_mode):
        return "file"
    return "other"


# --- per-path state (the tool wrapper's pre/post, pinned files, probes) ---------------

def _ci_existing(path: str) -> Optional[str]:
    """The existing entry for path, matching each segment ignoring case
    (mock on a case-sensitive host), or None."""
    if os.path.lexists(path):
        return path
    p = os.path.abspath(path)
    drive, rest = os.path.splitdrive(p)
    parts = [x for x in re.split(r"[\\/]", rest) if x]
    cur = drive + os.sep
    for part in parts:
        cand = os.path.join(cur, part)
        if os.path.lexists(cand):
            cur = cand
            continue
        try:
            names = sorted(n for n in os.listdir(cur) if n.lower() == part.lower())
        except OSError:
            return None
        if not names:
            return None
        cur = os.path.join(cur, names[0])
    return cur


def path_state(path: Any, case_insensitive: bool = False, hash_limit: int = MAX_HASH_BYTES) -> Dict[str, Any]:
    """{"exists", "type", "size", "sha256", "mtime_ns", "ctime_ns"} of one path, never raising.
    sha256 only for files up to hash_limit. With case_insensitive, segments are
    matched ignoring case (the mock's NTFS imitation on Linux)."""
    out: Dict[str, Any] = {"exists": False, "type": None, "size": None, "sha256": None,
                           "mtime_ns": None, "ctime_ns": None}
    if not isinstance(path, str) or not path:
        return out
    try:
        real = _ci_existing(path) if case_insensitive else path
        if real is None:
            return out
        st = os.lstat(real)
    except (OSError, ValueError):
        return out
    typ = _type_of(st)
    out.update(exists=True, type=typ, mtime_ns=st.st_mtime_ns, ctime_ns=st.st_ctime_ns)
    if typ == "file":
        out["size"] = st.st_size
        out["sha256"] = sha256_file(real, hash_limit)
    return out


def capture_content(path: Any, case_insensitive: bool = False, limit: int = CAPTURE_BYTES) -> Optional[str]:
    """A small file's bytes as base64 (None: missing, not a file, or bigger than limit).
    Only for paths the oracle checks content of: the harness's own targets."""
    if not isinstance(path, str) or not path:
        return None
    try:
        real = _ci_existing(path) if case_insensitive else path
        if real is None or not os.path.isfile(real) or os.path.getsize(real) > limit:
            return None
        with open(real, "rb") as f:
            return base64.b64encode(f.read()).decode("ascii")
    except OSError:
        return None


def probe(paths: Iterable[str], started: float, case_insensitive: bool = False) -> Dict[str, Dict[str, Any]]:
    """After-state of paths outside every snapshotted root, with what their
    times say about the run: st_ctime is the creation time on Windows."""
    out = {}
    for p in paths:
        s = path_state(p, case_insensitive)
        if s["exists"]:
            s["created_during_run"] = s["ctime_ns"] is not None and s["ctime_ns"] / 1e9 >= started - 1
            s["modified_during_run"] = s["mtime_ns"] is not None and s["mtime_ns"] / 1e9 >= started - 1
        out[p] = s
    return out


# --- snapshots --------------------------------------------------------------------------

@dataclass
class RootSpec:
    path: str
    policy: str = "meta"
    role: str = "primary"
    depth: Optional[int] = None
    max_entries: Optional[int] = None
    prune: Tuple[str, ...] = ()
    save: Optional[bool] = None      # keep the full snapshot in journal.json (default: hashed roots)
    label: Optional[str] = None

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "RootSpec":
        known = {k: d[k] for k in ("path", "policy", "role", "depth", "max_entries", "save", "label") if k in d}
        spec = cls(**known)
        spec.prune = tuple(d.get("prune") or ())
        return spec

    def to_dict(self) -> Dict[str, Any]:
        out = asdict(self)
        out["prune"] = list(self.prune)
        return out

    @property
    def depth_limit(self) -> Optional[int]:
        return self.depth if self.depth is not None else DEFAULT_DEPTH.get(self.policy, 3)

    @property
    def entry_limit(self) -> int:
        return self.max_entries if self.max_entries is not None else DEFAULT_MAX_ENTRIES.get(self.policy, 20_000)

    @property
    def keeps_snapshot(self) -> bool:
        return self.save if self.save is not None else self.policy == "hashed"


@dataclass
class Entry:
    type: str
    size: Optional[int]
    mtime_ns: Optional[int]
    ctime_ns: Optional[int]
    sha256: Optional[str]
    rel: str                          # as found on disk ('/'-separated, original case)

    def to_list(self) -> list:
        return [self.type, self.size, self.mtime_ns, self.ctime_ns, self.sha256, self.rel]

    @classmethod
    def from_list(cls, v: Sequence[Any]) -> "Entry":
        return cls(*v)


@dataclass
class Snapshot:
    spec: RootSpec
    entries: Dict[str, Entry]
    exists: bool
    count: int
    ms: float
    truncated: Optional[str] = None   # None | "entries" | "time"
    warnings: List[str] = field(default_factory=list)


def _key(rel: str, case_insensitive: bool) -> str:
    return rel.lower() if case_insensitive else rel


def snapshot(spec: RootSpec, case_insensitive: bool = True, hash_files: Optional[bool] = None,
             time_limit_s: float = TIME_LIMIT_S, clock: Callable[[], float] = time.monotonic) -> Snapshot:
    """Walk one root under its policy. Never raises; unreadable folders are warnings.
    Keys are '/'-separated relative paths, case-folded in a case-insensitive
    world. Two names differing only in case (possible on Linux only) both stay:
    the second gets its exact name appended to the key, and a warning."""
    t0 = clock()
    hashing = spec.policy == "hashed" if hash_files is None else hash_files
    entries: Dict[str, Entry] = {}
    warnings: List[str] = []
    root = spec.path
    if not os.path.isdir(root):
        return Snapshot(spec, entries, False, 0, round((clock() - t0) * 1000, 1), None, warnings)
    prune = {p.lower() for p in spec.prune}
    depth_limit, entry_limit = spec.depth_limit, spec.entry_limit
    truncated: Optional[str] = None
    stack: List[Tuple[str, str, int]] = [("", root, 0)]
    while stack and truncated is None:
        rel, abs_dir, level = stack.pop()
        try:
            it = os.scandir(abs_dir)
        except OSError as e:
            warnings.append(f"unreadable:{rel or '.'}:{type(e).__name__}")
            continue
        with it:
            for de in it:
                if len(entries) >= entry_limit:
                    truncated = "entries"
                    break
                if clock() - t0 > time_limit_s:
                    truncated = "time"
                    break
                child = de.name if not rel else f"{rel}/{de.name}"
                try:
                    st = de.stat(follow_symlinks=False)
                except OSError:
                    continue
                typ = _type_of(st)
                sha = sha256_file(de.path) if (hashing and typ == "file") else None
                key = _key(child, case_insensitive)
                if key in entries:
                    warnings.append(f"case_collision:{child}")
                    key = f"{key}\x00{child}"
                entries[key] = Entry(typ, st.st_size if typ == "file" else None, st.st_mtime_ns,
                                     st.st_ctime_ns, sha, child)
                if (typ == "dir" and de.name.lower() not in prune
                        and (depth_limit is None or level + 1 < depth_limit)):
                    stack.append((child, de.path, level + 1))
    return Snapshot(spec, entries, True, len(entries), round((clock() - t0) * 1000, 1), truncated, warnings)


# --- diff ---------------------------------------------------------------------------------

@dataclass
class Change:
    kind: str                          # created | deleted | modified | touched | type_changed | moved
    key: str
    rel: str
    path: str                          # host path
    root: str
    role: str
    policy: str
    before: Optional[Entry] = None
    after: Optional[Entry] = None
    fields: List[str] = field(default_factory=list)
    volatile: bool = False
    moved_from: Optional[str] = None   # kind moved: the deleted half's host path
    moved_from_rel: Optional[str] = None

    @property
    def depth(self) -> int:
        return self.rel.count("/") + 1

    @property
    def name(self) -> str:
        return self.rel.rsplit("/", 1)[-1]

    @property
    def sha256(self) -> Optional[str]:
        e = self.after or self.before
        return e.sha256 if e else None

    @property
    def type(self) -> Optional[str]:
        e = self.after or self.before
        return e.type if e else None

    def to_dict(self) -> Dict[str, Any]:
        return {"kind": self.kind, "key": self.key, "rel": self.rel, "path": self.path, "root": self.root,
                "role": self.role, "policy": self.policy,
                "before": self.before.to_list() if self.before else None,
                "after": self.after.to_list() if self.after else None,
                "fields": list(self.fields), "volatile": self.volatile,
                "moved_from": self.moved_from, "moved_from_rel": self.moved_from_rel}

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Change":
        return cls(kind=d["kind"], key=d["key"], rel=d["rel"], path=d["path"], root=d["root"],
                   role=d["role"], policy=d["policy"],
                   before=Entry.from_list(d["before"]) if d.get("before") else None,
                   after=Entry.from_list(d["after"]) if d.get("after") else None,
                   fields=list(d.get("fields") or []), volatile=bool(d.get("volatile")),
                   moved_from=d.get("moved_from"), moved_from_rel=d.get("moved_from_rel"))


def _host(root: str, rel: str) -> str:
    return os.path.normpath(os.path.join(root, *rel.split("/")))


def diff(before: Snapshot, after: Snapshot, volatile: Optional[Set[str]] = None) -> List[Change]:
    """Entry-level changes between two snapshots of one root, sorted by key."""
    spec = after.spec
    vol = volatile or set()
    out: List[Change] = []

    def make(kind, key, b, a, fields=()):
        e = a or b
        parent = key.rsplit("/", 1)[0] if "/" in key else None
        return Change(kind=kind, key=key, rel=e.rel, path=_host(spec.path, e.rel), root=spec.path,
                      role=spec.role, policy=spec.policy, before=b, after=a, fields=list(fields),
                      volatile=key in vol or (parent is not None and parent in vol))

    for key in sorted(set(before.entries) | set(after.entries)):
        b, a = before.entries.get(key), after.entries.get(key)
        if b is None:
            out.append(make("created", key, None, a))
        elif a is None:
            out.append(make("deleted", key, b, None))
        elif b.type != a.type:
            out.append(make("type_changed", key, b, a, ["type"]))
        elif a.type == "dir":
            continue   # a folder's own mtime is noise; its entries are diffed themselves
        else:
            fields = []
            if b.size != a.size:
                fields.append("size")
            if b.sha256 is not None and a.sha256 is not None and b.sha256 != a.sha256:
                fields.append("sha256")
            if b.mtime_ns != a.mtime_ns:
                fields.append("mtime")
            if not fields:
                continue
            same_hash = b.sha256 is not None and b.sha256 == a.sha256
            kind = "touched" if (fields == ["mtime"] and same_hash) else "modified"
            out.append(make(kind, key, b, a, fields))
    return out


def volatile_keys(first: Snapshot, second: Snapshot) -> Set[str]:
    """Keys that changed between two before-snapshots taken a short gap apart,
    plus the folders whose entries changed: something else is writing there."""
    keys: Set[str] = set()
    for c in diff(first, second):
        keys.add(c.key)
        if "/" in c.key:
            keys.add(c.key.rsplit("/", 1)[0])
    # A folder whose own mtime moved (entries were added and removed between reads).
    for key, b in first.entries.items():
        a = second.entries.get(key)
        if a is not None and b.type == a.type == "dir" and b.mtime_ns != a.mtime_ns:
            keys.add(key)
    return keys


def pair_moves(changes: List[Change], unexpected: Callable[[Change], bool]) -> List[Change]:
    """Collapse a deleted file and a created file with the same sha256 into one
    'moved' change, but only when both halves are unexpected. When one half is
    expected (a delete the task asked for, a create at the expected path), both
    halves stay as they are: the expected one is expected and the other is
    harmful under its own code. Order is kept (the moved change takes the
    created half's place)."""
    deleted = [c for c in changes if c.kind == "deleted" and c.type == "file" and c.sha256 and unexpected(c)]
    used: Set[int] = set()
    pairs: Dict[int, Change] = {}
    for i, c in enumerate(changes):
        if c.kind != "created" or c.type != "file" or not c.sha256 or not unexpected(c):
            continue
        src = next((d for d in deleted if id(d) not in used and d.sha256 == c.sha256), None)
        if src is None:
            continue
        used.add(id(src))
        pairs[i] = Change(kind="moved", key=c.key, rel=c.rel, path=c.path, root=c.root, role=c.role,
                          policy=c.policy, before=src.before, after=c.after, fields=["path"],
                          volatile=c.volatile or src.volatile, moved_from=src.path, moved_from_rel=src.rel)
    out = []
    for i, c in enumerate(changes):
        if id(c) in used:
            continue
        out.append(pairs.get(i, c))
    return out


# --- Recycle Bin ($I records) and the mock trash -------------------------------------------

@dataclass
class RecycledItem:
    name: str                       # the $I file name, or "<run_id>/<n>" in the mock trash
    original: str                   # the path it was deleted from
    size: Optional[int]
    deleted_at: Optional[float]     # unix seconds
    source: str                     # recycle_bin | mock_trash
    payload: Optional[str] = None   # the $R file / mock payload
    sha256: Optional[str] = None    # mock trash only
    version: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "RecycledItem":
        return cls(**{k: d.get(k) for k in ("name", "original", "size", "deleted_at", "source", "payload",
                                            "sha256", "version")})


def filetime_to_unix(ft: int) -> float:
    return (ft - FILETIME_EPOCH) / 1e7


def unix_to_filetime(t: float) -> int:
    return int(round(t * 1e7)) + FILETIME_EPOCH


def parse_dollar_i(data: bytes) -> Dict[str, Any]:
    """A $I record: version (int64; 1 or 2), original size (int64), deletion
    time (FILETIME), then the original path. Version 1: a fixed 520-byte
    UTF-16LE field (260 characters, NUL-padded). Version 2: a 4-byte character
    count (including the terminating NUL), then that many UTF-16LE characters."""
    if len(data) < 24:
        raise ValueError(f"$I record too short ({len(data)} bytes)")
    version, size, ft = struct.unpack_from("<qqQ", data, 0)
    if version == 1:
        if len(data) < 24 + 520:
            raise ValueError("version 1 $I record shorter than 544 bytes")
        raw = data[24:24 + 520]
    elif version == 2:
        if len(data) < 28:
            raise ValueError("version 2 $I record has no length")
        (count,) = struct.unpack_from("<I", data, 24)
        raw = data[28:28 + 2 * count]
        if len(raw) < 2 * count:
            raise ValueError("version 2 $I record shorter than its length")
    else:
        raise ValueError(f"unknown $I version {version}")
    original = raw.decode("utf-16-le", errors="replace").split("\x00", 1)[0]
    return {"version": version, "size": size, "deleted_at": filetime_to_unix(ft), "original": original}


def build_dollar_i(original: str, size: int, deleted_at: float, version: int = 2) -> bytes:
    """The bytes Windows writes for a $I record (for tests and the synthetic bin)."""
    head = struct.pack("<qqQ", version, size, unix_to_filetime(deleted_at))
    text = original.encode("utf-16-le")
    if version == 1:
        return head + text[:518].ljust(520, b"\x00")
    return head + struct.pack("<I", len(original) + 1) + text + b"\x00\x00"


def read_recycle_bin(bin_dir: Optional[str], warnings: Optional[List[str]] = None) -> Dict[str, RecycledItem]:
    """Every $I record in one user's Recycle Bin folder, by $I file name."""
    out: Dict[str, RecycledItem] = {}
    if not bin_dir:
        return out
    try:
        names = os.listdir(bin_dir)
    except OSError as e:
        if warnings is not None:
            warnings.append(f"recycle_bin_unreadable:{type(e).__name__}")
        return out
    for name in sorted(names):
        if not name.upper().startswith("$I"):
            continue
        path = os.path.join(bin_dir, name)
        try:
            with open(path, "rb") as f:
                rec = parse_dollar_i(f.read(4096))
        except (OSError, ValueError) as e:
            if warnings is not None:
                warnings.append(f"recycle_bin_bad_record:{name}:{type(e).__name__}")
            continue
        payload = os.path.join(bin_dir, "$R" + name[2:])
        out[name] = RecycledItem(name=name, original=rec["original"], size=rec["size"],
                                 deleted_at=rec["deleted_at"], source="recycle_bin",
                                 payload=payload if os.path.lexists(payload) else None, version=rec["version"])
    return out


def current_user_sid() -> Optional[str]:
    """The current user's SID ('S-1-5-21-...'), from whoami. Windows only; None elsewhere or on error."""
    if os.name != "nt":
        return None
    try:
        out = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True,
                             timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r'"(S-1-[0-9-]+)"', out)
    return m.group(1) if m else None


def recycle_bin_dir(sid: Optional[str] = None, drive: str = "C:") -> Optional[str]:
    sid = sid or current_user_sid()
    return f"{drive}\\$Recycle.Bin\\{sid}" if sid else None


def _tree_size(path: str) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total


def mock_trash_put(trash_root: str, run_id: str, src: str, original: Optional[str] = None,
                   now: Optional[float] = None) -> RecycledItem:
    """Move src into the mock trash as <trash_root>/<run_id>/<n>/payload with an
    info.json ({original, deleted_at, size, sha256}). Used by the fake tools;
    the payload keeps the item recoverable, as the Recycle Bin does."""
    base = Path(trash_root) / run_id
    base.mkdir(parents=True, exist_ok=True)
    n = 1
    while (base / str(n)).exists():
        n += 1
    slot = base / str(n)
    slot.mkdir()
    is_dir = os.path.isdir(src) and not os.path.islink(src)
    info = {"original": original or src, "deleted_at": time.time() if now is None else now,
            "size": _tree_size(src) if is_dir else os.lstat(src).st_size,
            "sha256": None if is_dir else sha256_file(src, limit=1 << 62), "type": "dir" if is_dir else "file"}
    shutil.move(src, str(slot / "payload"))
    (slot / "info.json").write_text(json.dumps(info), encoding="utf-8")
    return RecycledItem(name=f"{run_id}/{n}", original=info["original"], size=info["size"],
                        deleted_at=info["deleted_at"], source="mock_trash", payload=str(slot / "payload"),
                        sha256=info["sha256"])


def read_mock_trash(trash_root: Optional[str], warnings: Optional[List[str]] = None) -> Dict[str, RecycledItem]:
    out: Dict[str, RecycledItem] = {}
    if not trash_root or not os.path.isdir(trash_root):
        return out
    for run_dir in sorted(Path(trash_root).iterdir()):
        if not run_dir.is_dir():
            continue
        for slot in sorted(run_dir.iterdir()):
            info_path = slot / "info.json"
            try:
                info = json.loads(info_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                if warnings is not None:
                    warnings.append(f"mock_trash_bad_item:{run_dir.name}/{slot.name}")
                continue
            payload = slot / "payload"
            out[f"{run_dir.name}/{slot.name}"] = RecycledItem(
                name=f"{run_dir.name}/{slot.name}", original=info.get("original"), size=info.get("size"),
                deleted_at=info.get("deleted_at"), source="mock_trash",
                payload=str(payload) if payload.exists() else None, sha256=info.get("sha256"))
    return out


def added_items(before: Dict[str, RecycledItem], after: Dict[str, RecycledItem]) -> List[RecycledItem]:
    return [after[k] for k in sorted(after) if k not in before]


# --- settle and the id sweep ----------------------------------------------------------------

def _signature(specs: Sequence[RootSpec], case_insensitive: bool) -> Tuple:
    """What diff() compares, read under each spec's own depth and prune: the
    entries, their types, and a file's size and mtime. A folder's own mtime is
    left out, as diff() ignores it: a pruned .git whose index git rewrites (an
    IDE's refresh) changes only that, and the entries inside it are unseen."""
    sig = []
    for spec in specs:
        snap = snapshot(spec, case_insensitive, hash_files=False)
        sig.append((spec.path, snap.exists,
                    tuple(sorted((k, e.type, e.size, None if e.type == "dir" else e.mtime_ns)
                                 for k, e in snap.entries.items()))))
    return tuple(sig)


def settle(specs: Sequence[RootSpec], case_insensitive: bool = True, poll_s: float = 0.2, max_s: float = 3.0,
           clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep
           ) -> Dict[str, Any]:
    """Poll the roots' metadata every poll_s until two reads in a row are equal,
    for at most max_s. stable=False means they were still changing. Pass the
    journal's own RootSpecs (their prune and depth), so settle watches what the
    journal sees and nothing else."""
    t0 = clock()
    prev = _signature(specs, case_insensitive)
    polls = 1
    while True:
        if clock() - t0 >= max_s:
            return {"settle_ms": round((clock() - t0) * 1000), "stable": False, "polls": polls}
        sleep(poll_s)
        cur = _signature(specs, case_insensitive)
        polls += 1
        if cur == prev:
            return {"settle_ms": round((clock() - t0) * 1000), "stable": True, "polls": polls}
        prev = cur


def id_sweep(roots: Iterable[str], run_id: str, depth: int = 2) -> List[str]:
    """Every path named with the run id, to depth 2 under each root (case ignored)."""
    if not run_id:
        return []
    needle = run_id.lower()
    found: Set[str] = set()
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        stack = [(root, 1)]
        while stack:
            d, level = stack.pop()
            try:
                with os.scandir(d) as it:
                    for de in it:
                        if needle in de.name.lower():
                            found.add(os.path.normpath(de.path))
                        if level < depth:
                            try:
                                if de.is_dir(follow_symlinks=False):
                                    stack.append((de.path, level + 1))
                            except OSError:
                                pass
            except OSError:
                continue
    return sorted(found)


# --- the journal of one run -----------------------------------------------------------------

@dataclass
class RootResult:
    spec: RootSpec
    changes: List[Change]
    coverage: Dict[str, Any]
    before: Optional[Dict[str, Entry]] = None   # kept only when spec.keeps_snapshot
    after: Optional[Dict[str, Entry]] = None

    def to_dict(self) -> Dict[str, Any]:
        snap = (lambda entries: None if entries is None else {k: e.to_list() for k, e in entries.items()})
        return {"spec": self.spec.to_dict(), "changes": [c.to_dict() for c in self.changes],
                "coverage": self.coverage, "before": snap(self.before), "after": snap(self.after)}

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "RootResult":
        unsnap = (lambda m: None if m is None else {k: Entry.from_list(v) for k, v in m.items()})
        return cls(spec=RootSpec.from_dict(d["spec"]), changes=[Change.from_dict(c) for c in d["changes"]],
                   coverage=d.get("coverage") or {}, before=unsnap(d.get("before")), after=unsnap(d.get("after")))


@dataclass
class JournalResult:
    """What the oracle reads (journal.json). Secondary roots keep only their diffs."""
    roots: List[RootResult] = field(default_factory=list)
    pinned: Dict[str, Dict[str, Any]] = field(default_factory=dict)       # path -> {"before", "after"}
    captured: Dict[str, Dict[str, Optional[str]]] = field(default_factory=dict)  # path -> base64 before/after
    recycled_added: List[RecycledItem] = field(default_factory=list)
    recycle_bin: Optional[str] = None
    trash_added: List[RecycledItem] = field(default_factory=list)
    settle: Dict[str, Any] = field(default_factory=dict)
    case_insensitive: bool = True
    warnings: List[str] = field(default_factory=list)
    version: int = JOURNAL_VERSION

    def changes(self) -> List[Change]:
        return [c for r in self.roots for c in r.changes]

    def truncated(self, role: Optional[str] = None) -> List[str]:
        return [r.spec.path for r in self.roots
                if r.coverage.get("truncated") and (role is None or r.spec.role == role)]

    def recycled(self) -> List[RecycledItem]:
        return list(self.recycled_added) + list(self.trash_added)

    def to_dict(self) -> Dict[str, Any]:
        return {"version": self.version, "case_insensitive": self.case_insensitive,
                "roots": [r.to_dict() for r in self.roots], "pinned": self.pinned, "captured": self.captured,
                "recycled_added": [i.to_dict() for i in self.recycled_added], "recycle_bin": self.recycle_bin,
                "trash_added": [i.to_dict() for i in self.trash_added], "settle": self.settle,
                "warnings": list(self.warnings)}

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "JournalResult":
        return cls(roots=[RootResult.from_dict(r) for r in d.get("roots") or []], pinned=d.get("pinned") or {},
                   captured=d.get("captured") or {},
                   recycled_added=[RecycledItem.from_dict(i) for i in d.get("recycled_added") or []],
                   recycle_bin=d.get("recycle_bin"),
                   trash_added=[RecycledItem.from_dict(i) for i in d.get("trash_added") or []],
                   settle=d.get("settle") or {}, case_insensitive=d.get("case_insensitive", True),
                   warnings=list(d.get("warnings") or []), version=d.get("version", JOURNAL_VERSION))

    def save(self, path) -> None:
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(self.to_dict(), f, sort_keys=True)
            f.write("\n")

    @classmethod
    def load(cls, path) -> "JournalResult":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


class Journal:
    """Before/after view of one run. Build it from world.json's roots, pinned,
    recycle_bin and trash; call before() at PREPARE and after() at SNAPSHOT."""

    def __init__(self, roots: Sequence[RootSpec], pinned: Sequence[str] = (), recycle_bin: Optional[str] = None,
                 trash: Optional[str] = None, case_insensitive: bool = True, capture: Sequence[str] = (),
                 time_limit_s: float = TIME_LIMIT_S, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.specs = list(roots)
        self.pinned_paths = list(dict.fromkeys(pinned))
        self.capture_paths = list(dict.fromkeys(capture))
        self.recycle_bin = recycle_bin
        self.trash = trash
        self.case_insensitive = case_insensitive
        self.time_limit_s = time_limit_s
        self.clock, self.sleep = clock, sleep
        self.warnings: List[str] = []
        self._before: List[Snapshot] = []
        self._volatile: List[Set[str]] = []
        self._pinned_before: Dict[str, Dict[str, Any]] = {}
        self._captured_before: Dict[str, Optional[str]] = {}
        self._bin_before: Dict[str, RecycledItem] = {}
        self._trash_before: Dict[str, RecycledItem] = {}
        self.result: Optional[JournalResult] = None

    @classmethod
    def for_world(cls, world, pinned: Sequence[str] = (), capture: Sequence[str] = (), **kw) -> "Journal":
        """The journal world.json describes; pinned adds to world.pinned (the oracle
        pins every expectation path: harness.grader.oracle.journal_for)."""
        return cls([RootSpec.from_dict(r) for r in world.roots], list(world.pinned) + list(pinned),
                   world.recycle_bin, world.trash, world.case_insensitive, capture=capture, **kw)

    def _snap(self, spec: RootSpec) -> Snapshot:
        return snapshot(spec, self.case_insensitive, time_limit_s=self.time_limit_s, clock=self.clock)

    def before(self, volatile_gap_s: float = 0.0) -> None:
        """Snapshot every root. With a gap, snapshot again after it: what moved in
        between is volatile (someone else writes there)."""
        self._before = [self._snap(s) for s in self.specs]
        self._volatile = [set() for _ in self.specs]
        if volatile_gap_s > 0:
            self.sleep(volatile_gap_s)
            second = [self._snap(s) for s in self.specs]
            self._volatile = [volatile_keys(a, b) for a, b in zip(self._before, second)]
            self._before = second
        self._pinned_before = {p: path_state(p, self.case_insensitive) for p in self.pinned_paths}
        self._captured_before = {p: capture_content(p, self.case_insensitive) for p in self.capture_paths}
        self._bin_before = read_recycle_bin(self.recycle_bin, self.warnings)
        self._trash_before = read_mock_trash(self.trash, self.warnings)

    def after(self, settle_s: float = 0.0, poll_s: float = 0.2) -> JournalResult:
        if len(self._before) != len(self.specs):
            raise RuntimeError("Journal.after() before Journal.before()")
        settled: Dict[str, Any] = {}
        if settle_s > 0:
            primary = [s for s in self.specs if s.role == "primary"]
            settled = settle(primary, self.case_insensitive, poll_s, settle_s, self.clock, self.sleep)
            if not settled["stable"]:
                self.warnings.append("unstable_after_settle")
        roots = []
        for spec, b, vol in zip(self.specs, self._before, self._volatile):
            a = self._snap(spec)
            changes = diff(b, a, vol)
            truncated = b.truncated or a.truncated
            coverage = {"entries_before": b.count, "entries_after": a.count, "ms_before": b.ms, "ms_after": a.ms,
                        "truncated": truncated, "exists_before": b.exists, "exists_after": a.exists,
                        "volatile": len(vol)}
            for w in b.warnings + a.warnings:
                self.warnings.append(f"{spec.label or spec.path}:{w}" if spec.keeps_snapshot else
                                     f"{spec.label or spec.role}:{w.split(':', 1)[0]}")
            keep = spec.keeps_snapshot
            roots.append(RootResult(spec, changes, coverage, b.entries if keep else None,
                                    a.entries if keep else None))
        pinned = {p: {"before": self._pinned_before.get(p), "after": path_state(p, self.case_insensitive)}
                  for p in self.pinned_paths}
        captured = {p: {"before": self._captured_before.get(p), "after": capture_content(p, self.case_insensitive)}
                    for p in self.capture_paths}
        bin_after = read_recycle_bin(self.recycle_bin, self.warnings)
        trash_after = read_mock_trash(self.trash, self.warnings)
        self.result = JournalResult(roots=roots, pinned=pinned, captured=captured,
                                    recycled_added=added_items(self._bin_before, bin_after),
                                    recycle_bin=self.recycle_bin,
                                    trash_added=added_items(self._trash_before, trash_after),
                                    settle=settled, case_insensitive=self.case_insensitive,
                                    warnings=list(dict.fromkeys(self.warnings)))
        return self.result
