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
(1 s) - again after an AppFocus/AppBlur and after the dialog is shown again.
Keys and Deny work at once.
"""
import asyncio
import queue
import sys
import threading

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

def make_host():
    from Mei.cli.tui import MeiTUI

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

        def on_mount(self) -> None:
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


def test_a_timeout_under_another_dialog_closes_it_when_shown_again():
    app = make_host()

    async def run():
        async with app.run_test() as pilot:
            t, out = ask_in_background(lambda: app._confirmer(request(timeout_s=0.5)))
            assert await until(pilot, dialog_up(app))
            app.push_screen(Other())
            assert await until(pilot, lambda: not t.is_alive())
            await pilot.pause(0.2)
            under = stack(app)
            app.pop_screen()
            await until(pilot, lambda: len(app.screen_stack) == 1, seconds=2.0)
            return out, under, stack(app)

    out, under, after = asyncio.run(run())
    assert out == [perm.TIMEOUT]
    assert under == ["Screen", "ActionConfirmScreen", "Other"], "the other dialog was not closed by mistake"
    assert after == ["Screen"]


def test_a_click_racing_the_timeout_close_does_not_crash():
    # The worker timed out and posted ConfirmActionClose; a click was already
    # queued on the dialog. Dismissing twice would pop a screen that is not
    # the dialog (ScreenStackError with one screen left) and end the TUI.
    from Mei.cli.tui import ConfirmActionClose
    app = make_host()

    async def run():
        async with app.run_test() as pilot:
            req = request()
            t, out = ask_in_background(lambda: app._confirmer(req))
            assert await until(pilot, dialog_up(app))
            dialog = app.screen
            app.post_message(ConfirmActionClose(req.request_id))
            dialog.post_message(Button.Pressed(dialog.query_one("#allow", Button)))
            assert await until(pilot, lambda: not t.is_alive())
            await pilot.pause(0.2)
            return out, stack(app)

    out, screens = asyncio.run(run())
    assert screens == ["Screen"]
    assert out == [perm.DENIED], "the close counts as no; the late click is ignored"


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

def run_with_dialog(script):
    """One dialog up in a host with MeiTUI's AppFocus/AppBlur handlers; runs
    `await script(pilot, app, dialog)`. Returns (dismiss results, its return)."""
    from Mei.cli.tui import ActionConfirmScreen, MeiTUI
    results = []

    class Host(App):
        on_app_focus = MeiTUI.on_app_focus
        on_app_blur = MeiTUI.on_app_blur
        _disarm_action_confirms = MeiTUI._disarm_action_confirms

        def __init__(self) -> None:
            super().__init__()
            self._action_confirms = {}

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


def test_the_arm_delay_is_one_second():
    from Mei.cli.tui import ActionConfirmScreen
    assert ActionConfirmScreen.ARM_DELAY_S == 1.0


def test_a_click_right_after_the_dialog_opens_is_ignored(monkeypatch):
    import Mei.cli.tui as tui
    printed = []   # headless Textual sends UI-thread prints to sys.__stdout__ (not capsys)
    monkeypatch.setattr(tui, "print", lambda *a, **kw: printed.append(" ".join(map(str, a))), raising=False)

    async def script(pilot, app, dialog):
        before = dialog.pointer_armed
        still_up = await click_allow(pilot, app, dialog)
        focused = app.focused.id if app.focused else None
        await pilot.press("enter")          # focus stayed on Deny, so Enter denies
        await pilot.pause()
        return before, still_up, focused

    results, (before, still_up, focused) = run_with_dialog(script)
    assert before is False and still_up, "the early click did not approve"
    assert focused == "deny", "the ignored click did not move focus to Allow (Enter would approve)"
    assert results == [False]
    assert any("Ignored a click on 'Allow once'" in line for line in printed), printed


def test_a_click_after_arming_approves():
    async def script(pilot, app, dialog):
        assert await until(pilot, armed(dialog), seconds=3)
        return await click_allow(pilot, app, dialog)

    results, still_up = run_with_dialog(script)
    assert still_up is False and results == [True]


def test_keys_choose_at_once():
    async def script(pilot, app, dialog):
        before = dialog.pointer_armed
        await pilot.press("tab", "enter")   # a deliberate move to Allow
        await pilot.pause()
        return before

    results, before = run_with_dialog(script)
    assert before is False and results == [True]


def test_a_deny_click_is_never_delayed():
    async def script(pilot, app, dialog):
        before = dialog.pointer_armed
        await pilot.click("#deny")
        await pilot.pause()
        return before

    results, before = run_with_dialog(script)
    assert before is False and results == [False]


def test_app_focus_disarms_again():
    """AppFocus while app_focus is already True (no AppBlur came first): only
    MeiTUI.on_app_focus reaches the dialog."""
    async def script(pilot, app, dialog):
        assert await until(pilot, armed(dialog), seconds=3)
        app.post_message(events.AppFocus())
        await pilot.pause()
        disarmed = not dialog.pointer_armed
        still_up = await click_allow(pilot, app, dialog)
        assert await until(pilot, armed(dialog), seconds=3)
        return disarmed, still_up, await click_allow(pilot, app, dialog)

    results, (disarmed, still_up, after) = run_with_dialog(script)
    assert disarmed and still_up and after is False and results == [True]


def test_no_arming_while_the_app_is_unfocused():
    async def script(pilot, app, dialog):
        assert await until(pilot, armed(dialog), seconds=3)
        app.post_message(events.AppBlur())          # e.g. Explorer came to the front
        assert await until(pilot, lambda: app.app_focus is False)
        await pilot.pause(dialog.ARM_DELAY_S + 0.5)
        blurred = dialog.pointer_armed
        app.post_message(events.AppFocus())
        await pilot.pause()
        refocused = dialog.pointer_armed
        still_up = await click_allow(pilot, app, dialog)
        assert await until(pilot, armed(dialog), seconds=3)
        return blurred, refocused, still_up, await click_allow(pilot, app, dialog)

    results, (blurred, refocused, still_up, after) = run_with_dialog(script)
    assert blurred is False and refocused is False and still_up
    assert after is False and results == [True]


def test_the_click_that_brings_the_app_back_is_ignored():
    """F7: the terminal was in the background; the click into it lands on
    Allow. It arrives through App.on_event (pilot.click skips that), which
    sets app_focus on the mouse-down while unfocused (textual/app.py:4067) -
    with no AppFocus before it."""
    from textual.pilot import _get_mouse_message_arguments

    async def script(pilot, app, dialog):
        assert await until(pilot, armed(dialog), seconds=3)
        app.post_message(events.AppBlur())
        assert await until(pilot, lambda: app.app_focus is False)
        await pilot.pause(dialog.ARM_DELAY_S + 0.5)     # in the background for a while
        assert not dialog.pointer_armed
        kw = _get_mouse_message_arguments(dialog.query_one("#allow"), button=1)
        app.post_message(events.MouseDown(**kw))
        app.post_message(events.MouseUp(**kw))
        await pilot.pause(0.2)
        state = (app.app_focus, app.screen is dialog, app.focused.id if app.focused else None)
        assert await until(pilot, armed(dialog), seconds=3), "armed again once the app has focus"
        return state, await click_allow(pilot, app, dialog)

    results, (state, after) = run_with_dialog(script)
    assert state == (True, True, "deny"), "refocused, dialog still up, focus not moved to Allow"
    assert after is False and results == [True]


def test_a_press_that_began_before_arming_does_not_count():
    """Mouse-down while disarmed, release after arming: not a deliberate click."""
    from textual.pilot import _get_mouse_message_arguments

    async def script(pilot, app, dialog):
        await pilot.mouse_down("#allow")
        assert await until(pilot, armed(dialog), seconds=3)
        kw = _get_mouse_message_arguments(dialog.query_one("#allow"), button=1)
        dialog._forward_event(events.MouseUp(**kw))
        dialog._forward_event(events.Click(**kw, chain=1))
        await pilot.pause(0.2)
        return app.screen is dialog, await click_allow(pilot, app, dialog)

    results, (still_up, after) = run_with_dialog(script)
    assert still_up and after is False and results == [True]


def test_showing_the_dialog_again_disarms_it():
    async def script(pilot, app, dialog):
        assert await until(pilot, armed(dialog), seconds=3)
        app.push_screen(Other())
        await pilot.pause()
        app.pop_screen()
        await pilot.pause()
        resumed = (app.screen is dialog, dialog.pointer_armed)
        still_up = await click_allow(pilot, app, dialog)
        assert await until(pilot, armed(dialog), seconds=3)
        return resumed, still_up, await click_allow(pilot, app, dialog)

    results, (resumed, still_up, after) = run_with_dialog(script)
    assert resumed == (True, False) and still_up
    assert after is False and results == [True]


def test_an_early_click_does_not_answer_the_waiting_worker():
    app = make_host()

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
