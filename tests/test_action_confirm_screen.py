"""1a.5: the TUI's confirmation dialog defaults to Deny.

Needs Textual, so it runs in the Windows venv and is skipped where Textual is
not installed (the Linux test venv). The dialog can pop up while the user is
typing, so Enter and Esc deny, and Space and letters do nothing (Textual's
Button reacts to Enter only); only a deliberate move to "Allow once" approves.
The dialog shows the path or command exactly as it will run.

The flow tests run MeiTUI's own permission-gate methods (the confirmer wiring,
the request/close message handlers, on_unmount and the key bindings) in a small
host App, without the agent bootstrap, with a real BlockingConfirmer waiting on
a worker thread as the executor does.

Phase 1a-f3 (F7): a mouse click on "Allow once" counts only after the dialog
has been shown, with the app focused, for ActionConfirmScreen.ARM_DELAY_S
(1 s) - again after an AppFocus/AppBlur and after the dialog is shown again -
and only once the terminal has reported a focus change this session; until
then Allow takes keys only. Keys and Deny work at once. Quitting with the
dialog open still writes the gate's decision line to the run log.

Phase 1a-g2: a dialog shown while the terminal is in the background gives
Deny the focus as soon as the app has focus again (N2), and an _arm that an
old timer had already queued is ignored (N5).
"""
import asyncio
import queue
import sys
import threading
import time

import pytest

pytest.importorskip("textual")

from textual import events  # noqa: E402
from textual.app import App  # noqa: E402
from textual.screen import ModalScreen  # noqa: E402
from textual.widgets import Button, Static  # noqa: E402

from Mei.security import permission as perm  # noqa: E402
from Mei.security.permission import ConfirmationRequest  # noqa: E402


@pytest.fixture(autouse=True)
def no_confirmer(monkeypatch):
    monkeypatch.setattr(perm, "_confirmer", None)   # restored after each test
    monkeypatch.delenv(perm.TIMEOUT_ENV, raising=False)


def request(summary="Delete the file C:/x/old.txt (it goes to the Recycle Bin)", details=(), timeout_s=60.0):
    return ConfirmationRequest("delete_path", {"path": "C:/x/old.txt"}, summary, tuple(details), timeout_s)


def answer(*keys):
    from Mei.cli.tui import ActionConfirmScreen
    results = []

    class Host(App):
        def on_mount(self) -> None:
            self.push_screen(ActionConfirmScreen(request()), results.append)

    async def run():
        async with Host().run_test() as pilot:
            await pilot.pause()
            await pilot.press(*keys)
            await pilot.pause()

    asyncio.run(run())
    return results


@pytest.mark.parametrize("key", ["enter", "escape"])
def test_the_default_answer_is_deny(key):
    assert answer(key) == [False]


def test_space_and_typing_never_approve():
    assert True not in answer("space")
    assert answer("y", "e", "s", "space", "enter") == [False]


def test_allow_needs_a_deliberate_move():
    assert answer("tab", "enter") == [True]


def test_paths_and_commands_are_shown_exactly():
    # What the user approves must be what runs: no text may be eaten as markup.
    from Mei.cli.tui import ActionConfirmScreen
    texts = [r"Delete the folder C:\Users\Asus\Desktop\[Old] (it goes to the Recycle Bin)",
             r"Delete the file C:\Users\Asus\Desktop\a\[b c]\x.txt (it goes to the Recycle Bin)",
             r"Run the command: powershell -c Remove-Item $files[$i]",
             r"Run the command: echo [B]old[/B] [bold red]x[/] \[y]"]
    shown = []

    class Host(App):
        def on_mount(self) -> None:
            for text in texts:
                self.push_screen(ActionConfirmScreen(request(text, (f"Folder: {text}",))))

    app = Host()

    async def run():
        async with app.run_test() as pilot:
            await pilot.pause()
            for screen in app.screen_stack[1:]:
                shown.append((str(screen.query_one("#summary", Static).render()),
                              [str(w.render()) for w in screen.query(".detail")]))

    asyncio.run(run())
    assert shown == [(text, [f"Folder: {text}"]) for text in texts]


# ── the whole flow: worker thread -> dialog -> answer ────────────────────────

