"""1a.2: the harness records MEI_ENABLE_SHELL, and the retrieval probe expects
a switched-off tool to be absent from the menu rather than present."""
import json
import sys

from harness import run as run_mod
from harness.probe_retrieval import CASES, menu_passes, switched_off
from harness.supervisor import TaskResult

NPM_MENU_ON = ["run_shell_command", "start_background_process", "get_cwd", "list_files", "wait"]
NPM_MENU_OFF = ["get_cwd", "change_directory", "list_files", "open_folder", "delete_path"]


def test_probe_npm_control_expects_the_shell_absent_when_off(monkeypatch):
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)
    want = ["run_shell_command"]
    assert switched_off(want) == ["run_shell_command"]
    assert menu_passes(NPM_MENU_OFF, want) is True
    assert menu_passes(NPM_MENU_ON, want) is False


def test_probe_npm_control_expects_the_shell_present_when_on(monkeypatch):
    monkeypatch.setenv("MEI_ENABLE_SHELL", "1")
    want = ["run_shell_command"]
    assert switched_off(want) == []
    assert menu_passes(NPM_MENU_ON, want) is True
    assert menu_passes(NPM_MENU_OFF, want) is False


def test_probe_other_cases_keep_the_membership_rule(monkeypatch):
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)
    assert menu_passes(["get_cwd", "list_files"], ["get_cwd"]) is True
    assert menu_passes(["list_files"], ["change_directory", "open_folder"]) is False
    # Only the npm control names a gated tool, so no other case changes meaning.
    assert [c[1] for c in CASES if switched_off(c[3])] == ["Run npm install in the project folder"]


def _run_main(monkeypatch, tmp_path):
    result = TaskResult(name="fake", execution_status="completed", task_verdict="pass",
                        self_report="success", classification="true_success")
    monkeypatch.setattr(run_mod, "TASKS", {"fake": lambda run_dir, **kw: run_dir})
    monkeypatch.setattr(run_mod, "run_task", lambda spec: result)
    monkeypatch.setattr(sys, "argv", ["harness.run", "--task", "fake", "--out", str(tmp_path)])
    run_mod.main()
    (summary,) = tmp_path.glob("*_fake_summary.json")
    return json.loads(summary.read_text(encoding="utf-8"))


def test_summary_records_shell_off(monkeypatch, tmp_path):
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)
    assert _run_main(monkeypatch, tmp_path)["shell_enabled"] is False


def test_summary_records_shell_on(monkeypatch, tmp_path):
    monkeypatch.setenv("MEI_ENABLE_SHELL", "1")
    assert _run_main(monkeypatch, tmp_path)["shell_enabled"] is True
