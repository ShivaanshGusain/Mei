"""1a.3: rename_or_move never replaces anything and fails honestly.

Loads the real handler file (Mei/action/handlers/system/fs_manage.py), the real
guardrail bridge (guardrails.py) and the real GuardrailsManager (its signed-yaml
loader stubbed), with temporary write roots, so the source/destination rules
run end to end on real temporary folders on any OS. On Linux os.rename would
replace an existing file; the handler's own check is what is tested here (on
Windows os.rename itself refuses).
"""
import errno
import importlib.util
import os
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SYSTEM = REPO / "Mei" / "action" / "handlers" / "system"


def _pkg(name):
    m = types.ModuleType(name); m.__path__ = []
    return m


def _load(monkeypatch, name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, mod)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def root(tmp_path):
    r = (tmp_path / "root").resolve(); r.mkdir()
    return r


@pytest.fixture
def other_root(tmp_path):
    r = (tmp_path / "other_root").resolve(); r.mkdir()
    return r


@pytest.fixture
def guard(monkeypatch, root, other_root):
    """The real guardrail bridge, backed by a real manager whose write roots are
    `root` and `other_root` (root/protected is a protected path)."""
    for name in ("Mei.action", "Mei.action.handlers", "Mei.action.handlers.system"):
        monkeypatch.setitem(sys.modules, name, _pkg(name))
    ctx = types.ModuleType("Mei.action.context"); ctx.ExecutionContext = object
    monkeypatch.setitem(sys.modules, "Mei.action.context", ctx)
    loader = types.ModuleType("Mei.security.loader")
    loader.load_and_verify = lambda: (False, None, "stubbed in tests")
    monkeypatch.setitem(sys.modules, "Mei.security.loader", loader)
    gm = _load(monkeypatch, "Mei.security.guardrails_manager",
               REPO / "Mei" / "security" / "guardrails_manager.py")
    manager = gm.GuardrailsManager.__new__(gm.GuardrailsManager)
    manager._ruleset = gm.GuardrailRuleset(
        allowed_write_roots=(root, other_root),
        protected_paths=(root / "protected",),
        max_download_size_mb=1,
    )
    monkeypatch.setattr(gm, "_manager", manager)
    return _load(monkeypatch, "Mei.action.handlers.system.guardrails", SYSTEM / "guardrails.py")


@pytest.fixture
def fsm(monkeypatch, guard):
    return _load(monkeypatch, "Mei.action.handlers.system.fs_manage", SYSTEM / "fs_manage.py")


def move(fsm, src, dst):
    """Validate, then execute, the way PlanExecutor.execute_single_action does."""
    params = {"source": str(src), "destination": str(dst)}
    ok, err = fsm.rename_move_validate(params)
    if not ok:
        return types.SimpleNamespace(success=False, error=f"Validation failed: {err}",
                                     error_code=None, data={})
    return fsm.rename_move_execute(params, None)


# ── what still works ─────────────────────────────────────────────────────────

def test_rename_in_the_same_folder(fsm, root):
    (root / "a.txt").write_text("A")
    r = move(fsm, root / "a.txt", root / "b.txt")
    assert r.success and r.data["destination"] == str(root / "b.txt")
    assert (root / "b.txt").read_text() == "A" and not (root / "a.txt").exists()


def test_full_destination_path_creates_missing_folders(fsm, root):
    (root / "report.txt").write_text("R")
    r = move(fsm, root / "report.txt", root / "Archive" / "2026" / "report.txt")
    assert r.success and (root / "Archive" / "2026" / "report.txt").read_text() == "R"


def test_folder_rename(fsm, root):
    (root / "drafts").mkdir(); (root / "drafts" / "x").write_text("x")
    r = move(fsm, root / "drafts", root / "final")
    assert r.success and (root / "final" / "x").read_text() == "x" and not (root / "drafts").exists()