def make_host(run_log=False):
    """run_log: on mount, as MeiTUI.on_mount, stdout/stderr go to TUIPrintCapture
    and install_run_logging() tees them into the run log (use the run_log fixture)."""
    from Mei.cli.tui import MeiTUI, TUIPrintCapture

    class Host(App):
        """MeiTUI's permission-gate parts, without the agent bootstrap."""
        BINDINGS = MeiTUI.BINDINGS
        _install_confirmer = MeiTUI._install_confirmer
        _post_action_confirm = MeiTUI._post_action_confirm
        on_confirm_action_request = MeiTUI.on_confirm_action_request
        on_confirm_action_close = MeiTUI.on_confirm_action_close
        on_unmount = MeiTUI.on_unmount
        on_app_focus = MeiTUI.on_app_focus
        on_app_blur = MeiTUI.on_app_blur
        _disarm_action_confirms = MeiTUI._disarm_action_confirms

        def __init__(self) -> None:
            super().__init__()
            self._original_stdout, self._original_stderr = sys.stdout, sys.stderr
            self._logging_handler = None
            self._cmd_queue = queue.Queue()
            self._ui_thread_id = None
            self._confirmer = None
            self._action_confirms = {}
            self.focus_reports_seen = False

        def on_mount(self) -> None:
            if run_log:
                from Mei.core.run_logger import install_run_logging
                sys.stdout = sys.stderr = TUIPrintCapture(self)
                install_run_logging()
            self._install_confirmer()

    return Host()


class Other(ModalScreen):
    """Another dialog (e.g. /done's) pushed above the confirmation."""

    def compose(self):
        yield Static("another dialog")


def ask_in_background(ask):
    """Run ask() on a worker thread, as the executor does; returns (thread, answers)."""
    out = []
    t = threading.Thread(target=lambda: out.append(ask()), daemon=True)
    t.start()
    return t, out


async def until(pilot, condition, seconds=5.0):
    for _ in range(int(seconds / 0.05)):
        if condition():
            return True
        await pilot.pause(0.05)
    return condition()


def stack(app):
    return [type(s).__name__ for s in app.screen_stack]


def dialog_up(app):
    from Mei.cli.tui import ActionConfirmScreen
    return lambda: isinstance(app.screen, ActionConfirmScreen)


@pytest.mark.parametrize("keys, decision", [(("tab", "enter"), perm.APPROVED), (("enter",), perm.DENIED)])
def test_the_answer_reaches_the_waiting_worker(keys, decision):
    app = make_host()

    async def run():
        async with app.run_test() as pilot:
            assert perm.get_confirmer() is app._confirmer
            t, out = ask_in_background(lambda: app._confirmer(request()))
            assert await until(pilot, dialog_up(app))
            await pilot.press(*keys)
            assert await until(pilot, lambda: not t.is_alive())
            return out, stack(app), dict(app._action_confirms)

    out, screens, pending = asyncio.run(run())
    assert out == [decision] and screens == ["Screen"] and pending == {}


def test_a_timeout_closes_the_dialog():
    app = make_host()

    async def run():
        async with app.run_test() as pilot:
            t, out = ask_in_background(lambda: app._confirmer(request(timeout_s=0.5)))
            assert await until(pilot, dialog_up(app))
            assert await until(pilot, lambda: not t.is_alive())
            await until(pilot, lambda: len(app.screen_stack) == 1, seconds=2.0)
            return out, stack(app), dict(app._action_confirms)

    out, screens, pending = asyncio.run(run())
    assert out == [perm.TIMEOUT]
    assert screens == ["Screen"] and pending == {}, "the dialog closed itself; the UI answers again"


class FakeClock:
    """permission.py's `time`, with a monotonic clock the test moves. It counts
    monotonic() calls: BlockingConfirmer reads it once for its deadline (after
    the dialog request is posted) and once per turn of its wait loop."""

    def __init__(self):
        self.now = 0.0
        self.calls = 0

    def monotonic(self):
        self.calls += 1
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


def time_out(clock, req, t, turns=20):
    """Let the waiting worker's deadline pass, and block (the event loop too)
    until it has decided and posted the close. The clock moves only once the
    worker has read its deadline and is in its wait loop (2 reads), and again
    on every turn, so a deadline read late can't leave it waiting."""
    end = time.monotonic() + 5.0
    while clock.calls < 2 and time.monotonic() < end:
        time.sleep(0.01)
    for _ in range(turns):
        clock.now += req.timeout_s + 1.0
        t.join(0.3)
        if not t.is_alive():
            break


def test_a_timeout_under_another_dialog_closes_it_when_shown_again(monkeypatch):
    # Timing-robust (1a-f review): the deadline passes only once the other
    # dialog is on top (a real 0.5 s timeout could end before it was pushed).
    clock = FakeClock()
    monkeypatch.setattr(perm, "time", clock)
    app = make_host()

    async def run():
        async with app.run_test() as pilot:
            req = request()
            t, out = ask_in_background(lambda: app._confirmer(req))
            assert await until(pilot, dialog_up(app))
            dialog = app.screen
            app.push_screen(Other())
            assert await until(pilot, lambda: isinstance(app.screen, Other))
            time_out(clock, req, t)
            decided = (list(out), t.is_alive())
            assert await until(pilot, lambda: dialog.expired), "the close was handled under the other dialog"
            under = stack(app)
            app.pop_screen()
            await until(pilot, lambda: len(app.screen_stack) == 1, seconds=2.0)
            return decided, under, stack(app), dict(app._action_confirms)

    decided, under, after, pending = asyncio.run(run())
    assert decided == ([perm.TIMEOUT], False)
    assert under == ["Screen", "ActionConfirmScreen", "Other"], "the other dialog was not closed by mistake"
    assert after == ["Screen"] and pending == {}


