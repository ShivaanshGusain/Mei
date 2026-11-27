"""Tests for Phase 0.5: tool verifiers wired into execution, and the step
checker's delete/move rules. Runs on any OS (no Windows modules needed)."""
import importlib.util
import sys
import types
from pathlib import Path

import pytest

# Load the module from its file: importing the Mei.action package would pull in
# the Windows-only executor. verification.py itself imports nothing from Mei.
_spec = importlib.util.spec_from_file_location(
    "mei_action_verification", Path(__file__).resolve().parent.parent / "Mei" / "action" / "verification.py")
_verification = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_verification)
BLOCKING_CONFIDENCE = _verification.BLOCKING_CONFIDENCE
apply_tool_verification = _verification.apply_tool_verification
page_loaded, same_site = _verification.page_loaded, _verification.same_site
from Mei.core.config import ActionResult, VerifyResult


def ok(**data):
    return ActionResult(success=True, data=dict(data), method_used="test")


def verifier(verified, confidence, reason="r"):
    return lambda params, context, result: VerifyResult(verified=verified, confidence=confidence, reason=reason)


# ── the blocking policy ──────────────────────────────────────────────────────

def test_confident_negative_fails_the_step():
    r = apply_tool_verification(verifier(False, 0.9, "Window is not minimized"), {}, None, ok(hwnd=1))
    assert r.success is False and r.error_code == "verify_failed"
    assert "Window is not minimized" in r.error
    assert r.data["verification"]["verified"] is False


def test_threshold_is_inclusive():
    assert apply_tool_verification(verifier(False, BLOCKING_CONFIDENCE), {}, None, ok()).success is False


def test_weak_negative_is_recorded_but_does_not_block():
    r = apply_tool_verification(verifier(False, 0.6, "process running, no window"), {}, None, ok())
    assert r.success is True
    assert r.data["verification"] == {"verified": False, "confidence": 0.6, "reason": "process running, no window"}


def test_positive_is_recorded():
    r = apply_tool_verification(verifier(True, 0.95), {}, None, ok())
    assert r.success is True and r.data["verification"]["verified"] is True


def test_a_crashing_verifier_never_fails_a_working_step():
    def boom(params, context, result):
        raise RuntimeError("win32 error")
    r = apply_tool_verification(boom, {}, None, ok())
    assert r.success is True
    assert r.data["verification"]["verified"] is None and "win32 error" in r.data["verification"]["reason"]


def test_failed_results_and_missing_verifiers_are_untouched():
    failed = ActionResult(success=False, error="boom")
    called = []
    assert apply_tool_verification(lambda *a: called.append(1), {}, None, failed) is failed and not called
    r = ok(x=1)
    assert apply_tool_verification(None, {}, None, r).data == {"x": 1}


def test_switch_off_with_env(monkeypatch):
    monkeypatch.setenv("MEI_TOOL_VERIFY", "0")
    assert apply_tool_verification(verifier(False, 0.99), {}, None, ok()).success is True


def test_result_without_data_dict():
    r = ActionResult(success=True, data=None)
    assert apply_tool_verification(verifier(True, 0.9), {}, None, r).data["verification"]["verified"] is True


# ── the web check ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("final,target,expected", [
    ("https://www.youtube.com/results?search_query=lofi", "youtube.com", True),
    ("https://m.youtube.com/watch?v=1", "https://www.youtube.com", True),
    ("https://github.com/", "github.com", True),
    ("https://accounts.google.com/signin", "gmail.com", False),      # a redirect: unverified, not blocking
    ("https://www.google.co.in/", "google.com", False),
    ("https://evil-github.com/", "github.com", False),
    ("", "github.com", False),
])
def test_same_site(final, target, expected):
    assert same_site(final, target) is expected


def test_page_loaded():
    assert page_loaded("https://x.org") and not page_loaded("") and not page_loaded("about:blank") and not page_loaded(None)


# ── the step checker's file rules (evaluator.verify_step) ────────────────────

@pytest.fixture
def evaluator(monkeypatch):
    def pkg(name):
        m = types.ModuleType(name); m.__path__ = []
        return m
    for name in ("Mei.action", "Mei.cognition.planning"):
        monkeypatch.setitem(sys.modules, name, pkg(name))
    ctx = types.ModuleType("Mei.action.context"); ctx.ExecutionContext = object
    monkeypatch.setitem(sys.modules, "Mei.action.context", ctx)
    path = Path(__file__).resolve().parent.parent / "Mei" / "cognition" / "planning" / "evaluator.py"
    spec = importlib.util.spec_from_file_location("Mei.cognition.planning.evaluator", path)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    return mod


def step(**kw):
    s = types.SimpleNamespace(domain="file", target=None, parameters={})
    s.__dict__.update(kw)
    return s


def test_successful_delete_passes_when_the_path_is_gone(evaluator, tmp_path):
    gone = tmp_path / "old_logs"
    ok_, why = evaluator.verify_step(step(), ok(path=str(gone), type="directory", method="recycle_bin"), None)
    assert ok_ is True, why


def test_delete_fails_if_the_path_still_exists(evaluator, tmp_path):
    still = tmp_path / "keep.txt"; still.write_text("x", encoding="utf-8")
    ok_, why = evaluator.verify_step(step(), ok(path=str(still), type="file", method="recycle_bin"), None)
    assert ok_ is False and "still exists" in why


def test_move_checks_the_destination(evaluator, tmp_path):
    dest = tmp_path / "moved.txt"
    assert evaluator.verify_step(step(), ok(source=str(tmp_path / "a.txt"), destination=str(dest)), None)[0] is False
    dest.write_text("x", encoding="utf-8")
    assert evaluator.verify_step(step(), ok(source=str(tmp_path / "a.txt"), destination=str(dest)), None)[0] is True


def test_create_still_checks_the_path(evaluator, tmp_path):
    made = tmp_path / "made"; made.mkdir()
    assert evaluator.verify_step(step(), ok(path=str(made), type="directory"), None)[0] is True
    assert evaluator.verify_step(step(), ok(path=str(tmp_path / "missing"), type="file"), None)[0] is False


@pytest.mark.parametrize("url", ["chrome://newtab/", "edge://newtab", "chrome-error://chromewebdata/", "about:newtab", "brave://newtab"])
def test_new_tab_and_error_pages_are_not_loaded_pages(url):
    assert page_loaded(url) is False


def test_get_window_by_pid_enumerates_at_method_level():
    """Regression: the EnumWindows call and return used to be indented inside
    the enum callback, so get_window_by_pid always returned None."""
    import ast
    src = (Path(__file__).resolve().parent.parent / "Mei" / "perception" / "System" / "windows.py").read_text(encoding="utf-8")
    method = next(n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.FunctionDef) and n.name == "get_window_by_pid")
    top_level = [ast.unparse(stmt) for stmt in method.body]
    assert any("EnumWindows" in s for s in top_level), "EnumWindows must run in the method, not in the callback"
    assert isinstance(method.body[-1], ast.Return)
