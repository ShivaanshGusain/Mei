"""Tests for a truthful create_file_or_folder (Phase 0.4) and its split into
create_folder / create_file (1a.8).

Loads the real handler file (Mei/action/handlers/system/fs_write.py) with
stand-ins for its two Windows-heavy imports (ExecutionContext, the guardrail
path check), so the handler logic runs on real temporary folders on any OS.
Guardrails themselves are tested elsewhere.
"""
import importlib.util
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
FS_WRITE = REPO / "Mei" / "action" / "handlers" / "system" / "fs_write.py"


@pytest.fixture
def fs_write(monkeypatch):
    def pkg(name):
        m = types.ModuleType(name); m.__path__ = []
        return m
    for name in ("Mei.action", "Mei.action.handlers", "Mei.action.handlers.system"):
        monkeypatch.setitem(sys.modules, name, pkg(name))
    ctx = types.ModuleType("Mei.action.context"); ctx.ExecutionContext = object
    guard = types.ModuleType("Mei.action.handlers.system.guardrails")
    guard.validate_path_safe = lambda p, must_exist=False, allow_write=False: (True, None, Path(p))
    monkeypatch.setitem(sys.modules, "Mei.action.context", ctx)
    monkeypatch.setitem(sys.modules, "Mei.action.handlers.system.guardrails", guard)
    spec = importlib.util.spec_from_file_location("Mei.action.handlers.system.fs_write", FS_WRITE)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    return mod


def create(fs_write, path, **params):
    return fs_write.create_execute({"path": str(path), **params}, context=None)


def test_new_folder(fs_write, tmp_path):
    r = create(fs_write, tmp_path / "new", is_dir=True)
    assert r.success and (tmp_path / "new").is_dir()
    assert r.data["already_existed"] is False, "was always True before the fix"


def test_existing_folder_is_idempotent_and_says_so(fs_write, tmp_path):
    (tmp_path / "d").mkdir()
    r = create(fs_write, tmp_path / "d", is_dir=True)
    assert r.success and r.data["already_existed"] is True


def test_file_request_on_existing_folder_fails(fs_write, tmp_path):
    # The navigate-step misuse: create_file_or_folder(<Desktop>, is_dir=false)
    r = create(fs_write, tmp_path, is_dir=False)
    assert not r.success and r.error_code == "exists_as_folder"


def test_folder_request_on_existing_file_fails(fs_write, tmp_path):
    f = tmp_path / "notes"; f.write_text("x", encoding="utf-8")
    r = create(fs_write, f, is_dir=True)
    assert not r.success and r.error_code == "exists_as_file"
    assert f.is_file(), "the existing file must be untouched"


def test_new_file_with_content(fs_write, tmp_path):
    r = create(fs_write, tmp_path / "a.txt", is_dir=False, content="hello")
    assert r.success and (tmp_path / "a.txt").read_text(encoding="utf-8") == "hello"
    assert r.data["already_existed"] is False


def test_existing_file_with_requested_content_fails_and_is_untouched(fs_write, tmp_path):
    f = tmp_path / "a.txt"; f.write_text("old", encoding="utf-8")
    r = create(fs_write, f, is_dir=False, content="new")
    assert not r.success and r.error_code == "exists_not_written" and "write_to_file" in r.error
    assert f.read_text(encoding="utf-8") == "old"


def test_existing_file_without_content_is_idempotent(fs_write, tmp_path):
    f = tmp_path / "a.txt"; f.write_text("old", encoding="utf-8")
    r = create(fs_write, f, is_dir=False)
    assert r.success and r.data["already_existed"] is True
    assert f.read_text(encoding="utf-8") == "old"


@pytest.mark.parametrize("flag,expect_dir", [("false", False), ("False", False), ("0", False), ("true", True), (True, True), (False, False)])
def test_string_is_dir_values(fs_write, tmp_path, flag, expect_dir):
    target = tmp_path / f"t_{flag}"
    r = create(fs_write, target, is_dir=flag)
    assert r.success and target.is_dir() == expect_dir and target.exists()


