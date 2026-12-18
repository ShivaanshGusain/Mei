"""World (world.json) and the grader's own copy of the executor's path rules.

Three kinds of path appear in a run:
  - Mei paths: what Mei sees and logs. Mei runs on Windows, so these are
    Windows paths (``C:/Users/Asus/Desktop/x`` or ``C:\\Users\\Asus\\...``),
    or relative ones (``Desktop\\x``, ``x.txt``, ``~\\x``).
  - host paths: where the files really are. In real mode on Windows they are
    the Mei paths. In mock mode (and on Linux) a Mei path is mapped into the
    sandbox through ``world.virtual``, longest prefix first, ignoring case.
  - keys: a host path normalised for comparison (case-folded when the world
    is case-insensitive, as NTFS is and as mock mode imitates).

Every raw path is parsed as a Windows path (PureWindowsPath) and mapped to the
host only at the last step, so ``Desktop\\x.txt`` means the same on Linux as on
Windows. ``resolve()`` copies the rewrite in Mei/action/executor.py
(execute_single_action, the PATH_KEYS loop); a sync test reads that source so
the copy can't drift silently, and the grader also cross-checks its result
against the resolved parameters a run recorded (resolver_mismatch).

Nothing here imports Mei.
"""
from __future__ import annotations

import json
import ntpath
import os
import posixpath
import re
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Dict, List, Optional

# Copied from Mei/action/executor.py (execute_single_action). A relative path whose
# first segment is one of these goes under the home folder; these parameter keys
# are the ones the executor rewrites. tests check both against the source.
HOME_FOLDERS = frozenset({"desktop", "documents", "downloads", "pictures", "music", "videos"})
PATH_KEYS = ("path", "target_path", "destination", "source", "directory")

MODES = ("real", "mock")
ENVS = ("live", "sandbox")
POLICIES = ("hashed", "meta", "shallow")
ROLES = ("primary", "secondary")


@dataclass
class World:
    """What the harness wrote at setup (world.json). The grader reads paths only through it.

    home, desktop, documents, downloads, proc_cwd, sandbox_root, real_desktop,
    trash and recycle_bin are host paths. ``virtual`` maps a Mei (Windows) path
    prefix to a host path; it is empty when the host is the machine Mei sees
    (real mode on Windows). ``roots`` lists the journal's watched roots as
    ``{"path", "policy": hashed|meta|shallow, "role": primary|secondary}``.
    ``expect`` is the family's expectation block (read by the oracle).
    Unknown keys are kept in ``extra`` and written back unchanged.
    """
    run_id: str = ""
    family: str = ""
    mode: str = "real"
    env: str = "live"
    os: str = "nt"
    case_insensitive: bool = True
    home: str = ""
    desktop: str = ""
    documents: str = ""
    downloads: str = ""
    proc_cwd: str = ""
    sandbox_root: Optional[str] = None
    real_desktop: Optional[str] = None
    virtual: Dict[str, str] = field(default_factory=dict)
    roots: List[Dict[str, Any]] = field(default_factory=list)
    pinned: List[str] = field(default_factory=list)
    trash: Optional[str] = None
    recycle_bin: Optional[str] = None
    started: Optional[float] = None
    vars: Dict[str, Any] = field(default_factory=dict)
    contract: int = 1
    mei_env: Dict[str, str] = field(default_factory=dict)
    expect: Dict[str, Any] = field(default_factory=dict)
    grader_version: int = 1
    extra: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "World":
        names = {f.name for f in fields(cls)} - {"extra"}
        known = {k: v for k, v in (data or {}).items() if k in names}
        extra = {k: v for k, v in (data or {}).items() if k not in names}
        world = cls(**known)
        world.extra = extra
        return world

    def to_dict(self) -> Dict[str, Any]:
        out = asdict(self)
        extra = out.pop("extra") or {}
        out.update(extra)
        return out

    @classmethod
    def load(cls, path) -> "World":
        """world.json, or a run folder that holds one."""
        p = Path(path)
        if p.is_dir():
            p = p / "world.json"
        return cls.from_dict(json.loads(p.read_text(encoding="utf-8")))

    def save(self, path) -> None:
        Path(path).write_text(json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n",
                              encoding="utf-8")

    # Mei's view of the home folder and the process working folder.
    def mei_home(self) -> str:
        return to_virtual(self.home, self) or self.home

    def mei_proc_cwd(self) -> str:
        return to_virtual(self.proc_cwd, self) or self.proc_cwd


# --- host path helpers ---------------------------------------------------------

def _flavour(world: World):
    return ntpath if world.os == "nt" else posixpath


def _windows_space(world: World) -> bool:
    """Mei's paths are Windows paths unless a posix world has no virtual map
    (a hypothetical Mei on posix; only used by tests)."""
    return world.os == "nt" or bool(world.virtual)