@pytest.mark.parametrize("loop_turns_before_click, order", [
    (0, ["click (dialog active)", "close"]),
    (1, ["close", "click (dialog closed)"]),
])
def test_a_click_racing_the_timeout_close_does_not_crash(monkeypatch, loop_turns_before_click, order):
    # As in production (Phase 1a-f6, F1): BlockingConfirmer decides TIMEOUT
    # first and only then posts ConfirmActionClose (its only producer); a click
    # on "Allow once" arrives after that. The app and the dialog have message
    # queues of their own. The close is posted from the worker thread (it is
    # queued when the loop next runs), the click on the loop thread: posted
    # before the loop runs again, the click is handled first; after one turn
    # of the loop, the close is, and the click finds the dialog closed. The
    # handlers record which order ran. In both orders the worker's answer
    # stays TIMEOUT and only the dialog closes: dismissing twice would pop a
    # screen that is not the dialog (ScreenStackError with one screen left)
    # and end the TUI.
    from Mei.cli.tui import ActionConfirmScreen
    arm_delay(monkeypatch, NEVER)    # no arming timer firing during the race
    clock = FakeClock()
    monkeypatch.setattr(perm, "time", clock)
    app = make_host()
    handled = []
    on_close, on_pressed = type(app).on_confirm_action_close, ActionConfirmScreen.on_button_pressed

    def close_spy(self, msg):
        handled.append("close")
        return on_close(self, msg)

    def pressed_spy(self, event):
        handled.append("click (dialog active)" if self.is_active else "click (dialog closed)")
        return on_pressed(self, event)

    monkeypatch.setattr(type(app), "on_confirm_action_close", close_spy)
    monkeypatch.setattr(ActionConfirmScreen, "on_button_pressed", pressed_spy)

    async def run():
        async with app.run_test() as pilot:
            req = request()
            t, out = ask_in_background(lambda: app._confirmer(req))
            assert await until(pilot, dialog_up(app))
            await pilot.pause()   # the dialog has settled: no message of its own pending
            dialog = app.screen
            allow = dialog.query_one("#allow", Button)
            time_out(clock, req, t)   # blocks the loop: the worker decides and posts the close, nothing is handled
            decided = (list(out), t.is_alive())
            for _ in range(loop_turns_before_click):
                await asyncio.sleep(0)
            dialog.post_message(Button.Pressed(allow))   # the late click
            await until(pilot, lambda: len(handled) >= 2 and len(app.screen_stack) == 1, seconds=2.0)
            await pilot.pause(0.2)
            return decided, out, stack(app), dict(app._action_confirms)

    decided, out, screens, pending = asyncio.run(run())
    assert decided == ([perm.TIMEOUT], False), "the worker decided before the click arrived"
    assert handled == order, "the race ran in the order this case is about"
    assert out == [perm.TIMEOUT], "the late click changes nothing"
    assert screens == ["Screen"] and pending == {}


def test_ctrl_q_under_the_dialog_quits_and_refuses(tmp_path):
    app = make_host()
    target = tmp_path / "old.txt"
    target.write_text("x", encoding="utf-8")

    async def run():
        async with app.run_test() as pilot:
            t, out = ask_in_background(lambda: perm.gate_call("delete_path", {"path": str(target)}))
            assert await until(pilot, dialog_up(app))
            await pilot.press("ctrl+q")
            await pilot.pause(0.2)
            quit_code = app.return_code
        t.join(5)
        return quit_code, t.is_alive(), out

    quit_code, waiting, out = asyncio.run(run())
    assert quit_code == 0, "Ctrl+Q reaches the app's quit under the modal"
    assert not waiting and out[0].error_code == perm.NEEDS_CONFIRMATION, (
        "quitting ends the wait (on_unmount closes the confirmer) and the call is refused")
    assert target.exists()


# ── Phase 1a-f3: a click on "Allow once" must be deliberate ─────────────────
# Timing-robust (1a-f review): a "too early" check runs with ARM_DELAY_S =
# NEVER (30 s), an "after arming" one with SOON (0.05 s); a test that needs
# both switches between them.

SOON, NEVER = 0.05, 30.0


def arm_delay(monkeypatch, seconds):
    from Mei.cli.tui import ActionConfirmScreen
    monkeypatch.setattr(ActionConfirmScreen, "ARM_DELAY_S", seconds)


@pytest.fixture(autouse=True)
def printed(monkeypatch):
    """What Mei/cli/tui.py prints (headless Textual sends UI-thread prints to
    sys.__stdout__, which capsys does not see)."""
    import Mei.cli.tui as tui
    lines = []
    monkeypatch.setattr(tui, "print", lambda *a, **kw: lines.append(" ".join(map(str, a))), raising=False)
    return lines


