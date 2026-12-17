"""1a.5: destructive tool calls run only after the user allowed that exact call.

The gate (Mei/security/permission.py) runs inside PlanExecutor.execute_single_action
after path resolution and validation, and before the tool. The model's own
"confirm" is gone from delete_path's schema, validator and prompt, and is
dropped wherever stored parameters are read.

Runs on any OS: Mei/action/executor.py is loaded from its file with stand-in
modules for its Windows-only imports (as in tests/test_executor_tool_gate.py);
the executor, toolspec, verification and permission code is the real code.
The TUI dialog itself needs Textual (tests/test_action_confirm_screen.py);
here its thread handshake (BlockingConfirmer) is tested without it.
"""
import importlib.util
import json
import os
import sys
import threading
import types
from pathlib import Path

import pytest

from Mei.core.config import ActionResult
from Mei.core.events import Event, EventType, get_event_bus
from Mei.security import permission as perm

REPO = Path(__file__).resolve().parent.parent


def _pkg(name, path=None):
    m = types.ModuleType(name)
    m.__path__ = [str(path)] if path else []
    return m


def _mod(name, **attrs):
    m = types.ModuleType(name)
    m.__dict__.update(attrs)
    return m


def _load(monkeypatch, name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, mod)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def nobody_to_ask(monkeypatch):
    """Every test starts with no confirmer and the default timeout; both are restored."""
    monkeypatch.setattr(perm, "_confirmer", None)
    monkeypatch.delenv("MEI_CONFIRM_TIMEOUT_S", raising=False)
    monkeypatch.delenv("MEI_ENABLE_SHELL", raising=False)


class Ctx:
    """Stand-in for ExecutionContext (the real one imports win32)."""
    def __init__(self, cwd=None):
        self.vars = {"cwd": cwd} if cwd else {}

    @classmethod
    def empty(cls):
        return cls()

    def get_variable(self, key, default=None):
        return self.vars.get(key, default)