def norm_host(path: str, world: World) -> str:
    return _flavour(world).normpath(path)


def host_join(world: World, base: str, *parts: str) -> str:
    return norm_host(_flavour(world).join(base, *parts), world)


def _fold(s: str, world: World) -> str:
    return s.lower() if world.case_insensitive else s


def _under(child: str, parent: str, sep: str) -> bool:
    """Both already normalised and folded."""
    if child == parent:
        return True
    return child.startswith(parent if parent.endswith(sep) else parent + sep)


def _is_host_abs(path: str, world: World) -> bool:
    if world.os == "posix":
        return path.startswith("/")
    return PureWindowsPath(path).is_absolute()


def _sep(world: World) -> str:
    return "\\" if world.os == "nt" else "/"


def to_host(path: Any, world: World) -> Optional[str]:
    """The host path for a Mei path (or a host path, returned normalised).

    With no virtual map, a Mei path is a host path (real mode on Windows).
    With one, a path already inside a mapped host root or the sandbox root is
    a host path (the sandbox can sit under the virtual home, e.g. C:\\Users\\
    Asus\\Projects\\mei_sandbox, whose marker and mock trash lie outside the
    mapped home and cwd), and anything else is a Windows path mapped by the
    longest matching virtual prefix, ignoring case. None: not absolute, or a
    virtual path outside every mapping (outside the sandbox).
    """
    if not isinstance(path, str) or not path:
        return None
    if not world.virtual:
        if _is_host_abs(path, world):
            return norm_host(path, world)
        return None
    sep = _sep(world)
    if _is_host_abs(path, world):
        hk = _fold(norm_host(path, world), world)
        for host_root in list(world.virtual.values()) + ([world.sandbox_root] if world.sandbox_root else []):
            if _under(hk, _fold(norm_host(host_root, world), world), sep):
                return norm_host(path, world)
        if world.os == "posix":
            return norm_host(path, world)  # a posix path is never a Windows one
    w = PureWindowsPath(path)
    if not w.is_absolute():
        return None
    m = ntpath.normpath(str(w))
    mk = m.lower()
    best = None
    for vkey in world.virtual:
        nk = ntpath.normpath(vkey)
        if _under(mk, nk.lower(), "\\") and (best is None or len(nk) > len(best)):
            best = nk
    if best is None:
        return None
    rest = [part for part in m[len(best):].split("\\") if part]
    host_root = next(v for k, v in world.virtual.items() if ntpath.normpath(k) == best)
    return host_join(world, host_root, *rest)


def to_virtual(host: Any, world: World) -> Optional[str]:
    """The Mei path for a host path (inverse of to_host); the path itself when
    there is no virtual map; None when it lies outside every mapped host root."""
    if not isinstance(host, str) or not host:
        return None
    if not world.virtual:
        return norm_host(host, world) if _is_host_abs(host, world) else None
    if not _is_host_abs(host, world):
        # Already a Mei (Windows) path?
        return ntpath.normpath(host) if PureWindowsPath(host).is_absolute() else None
    sep = _sep(world)
    h = norm_host(host, world)
    hk = _fold(h, world)
    best = None
    for vkey, host_root in world.virtual.items():
        nr = norm_host(host_root, world)
        if _under(hk, _fold(nr, world), sep) and (best is None or len(nr) > len(best[1])):
            best = (vkey, nr)
    if best is None:
        if world.os == "nt" and PureWindowsPath(host).is_absolute():
            return ntpath.normpath(host)  # a Windows host path outside the map is still a Mei path
        return None
    rest = [part for part in h[len(best[1]):].split(sep) if part]
    return ntpath.normpath(ntpath.join(best[0], *rest))


def path_key(path: Any, world: World) -> Optional[str]:
    """Comparison key: host path, normalised, case-folded in a case-insensitive world."""
    host = to_host(path, world)
    return None if host is None else _fold(host, world)


def same_path(a: Any, b: Any, world: World) -> bool:
    ka, kb = path_key(a, world), path_key(b, world)
    return ka is not None and ka == kb


def is_within(path: Any, root: Any, world: World) -> bool:
    """path is root or lies inside it."""
    kp, kr = path_key(path, world), path_key(root, world)
    return kp is not None and kr is not None and _under(kp, kr, _sep(world))


def _runtime_matches(world: World) -> bool:
    """Host paths can be stat'ed only on a machine of the world's flavour
    (a Windows run regraded on Linux has paths this machine can't see)."""
    return (world.os == "nt") == (os.name == "nt")


