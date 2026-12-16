"""1a.2: shell and background-process tools are off unless MEI_ENABLE_SHELL=1.

Mei/security/tool_policy.py is pure, so this runs on any OS.
"""
import re
from pathlib import Path

import pytest

from Mei.security import tool_policy as tp

REPO = Path(__file__).resolve().parent.parent
FOUR = {"run_shell_command", "start_background_process", "get_process_logs", "kill_process"}


def test_the_four_shell_tools_are_gated():
    assert tp.SHELL_TOOLS == FOUR


def test_shell_tools_off_by_default(monkeypatch):
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)
    assert not tp.shell_enabled()
    assert tp.disabled_tools() == FOUR
    for name in FOUR:
        assert not tp.is_tool_enabled(name)
        msg = tp.tool_disabled_message(name)
        assert msg and name in msg and "MEI_ENABLE_SHELL=1" in msg
    assert tp.is_tool_enabled("list_files") and tp.tool_disabled_message("list_files") is None


def test_enable_with_exact_one(monkeypatch):
    for value in ("1", " 1 "):
        monkeypatch.setenv("MEI_ENABLE_SHELL", value)
        assert tp.shell_enabled() and tp.disabled_tools() == frozenset()
        for name in FOUR:
            assert tp.is_tool_enabled(name) and tp.tool_disabled_message(name) is None


@pytest.mark.parametrize("value", ["true", "0", "", "yes", "on", "01", "TRUE"])
def test_other_values_keep_it_off(monkeypatch, value):
    monkeypatch.setenv("MEI_ENABLE_SHELL", value)
    assert not tp.shell_enabled()
    assert all(not tp.is_tool_enabled(n) for n in FOUR)


def test_flag_is_read_on_every_call(monkeypatch):
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)
    assert not tp.is_tool_enabled("run_shell_command")
    monkeypatch.setenv("MEI_ENABLE_SHELL", "1")
    assert tp.is_tool_enabled("run_shell_command")
    monkeypatch.delenv("MEI_ENABLE_SHELL")
    assert not tp.is_tool_enabled("run_shell_command")


def test_gated_names_are_real_tools():
    # Text search, so a typo in SHELL_TOOLS fails here without importing the
    # Windows-only handler package.
    handlers = (REPO / "Mei" / "action" / "handlers" / "system" / "__init__.py").read_text(encoding="utf-8")
    catalog = (REPO / "Mei" / "cognition" / "planning" / "prompt_builder.py").read_text(encoding="utf-8")
    for name in FOUR:
        assert re.search(rf'name="{name}"', handlers), name
        assert f'"{name}":' in catalog, name


def test_shell_step_refusal_when_off(monkeypatch):
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)
    msg = tp.shell_step_refusal("system", {"command": "npm install", "cwd": "C:/proj"})
    assert msg and "'npm install'" in msg and "run_shell_command" in msg and "MEI_ENABLE_SHELL=1" in msg
    assert "'git status'" in tp.shell_step_refusal("system", {"command": ["git", "status"]})


@pytest.mark.parametrize("domain, params", [
    ("system", {}),                                 # get_cwd / get_system_info steps
    ("system", {"direction": "down"}),              # fast path 'scroll down'
    ("system", {"command": "  "}),
    ("system", {"command": None}),
    ("system", {"command": []}),
    ("system", None),
    ("system", ["npm install"]),
    ("input", {"command": "npm install"}),          # typing into a terminal is not a shell call
    ("file", {"command": "npm install"}),
])
def test_shell_step_refusal_leaves_other_steps_alone(monkeypatch, domain, params):
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)
    assert tp.shell_step_refusal(domain, params) is None


def test_shell_step_refusal_never_when_on(monkeypatch):
    monkeypatch.setenv("MEI_ENABLE_SHELL", "1")
    assert tp.shell_step_refusal("system", {"command": "npm install"}) is None