def run_with_dialog(script, focus_reports=True):
    """One dialog up in a host with MeiTUI's AppFocus/AppBlur handlers; runs
    `await script(pilot, app, dialog)`. focus_reports: the terminal has
    already reported a focus change this session (MeiTUI.focus_reports_seen).
    Returns (dismiss results, the script's return)."""
    from Mei.cli.tui import ActionConfirmScreen, MeiTUI
    results = []

    class Host(App):
        on_app_focus = MeiTUI.on_app_focus
        on_app_blur = MeiTUI.on_app_blur
        _disarm_action_confirms = MeiTUI._disarm_action_confirms

        def __init__(self) -> None:
            super().__init__()
            self._action_confirms = {}
            self.focus_reports_seen = focus_reports

        def on_mount(self) -> None:
            screen = ActionConfirmScreen(request())
            self._action_confirms["r1"] = screen
            self.push_screen(screen, results.append)

    app = Host()

    async def run():
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            return await script(pilot, app, app.screen)

    out = asyncio.run(run())
    return results, out


async def click_allow(pilot, app, dialog):
    """Click "Allow once"; True if the dialog is still up afterwards."""
    await pilot.click("#allow")
    await pilot.pause()
    return app.screen is dialog


def armed(dialog):
    return lambda: dialog.pointer_armed


def timer_ran(dialog):
    return lambda: dialog._arm_timer is None


async def rearm(pilot, app, dialog, monkeypatch):
    """A focus report with the short delay: the dialog arms again soon."""
    arm_delay(monkeypatch, SOON)
    app.post_message(events.AppFocus())
    return await until(pilot, armed(dialog), seconds=3)


def mouse_kw(dialog):
    from textual.pilot import _get_mouse_message_arguments
    return _get_mouse_message_arguments(dialog.query_one("#allow"), button=1)


def release_on_allow(dialog):
    """The rest of a click whose mouse-down already happened."""
    kw = mouse_kw(dialog)
    dialog._forward_event(events.MouseUp(**kw))
    dialog._forward_event(events.Click(**kw, chain=1))


def hint_shown(dialog):
    return bool(dialog.query_one("#click-hint").display)


def test_the_arm_delay_is_one_second():
    from Mei.cli.tui import ActionConfirmScreen
    assert ActionConfirmScreen.ARM_DELAY_S == 1.0


def test_a_click_right_after_the_dialog_opens_is_ignored(monkeypatch, printed):
    arm_delay(monkeypatch, NEVER)

    async def script(pilot, app, dialog):
        before = (dialog.pointer_armed, hint_shown(dialog))
        still_up = await click_allow(pilot, app, dialog)
        focused = app.focused.id if app.focused else None
        await pilot.press("enter")          # focus stayed on Deny, so Enter denies
        await pilot.pause()
        return before, still_up, focused

    results, (before, still_up, focused) = run_with_dialog(script)
    assert before == (False, False), "not armed yet; the terminal reports focus, so no keys-only hint"
    assert still_up, "the early click did not approve"
    assert focused == "deny", "the ignored click did not move focus to Allow (Enter would approve)"
    assert results == [False]
    assert printed == ["[ConfirmDialog] Ignored a click on 'Allow once' right after the dialog opened "
                       "or the window got focus; click again in a moment, or press Tab until "
                       "'Allow once' is highlighted and press Enter."], (
        "its own prefix: '[PermissionGate]' lines count decisions")


def test_a_click_after_arming_approves(monkeypatch):
    arm_delay(monkeypatch, SOON)

    async def script(pilot, app, dialog):
        assert await until(pilot, armed(dialog), seconds=3)
        return await click_allow(pilot, app, dialog)

    results, still_up = run_with_dialog(script)
    assert still_up is False and results == [True]


@pytest.mark.parametrize("focus_reports", [True, False])
def test_keys_choose_at_once(monkeypatch, focus_reports):
    arm_delay(monkeypatch, NEVER)

    async def script(pilot, app, dialog):
        before = dialog.pointer_armed
        await pilot.press("tab", "enter")   # a deliberate move to Allow
        await pilot.pause()
        return before

    results, before = run_with_dialog(script, focus_reports)
    assert before is False and results == [True]


@pytest.mark.parametrize("focus_reports", [True, False])
def test_a_deny_click_is_never_delayed(monkeypatch, focus_reports):
    arm_delay(monkeypatch, NEVER)

    async def script(pilot, app, dialog):
        before = dialog.pointer_armed
        await pilot.click("#deny")
        await pilot.pause()
        return before

    results, before = run_with_dialog(script, focus_reports)
    assert before is False and results == [False]