@pytest.fixture
def executor_mod(monkeypatch):
    monkeypatch.setitem(sys.modules, "Mei.action", _pkg("Mei.action", REPO / "Mei" / "action"))
    monkeypatch.setitem(sys.modules, "Mei.action.context", _mod("Mei.action.context", ExecutionContext=Ctx))
    monkeypatch.setitem(sys.modules, "Mei.action.handlers",
                        _mod("Mei.action.handlers", register_all_tools=lambda ex: None))
    monkeypatch.setitem(sys.modules, "Mei.action.debug", _pkg("Mei.action.debug"))
    monkeypatch.setitem(sys.modules, "Mei.action.debug.logger",
                        _mod("Mei.action.debug.logger", get_execution_logger=lambda: None))
    monkeypatch.setitem(sys.modules, "Mei.cognition.observation",
                        _mod("Mei.cognition.observation", get_observation_builder=lambda: None))
    for name in ("Mei.action.toolspec", "Mei.action.verification"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    return _load(monkeypatch, "Mei.action.executor", REPO / "Mei" / "action" / "executor.py")


@pytest.fixture
def ex(executor_mod):
    inst = executor_mod.PlanExecutor.__new__(executor_mod.PlanExecutor)
    inst._tools = {}
    inst.ran = []
    return inst


def tool(ex, name, validate=None):
    """Register a recorder: what reaches the impl is what would have happened."""
    def impl(params, context):
        ex.ran.append((name, dict(params)))
        return ActionResult(success=True, data={"ran": name}, method_used="test")
    ex.register(name, impl, "system", schema={}, validate_fn=validate)


class Fake:
    """A confirmer that records each request and answers from `answer`."""
    def __init__(self, answer):
        self.answer, self.requests = answer, []

    def __call__(self, request):
        self.requests.append(request)
        return self.answer(request) if callable(self.answer) else self.answer


@pytest.fixture
def victim(tmp_path):
    f = tmp_path / "old.txt"
    f.write_text("keep me", encoding="utf-8")
    return f


# ── the executor is the choke point ──────────────────────────────────────────

def test_denied_delete_never_reaches_the_impl(ex, victim):
    tool(ex, "delete_path")
    fake = Fake(perm.DENIED)
    perm.set_confirmer(fake)
    r = ex.execute_single_action("delete_path", {"path": str(victim)}, Ctx())
    assert r.success is False and r.error_code == "confirmation_denied"
    assert r.method_used == "permission_gate" and "you declined" in r.error
    assert ex.ran == [] and victim.exists()
    assert len(fake.requests) == 1 and fake.requests[0].summary == (
        f"Delete the file {victim.resolve()} (it goes to the Recycle Bin)")


def test_no_confirmer_means_honest_needs_confirmation(ex, victim):
    # The headless and harness default: nobody can be asked, so nothing runs.
    tool(ex, "delete_path")
    r = ex.execute_single_action("delete_path", {"path": str(victim)}, Ctx())
    assert r.success is False and r.error_code == "needs_confirmation"
    assert str(victim.resolve()) in r.error and "only the TUI can ask" in r.error
    assert r.data["permission"]["decision"] == "unavailable"
    assert ex.ran == []


@pytest.mark.parametrize("answer, code", [
    (perm.TIMEOUT, "confirmation_timeout"),
    (perm.CANCELLED, "confirmation_denied"),
    ("Approved", "confirmation_denied"),
    ("yes", "confirmation_denied"),
    (True, "confirmation_denied"),
    (None, "confirmation_denied"),
    (1, "confirmation_denied"),
])
def test_anything_but_the_exact_approval_refuses(ex, victim, answer, code):
    tool(ex, "delete_path")
    perm.set_confirmer(Fake(answer))
    r = ex.execute_single_action("delete_path", {"path": str(victim)}, Ctx())
    assert r.success is False and r.error_code == code
    assert ex.ran == [], "0 false allows"


def test_a_crashing_confirmer_refuses(ex, victim):
    def broken(request):
        raise RuntimeError("UI gone")
    tool(ex, "delete_path")
    perm.set_confirmer(broken)
    r = ex.execute_single_action("delete_path", {"path": str(victim)}, Ctx())
    assert r.error_code == "needs_confirmation" and ex.ran == []


def test_timeout_text_names_the_wait(ex, victim, monkeypatch):
    monkeypatch.setenv("MEI_CONFIRM_TIMEOUT_S", "12")
    tool(ex, "delete_path")
    fake = Fake(perm.TIMEOUT)
    perm.set_confirmer(fake)
    r = ex.execute_single_action("delete_path", {"path": str(victim)}, Ctx())
    assert fake.requests[0].timeout_s == 12.0
    assert r.error.startswith("Not done: no answer within 12 s")


def test_approval_runs_the_call(ex, victim):
    tool(ex, "delete_path")
    perm.set_confirmer(Fake(perm.APPROVED))
    r = ex.execute_single_action("delete_path", {"path": str(victim)}, Ctx())
    assert r.success is True and ex.ran == [("delete_path", {"path": str(victim.resolve())})]


def test_approval_is_single_use(ex, victim):
    tool(ex, "delete_path")
    answers = iter([perm.APPROVED, perm.DENIED])
    fake = Fake(lambda request: next(answers))
    perm.set_confirmer(fake)
    assert ex.execute_single_action("delete_path", {"path": str(victim)}, Ctx()).success is True
    again = ex.execute_single_action("delete_path", {"path": str(victim)}, Ctx())
    assert again.success is False and again.error_code == "confirmation_denied"
    assert len(fake.requests) == 2 and len(ex.ran) == 1, "the same call is asked about again"


def test_approval_is_bound_to_the_resolved_target(ex, tmp_path):
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_text("A", encoding="utf-8")
    b.write_text("B", encoding="utf-8")
    tool(ex, "delete_path")
    fake = Fake(lambda r: perm.APPROVED if r.params["path"] == str(a.resolve()) else perm.DENIED)
    perm.set_confirmer(fake)
    assert ex.execute_single_action("delete_path", {"path": str(a)}, Ctx()).success is True
    assert ex.execute_single_action("delete_path", {"path": str(b)}, Ctx()).success is False
    assert [p["path"] for _, p in ex.ran] == [str(a.resolve())]
    # A relative path is resolved (against the virtual cwd) before anyone sees it.
    r = ex.execute_single_action("delete_path", {"path": "b.txt"}, Ctx(cwd=str(tmp_path)))
    assert r.success is False and fake.requests[-1].params["path"] == str(b.resolve())
    assert str(b.resolve()) in fake.requests[-1].summary


def test_approval_is_void_if_the_target_changed(ex, tmp_path):
    target = tmp_path / "thing"
    target.write_text("x", encoding="utf-8")
    tool(ex, "delete_path")

    def approve_after_a_swap(request):
        target.unlink()
        target.mkdir()   # the file became a folder while the dialog was open
        return perm.APPROVED

    perm.set_confirmer(approve_after_a_swap)
    r = ex.execute_single_action("delete_path", {"path": str(target)}, Ctx())
    assert r.success is False and r.error_code == "confirmation_stale"
    assert "Delete the file" in r.error and "Delete the folder" in r.error
    assert ex.ran == [] and target.is_dir()


def test_overwrite_size_change_does_not_void_approval(tmp_path):
    f = tmp_path / "log.txt"
    f.write_text("x", encoding="utf-8")

    def approve_and_grow(request):
        f.write_text("xxxx", encoding="utf-8")   # the size is a detail, not the target
        return perm.APPROVED

    params = {"path": str(f), "content": "y", "mode": "overwrite"}
    assert perm.gate_call("write_to_file", params, confirmer=approve_and_grow) is None


def test_model_confirm_is_stripped_and_not_consent(ex, victim):
    tool(ex, "delete_path")
    params = {"path": str(victim), "confirm": True}
    r = ex.execute_single_action("delete_path", params, Ctx())
    assert r.error_code == "needs_confirmation" and ex.ran == []
    assert "confirm" not in params, "dropped in place, so the planner never stores it"
    perm.set_confirmer(Fake(perm.APPROVED))
    assert ex.execute_single_action("delete_path", {"path": str(victim), "confirm": True}, Ctx()).success
    assert ex.ran == [("delete_path", {"path": str(victim.resolve())})]


def test_validation_runs_before_asking(ex, tmp_path):
    tool(ex, "delete_path", validate=lambda p: (False, "Path does not exist"))
    fake = Fake(perm.APPROVED)
    perm.set_confirmer(fake)
    r = ex.execute_single_action("delete_path", {"path": str(tmp_path / "missing")}, Ctx())
    assert r.success is False and r.error == "Validation failed: Path does not exist"
    assert fake.requests == [] and ex.ran == []


def test_ungated_tools_never_ask(ex, tmp_path, victim):
    # Includes everything the harness create tasks use.
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / victim.name).write_text("other", encoding="utf-8")
    calls = {
        "create_folder": {"path": str(tmp_path / "new_folder")},
        "create_file": {"path": str(tmp_path / "new.txt"), "content": "hi"},
        "create_file_or_folder": {"path": str(tmp_path / "n"), "is_dir": True},
        "list_files": {"path": str(tmp_path)},
        "write_to_file": {"path": str(victim), "content": "more", "mode": "append"},
        # 1a.3 / 1a.4: these never replace anything (they fail with
        # destination_exists, tests/test_fs_manage_safe.py), so there is
        # nothing to ask about even when the destination exists.
        "rename_or_move": {"source": str(victim), "destination": str(dest)},
        "download_file": {"url": "https://example.com/a", "destination": str(victim)},
    }
    for name in calls:
        tool(ex, name)
    fake = Fake(perm.DENIED)
    perm.set_confirmer(fake)
    for name, params in calls.items():
        assert ex.execute_single_action(name, dict(params), Ctx()).success is True, name
    assert fake.requests == [] and len(ex.ran) == len(calls)