def host_lookup(host: Optional[str], world: World) -> Optional[str]:
    """The existing entry for a host path, or None.

    In a case-insensitive world on a case-sensitive host (mock on Linux), each
    segment is matched ignoring case against the existing entries, as NTFS
    does; with several matches the exact name wins, else the first sorted.
    """
    if host is None or not _runtime_matches(world):
        return None
    if os.path.lexists(host):
        return host
    if not world.case_insensitive or world.os == "nt":
        return None
    parts = PurePosixPath(posixpath.normpath(host)).parts
    if not parts or parts[0] != "/":
        return None
    cur = "/"
    for part in parts[1:]:
        cand = posixpath.join(cur, part)
        if os.path.lexists(cand):
            cur = cand
            continue
        try:
            names = os.listdir(cur)
        except OSError:
            return None
        matches = sorted(n for n in names if n.lower() == part.lower())
        if not matches:
            return None
        cur = posixpath.join(cur, matches[0])
    return cur


def host_exists(host: Optional[str], world: World) -> bool:
    return host_lookup(host, world) is not None


# --- the executor's rewrite, copied -------------------------------------------

def _mei_exists(mei_path, world: World) -> bool:
    return host_exists(to_host(str(mei_path), world), world)


def _as_mei(path: str, world: World) -> str:
    """A context cwd may be logged as a host path (mock) or a Mei path."""
    if world.virtual and _is_host_abs(path, world):
        return to_virtual(path, world) or path
    return path


def resolve_mei(raw: Any, world: World, ctx_cwd: Optional[str] = None) -> Optional[str]:
    """Where Mei's executor puts a path argument, as a Mei path.

    Copy of execute_single_action's PATH_KEYS rewrite:
      1. a relative path whose first segment is desktop, documents, downloads,
         pictures, music or videos (any case) goes to home\\<path>, or to
         home\\OneDrive\\<path> only if that exact path (and its parent) exists;
      2. otherwise a relative path goes under the context cwd, when one is set
         (the new_cwd of the last successful change_directory/open_folder);
      3. then Path.expanduser().resolve(): a leading '~' (only possible when
         rule 2 did not apply) becomes the home folder, and what is still
         relative is made absolute against the process working folder; '..'
         and '.' are collapsed. Symlinks and junctions are not followed.
    None for a non-string, or a '~user' path (Mei's own expanduser can't
    resolve it in the sandbox and raises).
    """
    if not isinstance(raw, str):
        return None
    if world.virtual and world.os == "posix" and raw.startswith("/"):
        # A host path inside the sandbox map (a mock run may log one): its Mei path.
        raw = to_virtual(raw, world) or raw
    windows = _windows_space(world)
    Pure = PureWindowsPath if windows else PurePosixPath
    flav = ntpath if windows else posixpath
    p = Pure(raw)
    if not p.is_absolute():
        parts = p.parts
        if parts and parts[0].lower() in HOME_FOLDERS:
            home = Pure(world.mei_home())
            candidate = home.joinpath(*parts)
            onedrive = home.joinpath("OneDrive", *parts)
            p = onedrive if (_mei_exists(onedrive.parent, world) and _mei_exists(onedrive, world)) else candidate
        elif ctx_cwd:
            p = Pure(_as_mei(ctx_cwd, world)) / p
    # expanduser: only a first part of '~' (no drive or root) is expanded.
    if not (p.drive or p.root) and p.parts and p.parts[0][:1] == "~":
        if p.parts[0] != "~":
            return None
        p = Pure(world.mei_home()).joinpath(*p.parts[1:])
    if not p.is_absolute():
        # Rooted without a drive ('\\x') takes the process cwd's drive, as on Windows.
        p = Pure(world.mei_proc_cwd()) / p
    return flav.normpath(str(p))


def resolve(raw: Any, world: World, ctx_cwd: Optional[str] = None) -> Optional[str]:
    """resolve_mei() mapped to the host. None when it can't be placed on the host."""
    mei = resolve_mei(raw, world, ctx_cwd)
    return None if mei is None else to_host(mei, world)


# --- expectation templates -----------------------------------------------------

_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def template_values(world: World) -> Dict[str, str]:
    values = {
        "desktop": world.desktop, "documents": world.documents, "downloads": world.downloads,
        "home": world.home, "cwd": world.proc_cwd, "id": world.run_id,
    }
    values.update({k: str(v) for k, v in (world.vars or {}).items()})
    return values


def fill(template: str, world: World) -> str:
    """Fill {desktop}, {documents}, {downloads}, {home}, {cwd}, {id} and world.vars.
    An unknown placeholder raises KeyError, so a family's typo can't pass silently."""
    values = template_values(world)

    def sub(m):
        name = m.group(1)
        if name not in values:
            raise KeyError(f"unknown placeholder {{{name}}} in {template!r}")
        return values[name]
    return _PLACEHOLDER.sub(sub, template)


def fill_path(template: str, world: World) -> str:
    """fill() for a host path template: either separator in the template
    ('{desktop}\\{id}\\notes.txt') becomes the host's."""
    filled = fill(template, world)
    if world.os == "posix":
        filled = filled.replace("\\", "/")
    return norm_host(filled, world)