def test_app_focus_disarms_again(monkeypatch):
    """AppFocus while app_focus is already True (no AppBlur came first): only
    MeiTUI.on_app_focus reaches the dialog."""
    arm_delay(monkeypatch, SOON)

    async def script(pilot, app, dialog):
        assert await until(pilot, armed(dialog), seconds=3)
        arm_delay(monkeypatch, NEVER)
        app.post_message(events.AppFocus())
        await pilot.pause()
        disarmed = not dialog.pointer_armed
        still_up = await click_allow(pilot, app, dialog)
        assert await rearm(pilot, app, dialog, monkeypatch)
        return disarmed, still_up, await click_allow(pilot, app, dialog)

    results, (disarmed, still_up, after) = run_with_dialog(script)
    assert disarmed and still_up and after is False and results == [True]


def test_no_arming_while_the_app_is_unfocused(monkeypatch):
    arm_delay(monkeypatch, SOON)

    async def script(pilot, app, dialog):
        assert await until(pilot, armed(dialog), seconds=3)
        app.post_message(events.AppBlur())          # e.g. Explorer came to the front
        assert await until(pilot, lambda: app.app_focus is False)
        assert await until(pilot, timer_ran(dialog))   # it ran while the app was unfocused
        blurred = dialog.pointer_armed
        arm_delay(monkeypatch, NEVER)
        app.post_message(events.AppFocus())
        await pilot.pause()
        refocused = dialog.pointer_armed
        still_up = await click_allow(pilot, app, dialog)
        assert await rearm(pilot, app, dialog, monkeypatch)
        return blurred, refocused, still_up, await click_allow(pilot, app, dialog)

    results, (blurred, refocused, still_up, after) = run_with_dialog(script)
    assert blurred is False and refocused is False and still_up
    assert after is False and results == [True]


def test_the_click_that_brings_the_app_back_is_ignored(monkeypatch):
    """F7: the terminal was in the background; the click into it lands on
    Allow. It arrives through App.on_event (pilot.click skips that), which
    sets app_focus on the mouse-down while unfocused (textual/app.py:4067) -
    with no AppFocus before it."""
    arm_delay(monkeypatch, SOON)

    async def script(pilot, app, dialog):
        assert await until(pilot, armed(dialog), seconds=3)
        app.post_message(events.AppBlur())
        assert await until(pilot, lambda: app.app_focus is False)
        assert await until(pilot, timer_ran(dialog))     # in the background for a while
        assert not dialog.pointer_armed
        arm_delay(monkeypatch, NEVER)
        kw = mouse_kw(dialog)
        app.post_message(events.MouseDown(**kw))
        app.post_message(events.MouseUp(**kw))
        await pilot.pause(0.2)
        state = (app.app_focus, app.screen is dialog, app.focused.id if app.focused else None)
        assert await rearm(pilot, app, dialog, monkeypatch), "armed again once the app has focus"
        return state, await click_allow(pilot, app, dialog)

    results, (state, after) = run_with_dialog(script)
    assert state == (True, True, "deny"), "refocused, dialog still up, focus not moved to Allow"
    assert after is False and results == [True]


def test_a_press_that_began_before_arming_does_not_count(monkeypatch):
    """Mouse-down while disarmed, release after arming: not a deliberate click."""
    arm_delay(monkeypatch, NEVER)

    async def script(pilot, app, dialog):
        await pilot.mouse_down("#allow")
        arm_delay(monkeypatch, SOON)
        dialog.disarm()                     # the timer starts over with the short delay
        assert await until(pilot, armed(dialog), seconds=3)
        release_on_allow(dialog)
        await pilot.pause(0.2)
        return app.screen is dialog, await click_allow(pilot, app, dialog)

    results, (still_up, after) = run_with_dialog(script)
    assert still_up and after is False and results == [True]


def test_a_focus_change_during_the_press_cancels_the_click(monkeypatch):
    """Armed as the press began, disarmed by a focus report before the release:
    the click must still be armed when it lands, not only when it began."""
    arm_delay(monkeypatch, SOON)

    async def script(pilot, app, dialog):
        assert await until(pilot, armed(dialog), seconds=3)
        await pilot.mouse_down("#allow")
        began_armed = dialog.query_one("#allow")._press_began_armed
        arm_delay(monkeypatch, NEVER)
        app.post_message(events.AppFocus())
        await pilot.pause()
        disarmed = not dialog.pointer_armed
        release_on_allow(dialog)
        await pilot.pause(0.2)
        still_up = app.screen is dialog
        await pilot.press("escape")
        await pilot.pause()
        return began_armed, disarmed, still_up

    results, (began_armed, disarmed, still_up) = run_with_dialog(script)
    assert began_armed is True and disarmed, "the press began armed; the focus report disarmed before the release"
    assert still_up and results == [False], "the release did not approve"