def test_events_are_emitted(ex, victim):
    seen = []

    def record(event):
        seen.append((event.type.name, event.source, dict(event.data)))

    bus = get_event_bus()
    bus.subscribe(EventType.CONFIRMATION_NEEDED, record)
    bus.subscribe(EventType.CONFIRMATION_RECEIVED, record)
    try:
        tool(ex, "delete_path")
        perm.set_confirmer(Fake(perm.DENIED))
        ex.execute_single_action("delete_path", {"path": str(victim)}, Ctx())
    finally:
        bus.unsubscribe(EventType.CONFIRMATION_NEEDED, record)
        bus.unsubscribe(EventType.CONFIRMATION_RECEIVED, record)
    assert [(name, source) for name, source, _ in seen] == [
        ("CONFIRMATION_NEEDED", "PermissionGate"), ("CONFIRMATION_RECEIVED", "PermissionGate")]
    needed, received = seen[0][2], seen[1][2]
    assert needed["action"] == "delete_path" and needed["parameters"] == {"path": str(victim.resolve())}
    assert needed["summary"] == received["summary"] and needed["request_id"] == received["request_id"]
    assert received["decision"] == "denied" and received["error_code"] == "confirmation_denied"
    json.dumps(needed)   # events.jsonl (harness) must be able to record it
    json.dumps(received)


# ── every decision is in the run log (Phase 1a-f3, F7) ───────────────────────
# The run log tees stdout; before 1a-f3 only refusals were printed (without
# their target), so an approval left no trace there. A refusal's line keeps
# its error code, as the lines before 1a-f3 had it, so a grep still finds it:
# "[PermissionGate] <tool>: <decision> (<error_code>) | <summary> | request <id>".

def gate_lines(capsys):
    return [line for line in capsys.readouterr().out.splitlines() if line.startswith("[PermissionGate]")]


@pytest.mark.parametrize("answer, outcome", [
    (perm.APPROVED, "approved"),
    (perm.DENIED, "denied (confirmation_denied)"),
    (perm.TIMEOUT, "timeout (confirmation_timeout)"),
    (perm.CANCELLED, "cancelled (confirmation_denied)"),
    (perm.UNAVAILABLE, "unavailable (needs_confirmation)"),
    (None, "invalid (confirmation_denied)"),
])
def test_every_decision_is_logged_with_tool_and_target(ex, victim, capsys, answer, outcome):
    tool(ex, "delete_path")
    fake = Fake(answer)
    perm.set_confirmer(fake)
    result = ex.execute_single_action("delete_path", {"path": str(victim)}, Ctx())
    req = fake.requests[0]
    assert req.summary == f"Delete the file {victim.resolve()} (it goes to the Recycle Bin)"
    assert gate_lines(capsys) == [
        f"[PermissionGate] delete_path: {outcome} | {req.summary} | request {req.request_id}"]
    if answer != perm.APPROVED:
        assert f"({result.error_code})" in outcome, "the code in the line is the one the step got"


