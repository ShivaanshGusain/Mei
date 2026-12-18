"""Phase 1b-04: mock mode's tools (harness/fake_tools.py) behave as Mei's handlers.

Each case runs twice on the same starting tree: through Mei's real handler
functions (fs_write.py, fs_manage.py, loaded with stand-ins as
tests/test_fs_write_truthful.py does; the guardrail stand-in resolves the path
and checks existence but allows every write) on a host folder, and through the
fake tools on Mei (Windows) paths mapped into another host folder. The result
(success, error code, data with the root replaced) and the final trees must be
equal. Case-only renames are left out (Linux is case-sensitive; Windows runs
them in the self-test). Copies the fake tools keep of Mei's tables are checked
against the source.
"""
from __future__ import annotations

import importlib.util
import os
import sys
import types
from pathlib import Path

import pytest

from harness.fake_tools import LIVE_WRITE_ROOTS, SHELL_TOOLS, FakeExecutor, FakeTools
from harness.grader.paths import World
from harness.grader.schemas import _literal

REPO = Path(__file__).resolve().parents[2]
SYSTEM = REPO / "Mei" / "action" / "handlers" / "system"
MEI_ROOT = "C:\\P"
HOST_OS = "nt" if os.name == "nt" else "posix"   # the host's own path flavour


def _pkg(name):
    m = types.ModuleType(name)
    m.__path__ = []
    return m


@pytest.fixture
def handlers(monkeypatch, tmp_path):
    monkeypatch.setenv("MEI_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("MEI_KUZU_DIR", str(tmp_path / "data" / "kuzu_memory"))
    for name in ("Mei.action", "Mei.action.handlers", "Mei.action.handlers.system"):
        monkeypatch.setitem(sys.modules, name, _pkg(name))
    ctx = types.ModuleType("Mei.action.context")
    ctx.ExecutionContext = object
    guard = types.ModuleType("Mei.action.handlers.system.guardrails")

    def validate_path_safe(p, must_exist=False, allow_write=False):
        path = Path(p).resolve()
        if must_exist and not path.exists():
            return (False, f"Path does not exist: {path}", None)
        return (True, None, path)
    guard.validate_path_safe = validate_path_safe
    guard.is_write_root = lambda p: False
    guard.get_limits = lambda: None
    monkeypatch.setitem(sys.modules, "Mei.action.context", ctx)
    monkeypatch.setitem(sys.modules, "Mei.action.handlers.system.guardrails", guard)
    mods = {}
    for name in ("fs_write", "fs_manage"):
        spec = importlib.util.spec_from_file_location(f"Mei.action.handlers.system.{name}", SYSTEM / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, mod)
        spec.loader.exec_module(mod)
        mods[name] = mod
    return mods


REAL = {"create_folder": ("fs_write", "create_folder_validate", "create_folder_execute"),
        "create_file": ("fs_write", "create_file_validate", "create_file_execute"),
        "create_file_or_folder": ("fs_write", "create_validate", "create_execute"),
        "write_to_file": ("fs_write", "write_validate", "write_execute"),
        "edit_file_by_lines": ("fs_write", "edit_by_lines_validate", "edit_by_lines_execute"),
        "rename_or_move": ("fs_manage", "rename_move_validate", "rename_move_execute")}
PATHS = ("path", "source", "destination")


def tree(root: Path):
    out = {}
    for dirpath, dirs, files in os.walk(root):
        rel = os.path.relpath(dirpath, root)
        for d in dirs:
            out[os.path.normpath(os.path.join(rel, d))] = "dir"
        for f in files:
            out[os.path.normpath(os.path.join(rel, f))] = Path(dirpath, f).read_bytes()
    return out


def build(root: Path, layout):
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in layout.items():
        p = root / rel
        if content is None:
            p.mkdir(parents=True, exist_ok=True)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content.encode("utf-8"))


def norm(value, root: str):
    if isinstance(value, str):
        v = value.replace(root, "<R>").replace("\\", "/")
        return v
    if isinstance(value, dict):
        return {k: norm(v, root) for k, v in value.items()}
    return value


def run_real(handlers, root: Path, action, params):
    mod, vname, ename = REAL[action]
    p = {k: (str(root / v) if k in PATHS else v) for k, v in params.items()}
    ok, err = getattr(handlers[mod], vname)(p)
    if not ok:
        return ("invalid", norm(err, str(root.resolve())))
    r = getattr(handlers[mod], ename)(p, None)
    return (r.success, r.error_code, norm(r.data, str(root.resolve())))


def run_fake(root: Path, action, params):
    world = World(os=HOST_OS, case_insensitive=True, home=str(root), virtual={MEI_ROOT: str(root)})
    tools = FakeTools(world)
    p = {k: (MEI_ROOT + "\\" + v.replace("/", "\\") if k in PATHS else v) for k, v in params.items()}
    ok, err = tools.validate(action, p)
    if not ok:
        return ("invalid", norm(err, MEI_ROOT))
    r = tools.impl_for(action)(p, None)
    return (r.success, r.error_code, norm(r.data, MEI_ROOT))