def test_extensionless_names_rename_normally(fsm, root):
    # The ambiguity rule is only for files whose name has an extension.
    (root / "Makefile").write_text("m")
    assert move(fsm, root / "Makefile", root / "GNUmakefile").success
    (root / "notes.txt").write_text("n")
    assert move(fsm, root / "notes.txt", root / "notes.md").success


def test_folder_onto_an_existing_folder_moves_inside(fsm, root):
    (root / "src").mkdir(); (root / "dst").mkdir()
    r = move(fsm, root / "src", root / "dst")
    assert r.success and r.data["destination"] == str(root / "dst" / "src")
    assert (root / "dst" / "src").is_dir() and not (root / "src").exists()


def test_move_between_write_roots(fsm, root, other_root):
    (root / "a.txt").write_text("A")
    r = move(fsm, root / "a.txt", other_root)
    assert r.success and (other_root / "a.txt").read_text() == "A"


def test_cross_device_move_falls_back_to_copy(fsm, root, monkeypatch):
    (root / "a.txt").write_text("A")

    def no_rename(src, dst):
        raise OSError(errno.EXDEV, "Invalid cross-device link")
    monkeypatch.setattr(fsm.os, "rename", no_rename)  # shutil.move then copies + deletes
    r = move(fsm, root / "a.txt", root / "b.txt")
    assert r.success and (root / "b.txt").read_text() == "A" and not (root / "a.txt").exists()


# ── never replace ────────────────────────────────────────────────────────────

def test_second_move_into_a_folder_never_overwrites(fsm, root):
    # T9: two app.log files moved into the same folder. Before 1a.3 the second
    # silently replaced the first.
    for d, text in (("a", "FIRST"), ("b", "SECOND")):
        (root / d).mkdir(); (root / d / "app.log").write_text(text)
    (root / "dest").mkdir()
    r1 = move(fsm, root / "a" / "app.log", root / "dest")
    assert r1.success and r1.data["destination"] == str(root / "dest" / "app.log")
    r2 = move(fsm, root / "b" / "app.log", root / "dest")
    assert not r2.success and r2.error_code == "destination_exists"
    assert (root / "dest" / "app.log").read_text() == "FIRST"
    assert (root / "b" / "app.log").read_text() == "SECOND"
    assert "app (2).log" in r2.error and "'destination'" in r2.error
    assert "delete" not in r2.error.lower(), "the hint must not coach a destructive call"


def test_existing_destination_file_is_not_replaced(fsm, root):
    (root / "a.txt").write_text("A"); (root / "b.txt").write_text("B")
    r = move(fsm, root / "a.txt", root / "b.txt")
    assert not r.success and r.error_code == "destination_exists"
    assert (root / "a.txt").read_text() == "A" and (root / "b.txt").read_text() == "B"


def test_folders_are_never_merged(fsm, root):
    (root / "src").mkdir(); (root / "src" / "new.txt").write_text("n")
    (root / "dst" / "src").mkdir(parents=True)  # empty: os.rename on Linux would replace it
    r = move(fsm, root / "src", root / "dst")
    assert not r.success and r.error_code == "destination_exists"
    assert (root / "src" / "new.txt").exists() and list((root / "dst" / "src").iterdir()) == []


def test_rename_no_replace_helper(fsm, tmp_path):
    a = tmp_path / "a"; b = tmp_path / "b"
    a.write_text("a"); b.write_text("b")
    with pytest.raises(FileExistsError):
        fsm._rename_no_replace(str(a), str(b))
    assert a.read_text() == "a" and b.read_text() == "b"


# ── where things may be moved from ───────────────────────────────────────────

def test_source_outside_the_write_roots_is_refused(fsm, root, tmp_path):
    outside = tmp_path / "outside.txt"; outside.write_text("x")
    r = move(fsm, outside, root / "in.txt")
    assert not r.success and "Source:" in r.error and "outside all allowed write roots" in r.error
    assert outside.read_text() == "x" and not (root / "in.txt").exists()


def test_source_in_a_protected_path_is_refused(fsm, root):
    (root / "protected").mkdir(); (root / "protected" / "f.txt").write_text("p")
    r = move(fsm, root / "protected" / "f.txt", root / "f.txt")
    assert not r.success and "Source:" in r.error and "Protected path" in r.error
    assert (root / "protected" / "f.txt").exists()


