"""1a.2: the planner's menu never offers a tool switched off by policy (the
shell tools unless MEI_ENABLE_SHELL=1), not even as the system anchor.

Runs on any OS: prompt_builder is loaded from its file with stand-in packages
(as in tests/test_create_split.py); the retrieval code is the real code.
"""
import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("numpy")  # prompt_builder imports it

REPO = Path(__file__).resolve().parent.parent
SHELL = {"run_shell_command", "start_background_process", "get_process_logs", "kill_process"}
SCORES = {"run_shell_command": .95, "start_background_process": .9, "get_process_logs": .85,
          "kill_process": .8, "get_cwd": .7, "change_directory": .6, "list_files": .5,
          "open_folder": .4, "create_folder": .35, "create_file": .3, "wait": .1}


def _pkg(name):
    m = types.ModuleType(name)
    m.__path__ = []
    return m


def _mod(name, **attrs):
    m = types.ModuleType(name)
    m.__dict__.update(attrs)
    return m


@pytest.fixture
def pb(monkeypatch, tmp_path):
    guard = SimpleNamespace(rules=SimpleNamespace(allowed_write_roots=[tmp_path]))
    stubs = {
        "Mei.cognition.planning": _pkg("Mei.cognition.planning"),
        "Mei.action": _pkg("Mei.action"),
        "Mei.action.context": _mod("Mei.action.context", ExecutionContext=object),
        "Mei.memory.graph.preference": _mod("Mei.memory.graph.preference", get_preferences_for_prompt=lambda: ""),
        "Mei.security.guardrails_manager": _mod("Mei.security.guardrails_manager", get_guardrails=lambda: guard),
    }
    for key, value in stubs.items():
        monkeypatch.setitem(sys.modules, key, value)
    name = "Mei.cognition.planning.prompt_builder"
    spec = importlib.util.spec_from_file_location(name, REPO / "Mei" / "cognition" / "planning" / "prompt_builder.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, mod)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def ranked(pb, monkeypatch):
    monkeypatch.setattr(pb, "_embed_tools", lambda: None)
    monkeypatch.setattr(pb, "_tool_embeddings", {"stand-in": [1.0]})
    monkeypatch.setattr(pb, "retrieval_scores", lambda desc, use_examples=True: dict(SCORES))
    return pb


@pytest.fixture
def unembedded(pb, monkeypatch):
    monkeypatch.setattr(pb, "_embed_tools", lambda: None)
    monkeypatch.setattr(pb, "_tool_embeddings", {})
    return pb


def test_system_step_menu_has_no_shell_when_off(ranked, monkeypatch):
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)
    menu = ranked._retrieve_tools("Run npm install in the project folder", "system")
    assert not SHELL & set(menu)
    assert menu == ["get_cwd", "change_directory", "list_files", "open_folder", "create_folder"]


def test_shell_never_on_any_domain_menu_when_off(ranked, monkeypatch):
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)
    for domain in ("system", "file", "app", "window", "web", "input", "utility", "nonexistent"):
        menu = ranked._retrieve_tools("Run npm install", domain)
        assert not SHELL & set(menu), domain
        assert len(menu) == 5, domain


def test_system_step_menu_when_enabled_is_unchanged(ranked, monkeypatch):
    monkeypatch.setenv("MEI_ENABLE_SHELL", "1")
    menu = ranked._retrieve_tools("Run npm install in the project folder", "system")
    assert menu == ["run_shell_command", "start_background_process", "get_process_logs", "kill_process", "get_cwd"]


def test_other_domain_anchors_unaffected_when_off(ranked, monkeypatch):
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)
    assert ranked._retrieve_tools("Open Notepad", "app")[0] == "launch_app"
    assert ranked._retrieve_tools("Create a new folder named x", "file", top_k=3) == [
        "create_folder", "get_cwd", "change_directory"]


def test_fallback_menu_when_embeddings_missing(unembedded, monkeypatch):
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)
    assert unembedded._retrieve_tools("Run npm install", "system") == ["wait"]
    assert unembedded._retrieve_tools("Create a new file named x.txt", "file") == ["create_file", "create_folder"]
    monkeypatch.setenv("MEI_ENABLE_SHELL", "1")
    assert unembedded._retrieve_tools("Run npm install", "system") == ["run_shell_command"]


def test_domain_anchor_filters_names_and_groups(pb, monkeypatch):
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)
    assert pb._domain_anchor("system") is None
    assert pb._domain_anchor("app") == "launch_app"
    assert pb._domain_anchor("file") == ("create_folder", "create_file")
    assert pb._domain_anchor("nonexistent") is None
    monkeypatch.setitem(pb.DOMAIN_ANCHOR, "mixed", ("kill_process", "wait"))
    assert pb._domain_anchor("mixed") == ("wait",)
    monkeypatch.setitem(pb.DOMAIN_ANCHOR, "all_off", ("kill_process", "get_process_logs"))
    assert pb._domain_anchor("all_off") is None
    monkeypatch.setenv("MEI_ENABLE_SHELL", "1")
    assert pb._domain_anchor("system") == "run_shell_command"
    assert pb._domain_anchor("all_off") == ("kill_process", "get_process_logs")


def test_catalog_text_is_untouched_by_the_flag(pb):
    # The tools stay described; only menus and the executor apply the policy,
    # so MEI_ENABLE_SHELL=1 restores today's prompts exactly.
    for name in SHELL:
        assert name in pb.TOOL_REGISTRY and name in pb.TOOL_DETAIL
    assert pb.DOMAIN_ANCHOR["system"] == "run_shell_command"