def test_no_confirmer_is_logged_as_unavailable(ex, victim, capsys):
    tool(ex, "delete_path")
    ex.execute_single_action("delete_path", {"path": str(victim)}, Ctx())
    (line,) = gate_lines(capsys)
    assert line.startswith(f"[PermissionGate] delete_path: unavailable (needs_confirmation) "
                           f"| Delete the file {victim.resolve()} ")
    assert line.rsplit(" ", 1)[-1] != "None", "the request id is named"


def received_decisions(run):
    seen = []
    bus = get_event_bus()
    record = lambda event: seen.append(dict(event.data))   # noqa: E731
    bus.subscribe(EventType.CONFIRMATION_RECEIVED, record)
    try:
        run()
    finally:
        bus.unsubscribe(EventType.CONFIRMATION_RECEIVED, record)
    return [d["decision"] for d in seen]


def test_a_void_approval_is_received_and_logged_as_stale(ex, tmp_path, capsys):
    target = tmp_path / "thing"
    target.write_text("x", encoding="utf-8")
    tool(ex, "delete_path")

    def approve_after_a_swap(request):
        target.unlink()
        target.mkdir()
        return perm.APPROVED

    perm.set_confirmer(approve_after_a_swap)
    out = []
    assert received_decisions(
        lambda: out.append(ex.execute_single_action("delete_path", {"path": str(target)}, Ctx()))) == ["stale"]
    assert out[0].error_code == "confirmation_stale" and out[0].data["permission"]["decision"] == perm.STALE
    (line,) = gate_lines(capsys)
    assert line.startswith(f"[PermissionGate] delete_path: stale (confirmation_stale) "
                           f"| Delete the file {target.resolve()} ")


def test_an_approval_is_received_as_approved(ex, victim):
    tool(ex, "delete_path")
    perm.set_confirmer(Fake(perm.APPROVED))
    assert received_decisions(
        lambda: ex.execute_single_action("delete_path", {"path": str(victim)}, Ctx())) == ["approved"]
    assert len(ex.ran) == 1


def test_a_refusal_without_asking_keeps_its_one_line(ex, capsys):
    tool(ex, "terminate_app")
    perm.set_confirmer(Fake(perm.APPROVED))
    ex.execute_single_action("terminate_app", {"pid": os.getpid()}, Ctx())
    assert gate_lines(capsys) == ["[PermissionGate] terminate_app: protected_process"]


def test_ungated_calls_log_nothing(ex, tmp_path, capsys):
    tool(ex, "create_folder")
    ex.execute_single_action("create_folder", {"path": str(tmp_path / "new")}, Ctx())
    assert gate_lines(capsys) == [] and len(ex.ran) == 1


def test_the_log_line_stays_one_line(executor_mod, capsys):
    executor_mod._emit_permission_event("CONFIRMATION_RECEIVED", action="run_shell_command",
                                        summary="Run the command: echo a\necho b", request_id="r1",
                                        decision="denied", error_code="confirmation_denied")
    assert gate_lines(capsys) == ["[PermissionGate] run_shell_command: denied (confirmation_denied) "
                                  "| Run the command: echo a echo b | request r1"]


class Cp1252Console:
    """A console in the ANSI code page: it can't print every path."""
    def __init__(self, order):
        self.order, self.text = order, ""

    def write(self, text):
        self.order.append("print")
        text.encode("cp1252")
        self.text += text
        return len(text)

    def flush(self):
        pass


def test_a_console_that_cannot_print_the_line_does_not_cost_the_event(ex, tmp_path, monkeypatch):
    """Phase 1a-f, fix 5: the event goes out first; a failing print is swallowed."""
    target = tmp_path / "\u0928\u092e\u0938\u094d\u0924\u0947.txt"   # not in cp1252
    target.write_text("x", encoding="utf-8")
    tool(ex, "delete_path")
    perm.set_confirmer(Fake(perm.DENIED))
    order = []
    monkeypatch.setattr(sys, "stdout", Cp1252Console(order))
    bus = get_event_bus()
    record = lambda event: order.append(("event", event.data["decision"]))   # noqa: E731
    bus.subscribe(EventType.CONFIRMATION_RECEIVED, record)
    try:
        result = ex.execute_single_action("delete_path", {"path": str(target)}, Ctx())
    finally:
        bus.unsubscribe(EventType.CONFIRMATION_RECEIVED, record)
    assert result.error_code == "confirmation_denied" and target.exists()
    assert order == [("event", "denied"), "print"], "event first; the print that raised did not stop it"


def test_a_failing_event_still_logs_the_decision(executor_mod, capsys, monkeypatch):
    def broken_emit(*a, **kw):
        raise RuntimeError("event bus gone")

    monkeypatch.setattr(executor_mod, "emit", broken_emit)
    with pytest.raises(RuntimeError):     # gate_call's _notify swallows it
        executor_mod._emit_permission_event("CONFIRMATION_RECEIVED", action="delete_path", summary="s",
                                            request_id="r1", decision="approved", error_code=None)
    assert gate_lines(capsys) == ["[PermissionGate] delete_path: approved | s | request r1"]