def test_showing_the_dialog_again_disarms_it(monkeypatch):
    arm_delay(monkeypatch, SOON)

    async def script(pilot, app, dialog):
        assert await until(pilot, armed(dialog), seconds=3)
        arm_delay(monkeypatch, NEVER)
        app.push_screen(Other())
        await pilot.pause()
        app.pop_screen()
        await pilot.pause()
        resumed = (app.screen is dialog, dialog.pointer_armed)
        still_up = await click_allow(pilot, app, dialog)
        arm_delay(monkeypatch, SOON)
        app.push_screen(Other())            # shown again, now with the short delay
        await pilot.pause()
        app.pop_screen()
        assert await until(pilot, armed(dialog), seconds=3)
        return resumed, still_up, await click_allow(pilot, app, dialog)

    results, (resumed, still_up, after) = run_with_dialog(script)
    assert resumed == (True, False) and still_up
    assert after is False and results == [True]


def test_an_early_click_does_not_answer_the_waiting_worker(monkeypatch):
    arm_delay(monkeypatch, NEVER)
    app = make_host()
    app.focus_reports_seen = True

    async def run():
        async with app.run_test(size=(100, 40)) as pilot:
            t, out = ask_in_background(lambda: app._confirmer(request()))
            assert await until(pilot, dialog_up(app))
            await pilot.click("#allow")
            await pilot.pause(0.2)
            waiting = t.is_alive()
            await pilot.press("escape")
            assert await until(pilot, lambda: not t.is_alive())
            return waiting, out

    waiting, out = asyncio.run(run())
    assert waiting, "the click right after the dialog appeared was not an answer"
    assert out == [perm.DENIED]


# ── Phase 1a-f review: a terminal that never reports focus ──────────────────
# Textual's Windows driver ignores the console's FOCUS_EVENT records, so
# AppFocus/AppBlur come only from a terminal that sends DECSET 1004 focus
# reports. Without them the click that brought the window back looks like any
# other click: until one report has come, Allow takes keys only.

def test_without_focus_reports_a_click_on_allow_never_counts(monkeypatch, printed):
    from Mei.cli.tui import ActionConfirmScreen
    arm_delay(monkeypatch, SOON)

    async def script(pilot, app, dialog):
        assert await until(pilot, timer_ran(dialog))     # the delay is over ...
        state = (dialog.pointer_armed, hint_shown(dialog), str(dialog.query_one("#click-hint").render()))
        still_up = await click_allow(pilot, app, dialog)  # ... and still no click counts
        focused = app.focused.id if app.focused else None
        await pilot.press("tab", "enter")
        await pilot.pause()
        return state, still_up, focused

    results, (state, still_up, focused) = run_with_dialog(script, focus_reports=False)
    assert state == (False, True, ActionConfirmScreen.CLICK_HINT)
    assert still_up and focused == "deny", "ignored, and focus stayed on Deny"
    assert results == [True], "Tab then Enter allows"
    assert printed == ["[ConfirmDialog] Ignored a click on 'Allow once': this terminal has not reported "
                       "focus changes, so only keys allow: press Tab until 'Allow once' is highlighted "
                       "and press Enter."]


def test_the_first_focus_report_turns_clicks_on(monkeypatch, printed):
    arm_delay(monkeypatch, SOON)

    async def script(pilot, app, dialog):
        assert await until(pilot, timer_ran(dialog))
        before = (app.focus_reports_seen, dialog.pointer_armed, hint_shown(dialog))
        arm_delay(monkeypatch, NEVER)
        app.post_message(events.AppFocus())      # e.g. the user switched back to the terminal
        await pilot.pause()
        after = (app.focus_reports_seen, dialog.pointer_armed, hint_shown(dialog))
        arm_delay(monkeypatch, SOON)
        dialog.disarm()
        assert await until(pilot, armed(dialog), seconds=3)
        return before, after, await click_allow(pilot, app, dialog)

    results, (before, after, still_up) = run_with_dialog(script, focus_reports=False)
    assert before == (False, False, True)
    assert after == (True, False, False), "reported now: the hint goes, clicks count after the delay"
    assert still_up is False and results == [True]
    assert printed == ["[TUI] app focus regained"]


def test_focus_changes_are_logged(monkeypatch, printed):
    arm_delay(monkeypatch, NEVER)

    async def script(pilot, app, dialog):
        app.post_message(events.AppBlur())
        app.post_message(events.AppFocus())
        await pilot.pause()
        return app.focus_reports_seen

    _, seen = run_with_dialog(script, focus_reports=False)
    assert seen is True
    assert printed == ["[TUI] app focus lost", "[TUI] app focus regained"]


# ── 1a-g2: a dialog shown while the terminal is in the background (N2) ──────
# Textual applies AUTO_FOCUS only while app_focus is True
# (Screen._update_auto_focus), and the delete plan opens File Explorer just
# before the dialog: no button had focus, the first Tab went to Deny and
# Tab, Enter denied (Windows run, 2026-12-17: it took Tab, Tab).

