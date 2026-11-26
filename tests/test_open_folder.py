"""Tests for the open_folder tool (Mei/action/handlers/system/state.py).

Windows only (the handler package imports win32gui). os.startfile is replaced
by a recorder, so no Explorer window opens during the test.
"""
import os

import pytest

pytest.importorskip("win32gui")

from Mei.action.context import ExecutionContext  # noqa: E402
from Mei.action.handlers.system import state  # noqa: E402


@pytest.fixture
def opened(monkeypatch):
    calls = []
    monkeypatch.setattr(state.os, "startfile", lambda p: calls.append(p), raising=False)
    return calls


def test_opens_folder_and_sets_working_folder(tmp_path, opened):
    ctx = ExecutionContext()
    r = state.open_folder_execute({"path": str(tmp_path)}, ctx)
    assert r.success, r.error
    assert opened == [str(tmp_path.resolve())]
    assert ctx.get_variable("cwd") == str(tmp_path.resolve())
    assert r.data["path"] == str(tmp_path.resolve()) and r.data["opened_in_explorer"] is True


def test_refuses_a_file_and_never_opens_it(tmp_path, opened):
    f = tmp_path / "run_me.bat"
    f.write_text("echo hi", encoding="utf-8")
    ctx = ExecutionContext()
    r = state.open_folder_execute({"path": str(f)}, ctx)
    assert not r.success and r.error_code == "not_a_directory"
    assert opened == [], "a file must never reach os.startfile (it would run it)"
    assert ctx.get_variable("cwd") is None


def test_missing_folder_fails_without_side_effects(tmp_path, opened):
    ctx = ExecutionContext()
    r = state.open_folder_execute({"path": str(tmp_path / "nope")}, ctx)
    assert not r.success
    assert opened == [] and ctx.get_variable("cwd") is None


def test_explorer_failure_leaves_working_folder_unchanged(tmp_path, monkeypatch):
    def boom(p):
        raise OSError("explorer unavailable")
    monkeypatch.setattr(state.os, "startfile", boom, raising=False)
    ctx = ExecutionContext()
    r = state.open_folder_execute({"path": str(tmp_path)}, ctx)
    assert not r.success and ctx.get_variable("cwd") is None


def test_validate_matches_change_directory(tmp_path):
    assert state.open_folder_validate({"path": str(tmp_path)}) == (True, None)
    assert state.open_folder_validate({})[0] is False