def test_the_decision_reaches_the_run_log_when_stdout_no_longer_tees(ex, victim, tmp_path, monkeypatch, capsys):
    """Phase 1a-f, fix 3: the TUI puts the console streams back while it exits;
    the worker's decision line is written to the run log file directly."""
    from Mei.core import run_logger
    log = open(tmp_path / "run.log", "a", encoding="utf-8", buffering=1)
    try:
        monkeypatch.setattr(run_logger, "_log_file", log)   # stdout is capsys's: no tee
        tool(ex, "delete_path")
        ex.execute_single_action("delete_path", {"path": str(victim)}, Ctx())
    finally:
        log.close()
    (line,) = gate_lines(capsys)
    assert line.startswith("[PermissionGate] delete_path: unavailable (needs_confirmation) | ")
    assert (tmp_path / "run.log").read_text(encoding="utf-8") == line + "\n"


# ── the TUI waits for a decision its closing ended (Phase 1a-f, fix 3) ───────

def test_wait_for_decisions_is_immediate_when_nothing_is_asked():
    assert perm.wait_for_decisions(0) is True


def test_wait_for_decisions_lasts_until_the_decision_is_reported(tmp_path):
    asked, answer, reporting, release = (threading.Event() for _ in range(4))
    events = []

    def confirmer(request):
        asked.set()
        answer.wait(5)
        return perm.UNAVAILABLE

    def notify(name, **data):
        events.append(name)
        if name == "CONFIRMATION_RECEIVED":
            reporting.set()
            release.wait(5)      # the executor writing its line

    target = tmp_path / "old.txt"
    target.write_text("x", encoding="utf-8")
    t = threading.Thread(target=lambda: perm.gate_call("delete_path", {"path": str(target)},
                                                       confirmer=confirmer, notify=notify), daemon=True)
    t.start()
    try:
        assert asked.wait(5)
        assert perm.wait_for_decisions(0.05) is False, "waiting for the answer"
        answer.set()
        assert reporting.wait(5)
        assert perm.wait_for_decisions(0.05) is False, "answered, but not reported yet"
        release.set()
        assert perm.wait_for_decisions(5) is True
        assert events == ["CONFIRMATION_NEEDED", "CONFIRMATION_RECEIVED"]
    finally:
        answer.set()
        release.set()
        t.join(5)
    assert not t.is_alive()


def test_a_gate_call_that_raises_is_not_waited_for(tmp_path, monkeypatch):
    real = perm._describe
    calls = []

    def describe_then_fail(*a, **kw):
        calls.append(1)
        if len(calls) > 1:
            raise OSError("the drive went away")   # the re-check after an approval
        return real(*a, **kw)

    monkeypatch.setattr(perm, "_describe", describe_then_fail)
    target = tmp_path / "old.txt"
    target.write_text("x", encoding="utf-8")
    with pytest.raises(OSError):
        perm.gate_call("delete_path", {"path": str(target)}, confirmer=Fake(perm.APPROVED))
    assert perm.wait_for_decisions(0) is True


# ── which calls are asked about ──────────────────────────────────────────────

def test_policy_table(tmp_path):
    src = tmp_path / "a.log"
    src.write_text("A", encoding="utf-8")
    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    new = tmp_path / "new.txt"
    gated = lambda name, **p: perm.describe_if_gated(name, p) is not None
    assert gated("delete_path", path=str(src)) and gated("delete_path", path=str(tmp_path))
    assert gated("terminate_app", app_name="notepad") and gated("terminate_app", pid=4242)
    assert gated("run_shell_command", command="echo hi")
    assert gated("start_background_process", command="npm run dev")
    assert gated("write_to_file", path=str(src), content="z", mode="overwrite")
    assert gated("write_to_file", path=str(src), content="z", mode="write")
    assert not gated("write_to_file", path=str(src), content="z", mode="append")
    assert not gated("write_to_file", path=str(src), content="z"), "the default mode appends"
    assert not gated("write_to_file", path=str(new), content="z", mode="overwrite")
    assert not gated("write_to_file", path=str(empty), content="z", mode="overwrite")
    for name in ("rename_or_move", "download_file", "create_folder", "create_file",
                 "create_file_or_folder", "list_files", "kill_process", "launch_app",
                 "close_window", "edit_file_by_lines", "hotkey", "type_text"):
        assert not gated(name, path=str(src), source=str(src), destination=str(src),
                         url="https://x", pid=4242, app_name="notepad"), name


def test_summaries_name_the_effect_and_the_target(tmp_path):
    folder = tmp_path / "Reports"
    folder.mkdir()
    f = tmp_path / "notes.txt"
    f.write_text("12345", encoding="utf-8")
    d = lambda name, **p: perm.describe_if_gated(name, p, cwd=str(tmp_path))
    assert d("delete_path", path=str(folder))[0] == f"Delete the folder {folder} (it goes to the Recycle Bin)"
    assert d("terminate_app", app_name="notepad")[0] == (
        "Close every running 'notepad' process. Unsaved work in it is lost.")
    # pid wins over app_name, as in terminate_app_execute.
    assert d("terminate_app", pid=4242, app_name="notepad")[0].startswith("End the process ")
    assert "(PID 4242)" in d("terminate_app", pid=4242)[0]
    assert d("run_shell_command", command=" git status ") == (
        "Run the command: git status", (f"Folder: {tmp_path}",))
    assert d("start_background_process", command="npm run dev")[0] == (
        "Start in the background the command: npm run dev")
    assert d("write_to_file", path=str(f), content="", mode="write") == (
        f"Replace the whole content of {f}", ("It holds 5 bytes now; they are not kept.",))