def run_dialog_shown_unfocused(script):
    """The app loses focus (a reported AppBlur), then the dialog is pushed;
    runs `await script(pilot, app, dialog)`. Returns (dismiss results, the
    script's return)."""
    from Mei.cli.tui import ActionConfirmScreen, MeiTUI
    results = []

    class Host(App):
        on_app_focus = MeiTUI.on_app_focus
        on_app_blur = MeiTUI.on_app_blur
        _disarm_action_confirms = MeiTUI._disarm_action_confirms

        def __init__(self) -> None:
            super().__init__()
            self._action_confirms = {}
            self.focus_reports_seen = True

    app = Host()

    async def run():
        async with app.run_test(size=(100, 40)) as pilot:
            app.post_message(events.AppBlur())
            assert await until(pilot, lambda: app.app_focus is False)
            dialog = ActionConfirmScreen(request())
            app._action_confirms["r1"] = dialog
            app.push_screen(dialog, results.append)
            assert await until(pilot, lambda: app.screen is dialog)
            await pilot.pause()
            return await script(pilot, app, dialog)

    return results, asyncio.run(run())


def focused_id(app):
    return app.focused.id if app.focused else None


def test_a_dialog_shown_unfocused_gives_deny_the_focus_when_the_app_is_back(monkeypatch):
    arm_delay(monkeypatch, NEVER)

    async def script(pilot, app, dialog):
        before = focused_id(app)
        app.post_message(events.AppFocus())
        await pilot.pause()
        after = focused_id(app)
        await pilot.press("tab")
        tabbed = focused_id(app)
        await pilot.press("enter")
        await pilot.pause()
        return before, after, tabbed

    results, (before, after, tabbed) = run_dialog_shown_unfocused(script)
    assert before is None, "Textual focused nothing while the app was unfocused (N2)"
    assert (after, tabbed) == ("deny", "allow")
    assert results == [True], "one Tab reaches 'Allow once', as in a dialog shown with the app focused"


def test_enter_after_the_app_is_back_denies(monkeypatch):
    arm_delay(monkeypatch, NEVER)

    async def script(pilot, app, dialog):
        app.post_message(events.AppFocus())
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()

    results, _ = run_dialog_shown_unfocused(script)
    assert results == [False]


def test_a_key_that_brings_the_app_back_finds_deny_focused(monkeypatch):
    """No AppFocus first: App.on_event sets app_focus on the key itself
    (textual/app.py:4067), before the key reaches the dialog."""
    arm_delay(monkeypatch, NEVER)

    async def script(pilot, app, dialog):
        await pilot.press("enter")
        await pilot.pause()
        return app.app_focus

    results, focus = run_dialog_shown_unfocused(script)
    assert focus is True and results == [False]


def test_the_click_that_brings_the_app_back_leaves_deny_focused(monkeypatch):
    arm_delay(monkeypatch, NEVER)

    async def script(pilot, app, dialog):
        kw = mouse_kw(dialog)
        app.post_message(events.MouseDown(**kw))
        app.post_message(events.MouseUp(**kw))
        await pilot.pause(0.2)
        state = (app.app_focus, app.screen is dialog, focused_id(app))
        await pilot.press("enter")
        await pilot.pause()
        return state

    results, state = run_dialog_shown_unfocused(script)
    assert state == (True, True, "deny") and results == [False]


def test_disarm_never_moves_a_focus_the_user_chose(monkeypatch):
    arm_delay(monkeypatch, NEVER)

    async def script(pilot, app, dialog):
        await pilot.press("tab")
        dialog.disarm()
        await pilot.pause()
        return focused_id(app)

    results, focused = run_with_dialog(script)
    assert focused == "allow" and results == []


# ── 1a-g2: an _arm the old timer already queued (N5) ─────────────────────────
# set_timer runs its callback through call_next, so Timer.stop() does not take
# back an _arm that the old timer has already queued. Without a check it armed
# Allow right after a refocus and dropped the reference to the new timer.

def test_an_arm_queued_before_a_new_disarm_is_ignored(monkeypatch):
    arm_delay(monkeypatch, NEVER)

    async def script(pilot, app, dialog):
        queued = []
        real = dialog.set_timer
        monkeypatch.setattr(dialog, "set_timer",
                            lambda delay, callback=None, **kw: queued.append(callback) or real(delay, callback, **kw))
        dialog.disarm()            # the old timer: it expires and queues its _arm ...
        dialog.disarm()            # ... and the focus comes back before that _arm runs
        current = dialog._arm_timer
        queued[0]()                # the old timer's _arm runs now
        stale = (dialog.pointer_armed, dialog._arm_timer is current)
        queued[1]()                # the current timer's _arm
        return stale, dialog.pointer_armed, dialog._arm_timer

    results, (stale, now, timer) = run_with_dialog(script)
    assert stale == (False, True), "the stale _arm neither armed nor dropped the current timer"
    assert now is True and timer is None and results == []