def test_a_write_root_itself_is_never_moved(fsm, root, other_root):
    r = move(fsm, other_root, root)  # would otherwise move a whole root inside another
    assert not r.success and r.error_code == "protected_source"
    assert other_root.is_dir() and not (root / other_root.name).exists()
    assert move(fsm, root, root / "x").error_code == "protected_source"


def test_is_write_root(guard, root, other_root):
    assert guard.is_write_root(root) and guard.is_write_root(str(other_root))
    assert guard.is_write_root(root / "sub" / "..")  # resolved before comparing
    assert not guard.is_write_root(root / "sub")
    assert not guard.is_write_root(root.parent)


# ── honest failures instead of surprising results ────────────────────────────

def test_missing_extensionless_destination_is_ambiguous(fsm, root):
    # Before 1a.3 this renamed report.txt to a file called 'Archive'.
    (root / "report.txt").write_text("R")
    r = move(fsm, root / "report.txt", root / "Archive")
    assert not r.success and r.error_code == "destination_ambiguous"
    assert not (root / "Archive").exists() and (root / "report.txt").read_text() == "R"
    assert str(root / "Archive" / "report.txt") in r.error and "Archive.txt" in r.error


def test_same_path_fails(fsm, root):
    (root / "a.txt").write_text("A"); (root / "d").mkdir()
    for src, dst in ((root / "a.txt", root / "a.txt"),   # copied source into destination
                     (root / "a.txt", root),             # into the folder it is already in
                     (root / "d", root / "d")):
        r = move(fsm, src, dst)
        assert not r.success and r.error_code == "same_path", (src, dst)
    assert (root / "a.txt").read_text() == "A" and (root / "d").is_dir()


def test_folder_into_itself_fails(fsm, root):
    (root / "d" / "sub").mkdir(parents=True)
    r = move(fsm, root / "d", root / "d" / "sub")
    assert not r.success and r.error_code == "invalid_destination"
    assert (root / "d" / "sub").is_dir() and not (root / "d" / "sub" / "d").exists()


def test_destination_parent_that_is_a_file_fails(fsm, root):
    (root / "report.txt").write_text("R"); (root / "Archive.txt").write_text("not a folder")
    r = move(fsm, root / "report.txt", root / "Archive.txt" / "report.txt")
    assert not r.success and r.error_code == "invalid_destination"
    assert (root / "report.txt").read_text() == "R"
    assert (root / "Archive.txt").read_text() == "not a folder"


def test_permission_error_is_reported(fsm, root, monkeypatch):
    (root / "a.txt").write_text("A")

    def locked(src, dst):
        raise PermissionError(errno.EACCES, "Access is denied")
    monkeypatch.setattr(fsm.os, "rename", locked)
    r = move(fsm, root / "a.txt", root / "b.txt")
    assert not r.success and r.error_code == "permission_denied" and "open in another program" in r.error
    assert (root / "a.txt").read_text() == "A" and not (root / "b.txt").exists()


# ── the step checker still reads the move result ─────────────────────────────

@pytest.fixture
def evaluator(monkeypatch):
    monkeypatch.setitem(sys.modules, "Mei.cognition.planning", _pkg("Mei.cognition.planning"))
    return _load(monkeypatch, "Mei.cognition.planning.evaluator",
                 REPO / "Mei" / "cognition" / "planning" / "evaluator.py")


def test_evaluator_on_move_results(fsm, evaluator, root):
    (root / "a.txt").write_text("A"); (root / "d").mkdir()
    step = types.SimpleNamespace(domain="file", target=None, parameters={})
    r = move(fsm, root / "a.txt", root / "d")
    assert evaluator.verify_step(step, r, None, action="rename_or_move") == (True, "Success")
    r2 = move(fsm, root / "d" / "a.txt", root / "d")
    assert evaluator.verify_step(step, r2, None, action="rename_or_move")[0] is False