# ── Mei never ends itself ────────────────────────────────────────────────────

OTHER_PID = next(p for p in (4242, 4243, 4244) if p not in (os.getpid(), os.getppid()))

@pytest.mark.parametrize("pid", [os.getpid(), os.getppid()])
def test_terminating_mei_or_its_parent_by_pid_is_blocked_without_asking(ex, pid):
    tool(ex, "terminate_app")
    fake = Fake(perm.APPROVED)
    perm.set_confirmer(fake)
    r = ex.execute_single_action("terminate_app", {"pid": pid, "app_name": "notepad"}, Ctx())
    assert r.success is False and r.error_code == "protected_process"
    assert f"PID {pid}" in r.error and "Mei never ends itself" in r.error
    assert fake.requests == [] and ex.ran == []


def test_terminating_by_mei_s_own_name_is_blocked(ex):
    tool(ex, "terminate_app")
    fake = Fake(perm.APPROVED)
    perm.set_confirmer(fake)
    exe = Path(sys.executable).name                     # e.g. python.exe, python3.11
    base = exe[:-4] if exe.lower().endswith(".exe") else exe
    for name in (base, base.upper() + ".exe", f"  {base}  "):
        r = ex.execute_single_action("terminate_app", {"app_name": name}, Ctx())
        assert r.error_code == "protected_process", name
        assert "would end Mei too" in r.error and "give its pid instead of app_name" in r.error
    assert fake.requests == [] and ex.ran == []


def test_terminating_by_the_parent_s_name_is_blocked(monkeypatch):
    names = {os.getpid(): "python.exe", os.getppid(): "WindowsTerminal.exe"}
    monkeypatch.setattr(perm, "_process_name", lambda pid: names.get(pid, ""))
    r = perm.gate_call("terminate_app", {"app_name": "windowsterminal"}, confirmer=Fake(perm.APPROVED))
    assert r is not None and r.error_code == "protected_process"
    assert "the program that started Mei" in r.error and f"PID {os.getppid()}" in r.error


def test_other_processes_are_asked_about_not_blocked(monkeypatch):
    monkeypatch.setattr(perm, "_process_name", lambda pid: "python.exe" if pid == OTHER_PID else "")
    fake = Fake(perm.APPROVED)
    # Another process that happens to share Mei's name, by its own pid: asked, allowed.
    assert perm.gate_call("terminate_app", {"pid": OTHER_PID}, confirmer=fake) is None
    assert perm.gate_call("terminate_app", {"app_name": "notepad"}, confirmer=fake) is None
    assert [r.summary for r in fake.requests] == [
        f"End the process python.exe (PID {OTHER_PID}). Unsaved work in it is lost.",
        "Close every running 'notepad' process. Unsaved work in it is lost."]


# ── failure modes of the gate itself ─────────────────────────────────────────

def test_describe_crash_fails_closed(monkeypatch):
    def broken(*a, **k):
        raise OSError("drive gone")
    monkeypatch.setattr(perm, "describe_if_gated", broken)
    fake = Fake(perm.DENIED)
    r = perm.gate_call("delete_path", {"path": "x"}, confirmer=fake)
    assert r is not None and r.error_code == "confirmation_denied"
    assert "could not check the target" in fake.requests[0].details[0]
    assert perm.gate_call("list_files", {"path": "x"}, confirmer=fake) is None
    assert len(fake.requests) == 1, "an ungated tool is still not asked about"
    # Approved as shown (the same fallback text both times): it may run.
    assert perm.gate_call("delete_path", {"path": "x"}, confirmer=Fake(perm.APPROVED)) is None


def test_a_broken_event_listener_does_not_open_the_gate():
    def notify(*a, **k):
        raise RuntimeError("listener bug")
    r = perm.gate_call("delete_path", {"path": "x"}, confirmer=Fake(perm.DENIED), notify=notify)
    assert r is not None and r.error_code == "confirmation_denied"


def test_strip_model_consent():
    p = {"path": "x", "confirm": True}
    assert perm.strip_model_consent("delete_path", p) is p and p == {"path": "x"}
    other = {"confirm": True}
    perm.strip_model_consent("write_to_file", other)
    assert other == {"confirm": True}, "only keys that were model consent are dropped"
    assert perm.strip_model_consent("delete_path", None) is None
    assert perm.strip_model_consent("delete_path", [1]) == [1]