def test_an_arm_queued_before_the_dialog_was_covered_is_ignored(monkeypatch):
    arm_delay(monkeypatch, NEVER)

    async def script(pilot, app, dialog):
        queued = []
        real = dialog.set_timer
        monkeypatch.setattr(dialog, "set_timer",
                            lambda delay, callback=None, **kw: queued.append(callback) or real(delay, callback, **kw))
        dialog.disarm()
        app.push_screen(Other())
        await pilot.pause()
        app.pop_screen()           # resumed: disarm() again
        await pilot.pause()
        queued[0]()                # the _arm queued before the other screen came
        return app.screen is dialog, dialog.pointer_armed, dialog._arm_timer is not None

    results, state = run_with_dialog(script)
    assert state == (True, False, True)


# ── Phase 1a-f review: quitting with the dialog open still logs the decision ─

def load_executor(monkeypatch):
    """Mei/action/executor.py with stand-ins for its Windows-only imports, as in
    tests/test_permission_gate.py; the gate and its run-log line are the real code."""
    import importlib.util
    import types
    from pathlib import Path
    repo = Path(__file__).resolve().parent.parent

    def module(name, path=None, **attrs):
        m = types.ModuleType(name)
        if path is not None:
            m.__path__ = [str(path)] if path else []
        m.__dict__.update(attrs)
        return m

    monkeypatch.setitem(sys.modules, "Mei.action", module("Mei.action", repo / "Mei" / "action"))
    monkeypatch.setitem(sys.modules, "Mei.action.context", module("Mei.action.context", ExecutionContext=object))
    monkeypatch.setitem(sys.modules, "Mei.action.handlers",
                        module("Mei.action.handlers", register_all_tools=lambda ex: None))
    monkeypatch.setitem(sys.modules, "Mei.action.debug", module("Mei.action.debug", ""))
    monkeypatch.setitem(sys.modules, "Mei.action.debug.logger",
                        module("Mei.action.debug.logger", get_execution_logger=lambda: None))
    monkeypatch.setitem(sys.modules, "Mei.cognition.observation",
                        module("Mei.cognition.observation", get_observation_builder=lambda: None))
    for name in ("Mei.action.toolspec", "Mei.action.verification"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    spec = importlib.util.spec_from_file_location("Mei.action.executor", repo / "Mei" / "action" / "executor.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "Mei.action.executor", mod)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def run_log(monkeypatch, tmp_path):
    """install_run_logging() writes to tmp_path/logs (faulthandler and atexit
    faked); streams, hooks and the module's state are restored afterwards."""
    import types
    from Mei.core import run_logger
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MEI_STACK_DUMPS", raising=False)
    for name in ("_log_file", "_log_path", "_stacks_file", "_stacks_path", "_crash_file", "_crash_path"):
        monkeypatch.setattr(run_logger, name, None)
    for obj, name in ((sys, "stdout"), (sys, "stderr"), (sys, "excepthook"), (threading, "excepthook")):
        monkeypatch.setattr(obj, name, getattr(obj, name))
    monkeypatch.setattr(run_logger, "faulthandler", types.SimpleNamespace(
        enable=lambda **kw: None, disable=lambda: None, dump_traceback_later=lambda *a, **kw: None))
    monkeypatch.setattr(run_logger, "atexit", types.SimpleNamespace(register=lambda *a: None))
    yield run_logger
    for f in (run_logger._log_file, run_logger._crash_file, run_logger._stacks_file):
        if f is not None and not f.closed:
            f.close()


def test_quitting_with_the_dialog_open_logs_the_decision(run_log, tmp_path, monkeypatch):
    """on_unmount closes the confirmer while stdout still tees into the run log
    and waits for the worker's decision line: it is in the run log as soon as
    the app has exited, once (the TUI put the console streams back after it)."""
    executor = load_executor(monkeypatch)
    target = tmp_path / "old.txt"
    target.write_text("x", encoding="utf-8")
    app = make_host(run_log=True)

    def slow_notify(name, **data):
        if name == "CONFIRMATION_RECEIVED":
            time.sleep(0.3)      # a slow event subscriber: the app must not be gone before the line
        executor._emit_permission_event(name, **data)

    async def run():
        async with app.run_test() as pilot:
            t, out = ask_in_background(lambda: perm.gate_call(
                "delete_path", {"path": str(target)}, notify=slow_notify))
            assert await until(pilot, dialog_up(app))
            await pilot.press("ctrl+q")
            await pilot.pause(0.2)
        logged = (tmp_path / run_log.get_log_path()).read_text(encoding="utf-8")   # before the join
        t.join(5)
        return logged, t.is_alive(), out

    logged, waiting, out = asyncio.run(run())
    assert not waiting and out[0].error_code == perm.NEEDS_CONFIRMATION and target.exists()
    line = (f"[PermissionGate] delete_path: unavailable (needs_confirmation) | Delete the file "
            f"{target.resolve()} (it goes to the Recycle Bin) | request {out[0].data['permission']['request_id']}\n")
    assert logged.count(line) == 1, logged
    assert sys.stdout is app._original_stdout, "the console streams were put back"
