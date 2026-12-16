"""1a.2b: restricted flags are matched by prefix, not only as whole tokens.

The ruleset is built from the real Mei/config/guardrails.yaml (read without
its signature check; the loader needs `cryptography`, so it is stubbed), so
these cases check the rules Mei actually ships.
"""
import importlib.util
import sys
import types
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def guard(monkeypatch):
    loader = types.ModuleType("Mei.security.loader")
    loader.load_and_verify = lambda: (False, None, "stubbed in tests")
    monkeypatch.setitem(sys.modules, "Mei.security.loader", loader)
    name = "Mei.security.guardrails_manager"
    spec = importlib.util.spec_from_file_location(name, REPO / "Mei" / "security" / "guardrails_manager.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, mod)
    spec.loader.exec_module(mod)
    config = yaml.safe_load((REPO / "Mei" / "config" / "guardrails.yaml").read_text(encoding="utf-8"))
    m = mod.GuardrailsManager.__new__(mod.GuardrailsManager)
    m._ruleset = mod._build_ruleset(config)
    m.mod = mod
    return m


BLOCKED = [
    # whole tokens (blocked before 1a.2b too)
    "python -c print(1)",
    "python3 -m pip install x",
    "node --eval 1",
    "docker run --privileged img",
    # attached values and clustered short options
    "python -cprint(1)",
    'python -Bc "print(1)"',
    "python -mhttp.server",
    "python3 -Im pip install x",
    "node -pe 1",
    "docker run -v/:/h img",
    "docker run -itv/:/h img",
    # --flag=value
    "node --eval=1",
    "node --print=1",
    "git clone --upload-pack=evil x",
    "git --exec=x",
    "docker run --mount=type=bind,src=/,dst=/h img",
    "docker run --privileged=true img",
    # git accepts unambiguous abbreviations of long options
    "git clone --upl=evil x",
    "git clone --upload-pac evil x",
    "git rebase --exe=cmd main",
]

ALLOWED = [
    "python script.py",
    "python -u script.py",
    "python -W ignore script.py",
    "node app.js",
    "node --inspect app.js",
    "git status",
    "git log --oneline",
    "git checkout -- notes.txt",
    'git commit -m "fix the --exec docs"',
    "docker ps",
    "docker run -it -p 8080:80 img",
    "npm install",
]


@pytest.mark.parametrize("command", BLOCKED)
def test_blocked_variants(guard, command):
    ok, reason = guard.validate_command(command)
    assert ok is False, command
    assert "is restricted for" in reason and "(matches '" in reason


@pytest.mark.parametrize("command", ALLOWED)
def test_allowed_commands(guard, command):
    assert guard.validate_command(command) == (True, None)


def test_rules_come_from_the_shipped_yaml(guard):
    flags = guard.rules.restricted_flags
    assert {"-c", "-m"} <= flags["python"] and "--upload-pack" in flags["git"]
    assert "-v" in flags["docker"] and "--eval" in flags["node"]


def test_hit_names_the_matched_flag(guard):
    hit = guard.mod._restricted_flag_hit
    assert hit("-Bc", frozenset({"-c", "-m", "--command"})) == "-c"
    assert hit("--upl=x", frozenset({"--upload-pack", "--exec"})) == "--upload-pack"
    assert hit("--", frozenset({"--upload-pack", "--exec"})) is None
    assert hit("--exec-path=x", frozenset({"--exec"})) is None, "a different, longer option"
    assert hit("-", frozenset({"-c"})) is None
    assert hit("-x", frozenset({"-x1"})) is None and hit("-X1", frozenset({"-x1"})) == "-x1"
    ok, reason = guard.validate_command("python -Bc x")
    assert reason == "'python -Bc x': Flag '-Bc' is restricted for 'python' (matches '-c')"


def test_quotes_and_case_err_on_the_side_of_blocking(guard):
    # Not bypasses today (commands run with shell=False, so a quoted token
    # reaches the program with its quotes, and these options are
    # case-sensitive), but the matcher is deliberately conservative.
    for command in ('python "-c" print(1)', "python -C print(1)", "NODE --EVAL=1"):
        assert guard.validate_command(command)[0] is False, command


def test_chained_segment_is_checked_too(guard):
    # allow_chaining is true in the shipped yaml: each segment is validated.
    assert guard.validate_command("git status && git log --oneline") == (True, None)
    ok, reason = guard.validate_command("git status && python -cprint(1)")
    assert ok is False and "matches '-c'" in reason