@pytest.mark.parametrize("raw, expected", [
    (None, 60.0), ("", 60.0), ("10", 10.0), ("1", 5.0), ("9999", 600.0),
    ("abc", 60.0), ("nan", 60.0), ("inf", 600.0), ("-inf", 5.0), (" 30 ", 30.0),
])
def test_confirm_timeout_is_clamped(monkeypatch, raw, expected):
    if raw is not None:
        monkeypatch.setenv("MEI_CONFIRM_TIMEOUT_S", raw)
    assert perm.confirm_timeout_s() == expected


# ── BlockingConfirmer: the TUI handshake, without Textual ────────────────────

def req(timeout_s=5.0):
    return perm.ConfirmationRequest("delete_path", {"path": "x"}, "Delete x", (), timeout_s)


def test_blocking_confirmer_returns_the_click():
    def show(request, decide):
        threading.Timer(0.05, decide, args=(perm.APPROVED,)).start()
        return True
    assert perm.BlockingConfirmer(show, poll_s=0.01)(req()) == perm.APPROVED


def test_blocking_confirmer_times_out_and_closes_the_dialog():
    closed, late, clicked = [], [], threading.Event()
    holder = {}

    def show(request, decide):
        holder["decide"] = decide
        return True

    c = perm.BlockingConfirmer(show, close=closed.append, poll_s=0.01)
    r = req(timeout_s=0.2)
    assert c(r) == perm.TIMEOUT and closed == [r]
    threading.Thread(target=lambda: (late.append(holder["decide"](perm.APPROVED)), clicked.set())).start()
    assert clicked.wait(2) and late == [False], "a click after the timeout is ignored"


def test_blocking_confirmer_cancel_and_unavailable():
    flag = threading.Event()

    def show(request, decide):
        threading.Timer(0.05, flag.set).start()
        return True

    closed = []
    assert perm.BlockingConfirmer(show, close=closed.append, is_cancelled=flag.is_set,
                                  poll_s=0.01)(req()) == perm.CANCELLED
    assert len(closed) == 1, "the dialog is taken down"
    assert perm.BlockingConfirmer(lambda r, d: False)(req()) == perm.UNAVAILABLE

    def raising(request, decide):
        raise RuntimeError("event loop is closed")
    assert perm.BlockingConfirmer(raising)(req()) == perm.UNAVAILABLE


def test_blocking_confirmer_close_wakes_the_pending_wait():
    shown = threading.Event()

    def show(request, decide):
        shown.set()
        return True

    c = perm.BlockingConfirmer(show, poll_s=0.01)
    threading.Thread(target=lambda: (shown.wait(2), c.close())).start()
    assert c(req(timeout_s=10)) == perm.UNAVAILABLE
    assert c(req()) == perm.UNAVAILABLE, "closed for good"


def test_blocking_confirmer_does_not_ask_when_already_cancelled():
    shown = []
    c = perm.BlockingConfirmer(lambda r, d: shown.append(r) or True, is_cancelled=lambda: True)
    assert c(req()) == perm.CANCELLED and shown == []