CASES = [
    ("new folder", {}, [("create_folder", {"path": "a/new"})]),
    ("existing folder", {"d": None}, [("create_folder", {"path": "d"})]),
    ("folder where a file is", {"f.txt": "x"}, [("create_folder", {"path": "f.txt"})]),
    ("folder with content refused", {}, [("create_folder", {"path": "a", "content": "x"})]),
    ("new file with content", {}, [("create_file", {"path": "sub/n.txt", "content": "hello\n"})]),
    ("file where a folder is", {"d": None}, [("create_file", {"path": "d"})]),
    ("existing file, other content", {"f.txt": "old"}, [("create_file", {"path": "f.txt", "content": "new"})]),
    ("existing file, same content", {"f.txt": "same"}, [("create_file", {"path": "f.txt", "content": "same"})]),
    ("legacy is_dir strings", {}, [("create_file_or_folder", {"path": "f", "is_dir": "false"}),
                                   ("create_file_or_folder", {"path": "g", "is_dir": "true"})]),
    ("write modes", {"w.txt": "start "}, [("write_to_file", {"path": "w.txt", "content": "more"}),
                                          ("write_to_file", {"path": "w.txt", "content": "x", "mode": "append"}),
                                          ("write_to_file", {"path": "w2/n.txt", "content": "new", "mode": "write"}),
                                          ("write_to_file", {"path": "w.txt", "content": "over", "mode": "overwrite"}),
                                          ("write_to_file", {"path": "w.txt", "content": "y", "mode": "replace"})]),
    ("edit lines, CRLF kept", {"e.txt": "one\r\ntwo\r\nthree\r\n"},
     [("edit_file_by_lines", {"path": "e.txt", "start_line": 2, "end_line": 2, "new_content": "TWO\nand more"})]),
    ("move into a folder", {"m.txt": "m", "box": None}, [("rename_or_move", {"source": "m.txt", "destination": "box"})]),
    ("move to a full new path", {"m.txt": "m"}, [("rename_or_move", {"source": "m.txt", "destination": "n/p/m2.txt"})]),
    ("move would replace", {"m.txt": "m", "t.txt": "t"}, [("rename_or_move", {"source": "m.txt", "destination": "t.txt"})]),
    ("extension hint", {"m.txt": "m"}, [("rename_or_move", {"source": "m.txt", "destination": "newname"})]),
    ("same path", {"m.txt": "m"}, [("rename_or_move", {"source": "m.txt", "destination": "m.txt"})]),
    ("folder into itself", {"d/x.txt": "x"}, [("rename_or_move", {"source": "d", "destination": "d/inner/d2"})]),
    ("missing source", {}, [("rename_or_move", {"source": "nope.txt", "destination": "x.txt"})]),
]


@pytest.mark.parametrize("name,layout,calls", CASES, ids=[c[0] for c in CASES])
def test_fake_tools_match_meis_handlers(tmp_path, handlers, name, layout, calls):
    real_root, fake_root = tmp_path / "real", tmp_path / "fake"
    build(real_root, layout)
    build(fake_root, layout)
    for action, params in calls:
        real = run_real(handlers, real_root, action, params)
        fake = run_fake(fake_root, action, params)
        assert fake == real, f"{name}: {action}({params})"
    assert tree(fake_root) == tree(real_root)


def test_fake_tools_ignore_case_like_ntfs(tmp_path):
    root = tmp_path / "fake"
    build(root, {"Desktop/Box": None})
    world = World(os=HOST_OS, case_insensitive=True, home=str(root), virtual={MEI_ROOT: str(root)})
    tools = FakeTools(world)
    r = tools.impl_for("create_file")({"path": MEI_ROOT + "\\desktop\\BOX\\n.txt", "content": "x"}, None)
    assert r.success and (root / "Desktop" / "Box" / "n.txt").read_text() == "x"
    assert sorted(os.listdir(root)) == ["Desktop"], "no second 'desktop' folder"
    again = tools.impl_for("create_folder")({"path": MEI_ROOT + "\\DESKTOP\\box"}, None)
    assert again.success and again.data["already_existed"] is True


def test_copied_tables_match_mei():
    assert SHELL_TOOLS == frozenset(_literal(REPO / "Mei" / "security" / "tool_policy.py", "SHELL_TOOLS"))
    yaml = pytest.importorskip("yaml")
    cfg = yaml.safe_load((REPO / "Mei" / "config" / "guardrails.yaml").read_text(encoding="utf-8"))
    assert tuple(cfg["allowed_write_roots"]) == LIVE_WRITE_ROOTS


def test_executor_refuses_paths_outside_the_sandbox(tmp_path):
    root = tmp_path / "home"
    build(root, {"Desktop": None})
    world = World(os=HOST_OS, case_insensitive=True, home=str(root), proc_cwd=str(tmp_path / "cwd"),
                  virtual={"C:\\Users\\Asus": str(root)})
    ex = FakeExecutor(world)
    r = ex.execute_single_action("create_folder", {"path": "D:\\elsewhere\\x"})
    assert (r.success, r.error_code) == (False, "outside_sandbox") and r.error.startswith("Validation failed")
    assert not (tmp_path / "elsewhere").exists()
    rel = ex.execute_single_action("create_folder", {"path": "Desktop\\made"})
    assert rel.success and rel.data["path"] == "C:\\Users\\Asus\\Desktop\\made" and (root / "Desktop" / "made").is_dir()


def test_a_host_path_outside_the_sandbox_root_is_refused(tmp_path):
    # With no virtual map (the real NTFS self-test) or a POSIX path in mock, to_host
    # returns the path itself: the sandbox root still bounds what a call may touch.
    sb = tmp_path / "sb"
    (sb / "home" / "Desktop").mkdir(parents=True)
    outside = tmp_path / "outside"
    world = World(os=HOST_OS, case_insensitive=True, home=str(sb / "home"), proc_cwd=str(sb / "cwd"),
                  sandbox_root=str(sb), virtual={"Q:\\Mock\\Home": str(sb / "home")})
    r = FakeExecutor(world).execute_single_action("create_folder", {"path": str(outside)})
    assert (r.success, r.error_code) == (False, "outside_sandbox") and not outside.exists()
    inside = FakeExecutor(world).execute_single_action("create_folder", {"path": str(sb / "home" / "Desktop" / "x")})
    assert inside.success and (sb / "home" / "Desktop" / "x").is_dir()