def test_context_resets_only_per_command_state(monkeypatch):
    """ExecutionContext.reset_command_state clears one command's progress and
    keeps session state (loaded with a stand-in for the Windows window manager)."""
    def pkg(name):
        m = types.ModuleType(name); m.__path__ = []
        return m
    for name in ("Mei.action", "Mei.perception", "Mei.perception.System"):
        monkeypatch.setitem(sys.modules, name, pkg(name))
    win = types.ModuleType("Mei.perception.System.windows"); win.get_window_manager = lambda: None
    monkeypatch.setitem(sys.modules, "Mei.perception.System.windows", win)
    spec = importlib.util.spec_from_file_location("Mei.action.context", REPO / "Mei" / "action" / "context.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    ctx = mod.ExecutionContext()
    for key, value in {"matched_goal_id": "g1", "last_step_error": "boom", "heal_context": {"x": 1},
                       "completed_steps": ["a"], "cwd": "C:/Users/Asus/Desktop", "current_url": "https://x.org",
                       "last_observation": "obs"}.items():
        ctx.set_variable(key, value)
    ctx.reset_command_state()
    for key in ("matched_goal_id", "last_step_error", "heal_context", "completed_steps"):
        assert ctx.get_variable(key) is None
    assert ctx.get_variable("cwd") == "C:/Users/Asus/Desktop" and ctx.get_variable("current_url") == "https://x.org"
    assert ctx.get_variable("last_observation") == "obs"


def test_existing_file_with_identical_content_is_success(fs_write, tmp_path):
    f = tmp_path / "a.txt"; f.write_text("hello", encoding="utf-8")
    r = create(fs_write, f, is_dir=False, content="hello")
    assert r.success and r.data["already_existed"] is True


def test_hint_names_the_write_mode(fs_write, tmp_path):
    f = tmp_path / "a.txt"; f.write_text("old", encoding="utf-8")
    r = create(fs_write, f, is_dir=False, content="new")
    assert 'mode="overwrite"' in r.error and 'mode="append"' in r.error


def test_none_content_creates_an_empty_file(fs_write, tmp_path):
    r = create(fs_write, tmp_path / "n.txt", is_dir=False, content=None)
    assert r.success and (tmp_path / "n.txt").read_text(encoding="utf-8") == ""


# ── 1a.8: create_folder / create_file ────────────────────────────────────────

def test_create_folder_and_create_file_tools(fs_write, tmp_path):
    r = fs_write.create_folder_execute({"path": str(tmp_path / "d")}, None)
    assert r.success and (tmp_path / "d").is_dir() and r.data["already_existed"] is False
    r = fs_write.create_file_execute({"path": str(tmp_path / "f.txt"), "content": "hi"}, None)
    assert r.success and (tmp_path / "f.txt").read_text(encoding="utf-8") == "hi"
    # No is_dir argument needed: a bare create_file makes an empty file.
    r = fs_write.create_file_execute({"path": str(tmp_path / "e.txt")}, None)
    assert r.success and (tmp_path / "e.txt").is_file()


def test_split_tools_keep_the_truthful_conflict_checks(fs_write, tmp_path):
    f = tmp_path / "notes"; f.write_text("x", encoding="utf-8")
    r = fs_write.create_folder_execute({"path": str(f)}, None)
    assert not r.success and r.error_code == "exists_as_file"
    assert f.is_file() and f.read_text(encoding="utf-8") == "x", "the existing file must be untouched"
    r = fs_write.create_file_execute({"path": str(tmp_path)}, None)
    assert not r.success and r.error_code == "exists_as_folder"


def test_split_tools_ignore_a_stray_is_dir_at_execution(fs_write, tmp_path):
    # Validation refuses a contradicting is_dir; if it ever got through, the
    # tool name still decides the type.
    r = fs_write.create_folder_execute({"path": str(tmp_path / "d2"), "is_dir": False}, None)
    assert r.success and (tmp_path / "d2").is_dir()
    r = fs_write.create_file_execute({"path": str(tmp_path / "f2"), "is_dir": True}, None)
    assert r.success and (tmp_path / "f2").is_file()


def test_contradicting_arguments_are_rejected_with_a_hint(fs_write, tmp_path):
    p = str(tmp_path / "x")
    ok, msg = fs_write.create_folder_validate({"path": p, "is_dir": False})
    assert ok is False and "create_file" in msg
    ok, msg = fs_write.create_folder_validate({"path": p, "is_dir": "false"})
    assert ok is False and "create_file" in msg
    ok, msg = fs_write.create_folder_validate({"path": p, "content": "x"})
    assert ok is False and "create_file" in msg and "content" in msg
    ok, msg = fs_write.create_file_validate({"path": p, "is_dir": "true"})
    assert ok is False and "create_folder" in msg
    assert fs_write.create_file_validate({"path": p}) == (True, None)
    assert fs_write.create_file_validate({"path": p, "is_dir": False}) == (True, None)
    assert fs_write.create_folder_validate({"path": p}) == (True, None)
    assert fs_write.create_folder_validate({"path": p, "is_dir": True, "content": ""}) == (True, None)
    assert fs_write.create_folder_validate({})[0] is False, "a missing path still fails"


def test_new_schemas_have_no_is_dir(fs_write):
    from Mei.cognition.llm.tool_schema import tool_parameters_schema
    folder = tool_parameters_schema("create_folder", fs_write.CREATE_FOLDER_SCHEMA)
    assert folder["properties"] == {"path": {"type": "string"}}
    assert folder["required"] == ["path"] and folder["additionalProperties"] is False
    file_ = tool_parameters_schema("create_file", fs_write.CREATE_FILE_SCHEMA)
    assert set(file_["properties"]) == {"path", "content"} and file_["required"] == ["path"]
    assert "is_dir" not in folder["properties"] and "is_dir" not in file_["properties"]