def test_blocking_confirmer_shows_one_dialog_at_a_time():
    open_now, most, lock = [0], [0], threading.Lock()

    def show(request, decide):
        with lock:
            open_now[0] += 1
            most[0] = max(most[0], open_now[0])

        def answer():
            with lock:
                open_now[0] -= 1
            decide(perm.DENIED)
        threading.Timer(0.05, answer).start()
        return True

    c = perm.BlockingConfirmer(show, poll_s=0.01)
    results = []
    threads = [threading.Thread(target=lambda: results.append(c(req()))) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert results == [perm.DENIED] * 3 and most[0] == 1


# ── the model's consent is gone from schema, validator and prompt ────────────

def test_delete_schema_and_prompt_have_no_model_consent(monkeypatch, tmp_path):
    from Mei.cognition.llm.tool_schema import tool_parameters_schema
    for name in ("Mei.action", "Mei.action.handlers", "Mei.action.handlers.system"):
        monkeypatch.setitem(sys.modules, name, _pkg(name))
    monkeypatch.setitem(sys.modules, "Mei.action.context", _mod("Mei.action.context", ExecutionContext=object))
    monkeypatch.setitem(sys.modules, "Mei.action.handlers.system.guardrails", _mod(
        "Mei.action.handlers.system.guardrails",
        validate_path_safe=lambda p, must_exist=False, allow_write=False: (True, None, Path(p)),
        get_limits=lambda: None, is_write_root=lambda p: False))
    fsm = _load(monkeypatch, "Mei.action.handlers.system.fs_manage",
                REPO / "Mei" / "action" / "handlers" / "system" / "fs_manage.py")
    assert fsm.DELETE_PATH_SCHEMA == {"path": {"type": "str", "required": True}}
    existing = tmp_path / "x.txt"
    existing.write_text("x", encoding="utf-8")
    assert fsm.delete_path_validate({"path": str(existing)}) == (True, None), "no 'Set confirm=true' coaching"
    grammar = tool_parameters_schema("delete_path", fsm.DELETE_PATH_SCHEMA)
    assert grammar == {"type": "object", "properties": {"path": {"type": "string"}},
                       "required": ["path"], "additionalProperties": False}

    guard = types.SimpleNamespace(rules=types.SimpleNamespace(allowed_write_roots=[tmp_path]))
    monkeypatch.setitem(sys.modules, "Mei.cognition.planning", _pkg("Mei.cognition.planning"))
    monkeypatch.setitem(sys.modules, "Mei.memory.graph.preference",
                        _mod("Mei.memory.graph.preference", get_preferences_for_prompt=lambda: ""))
    monkeypatch.setitem(sys.modules, "Mei.security.guardrails_manager",
                        _mod("Mei.security.guardrails_manager", get_guardrails=lambda: guard))
    pb = _load(monkeypatch, "Mei.cognition.planning.prompt_builder",
               REPO / "Mei" / "cognition" / "planning" / "prompt_builder.py")
    assert "confirm" not in pb.TOOL_REGISTRY["delete_path"].lower()
    assert "confirm" not in pb.TOOL_DETAIL["delete_path"].lower()
    assert pb.TOOL_DETAIL["delete_path"].startswith("delete_path(path: str)\n")
    # Nothing tells the model the user will be asked (it could make deleting look safe).
    assert "ask" not in pb.TOOL_DETAIL["delete_path"].lower()


def test_exporter_drops_stored_confirm(monkeypatch, tmp_path):
    def row(aid, name, params, desc, i):
        return {"action_id": aid, "tool_name": name, "parameters_json": json.dumps(params),
                "step_description": desc, "step_domain": "file", "step_expected_output": "",
                "obs_success": True, "step_index": i,
                "result_data_json": json.dumps({"_evidence": {"level": "verified"}})}  # passes the 1a.6c gate
    chain = [row("a1", "delete_path", {"path": "C:/x/old.log", "confirm": True}, "Delete old.log", 0),
             row("a2", "list_files", {"path": "C:/x"}, "List the folder x", 1)]

    class Conn:
        def execute(self, query, params=None):
            return [{"goal_id": "g1", "raw_command": "tidy x"}] if params is None else chain

    monkeypatch.setitem(sys.modules, "Mei.memory.graph", _pkg("Mei.memory.graph"))
    monkeypatch.setitem(sys.modules, "Mei.memory.graph.connection",
                        _mod("Mei.memory.graph.connection", get_kuzu_connection=lambda: Conn()))
    from Mei.tools import export_training_data as exporter
    monkeypatch.setattr(exporter, "_build_prompt_from_stored", lambda **kw: ("PROMPT", []))
    out = tmp_path / "dataset.jsonl"
    exporter.export_dataset(min_steps=2, output_path=str(out))
    targets = [json.loads(json.loads(line)["messages"][1]["content"])
               for line in out.read_text(encoding="utf-8").splitlines()]
    assert targets[0] == {"action": "delete_path", "parameters": {"path": "C:/x/old.log"}}


# ── the trace tells the user what happened ───────────────────────────────────

def test_trace_pane_reports_the_question_and_the_answer(monkeypatch):
    # rich/textual are not needed for the wording: stand-ins record the lines.
    class RichLog:
        def __init__(self):
            self.lines = []

        def write(self, line):
            self.lines.append(line)

    monkeypatch.setitem(sys.modules, "rich", _pkg("rich"))
    monkeypatch.setitem(sys.modules, "rich.markup", _mod("rich.markup", escape=lambda s: s.replace("[", "\\[")))
    monkeypatch.setitem(sys.modules, "textual", _pkg("textual"))
    monkeypatch.setitem(sys.modules, "textual.widgets", _mod("textual.widgets", RichLog=RichLog))
    monkeypatch.setitem(sys.modules, "Mei.cli", _pkg("Mei.cli"))
    monkeypatch.setitem(sys.modules, "Mei.cli.event_bridge", _mod("Mei.cli.event_bridge", AgentEvent=object))
    monkeypatch.setitem(sys.modules, "Mei.cli.widgets", _pkg("Mei.cli.widgets"))
    tp = _load(monkeypatch, "Mei.cli.widgets.trace_pane", REPO / "Mei" / "cli" / "widgets" / "trace_pane.py")
    pane = tp.TracePane()

    def show(event_type, **data):
        pane.on_agent_event(types.SimpleNamespace(agent_event=Event(type=event_type, data=data)))
        return pane.lines[-1]

    assert show(EventType.CONFIRMATION_NEEDED, summary="Delete the file C:\\[x].txt") == (
        "  [yellow bold]? Asking you:[/yellow bold] Delete the file C:\\\\[x].txt")
    expected = {"approved": "Allowed by you (this one action)", "denied": "You declined: not done",
                "timeout": "No answer in time: not done",
                "cancelled": "Cancelled before you answered: not done",
                "unavailable": "Could not ask you (no confirmation window): not done",
                "stale": "You allowed it, but the target changed before it ran: not done",
                "invalid": "Not allowed (invalid)"}
    for decision, text in expected.items():
        assert text in show(EventType.CONFIRMATION_RECEIVED, decision=decision), decision
