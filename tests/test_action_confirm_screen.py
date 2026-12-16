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
"""
import asyncio
import queue
import sys
import threading

import pytest

pytest.importorskip("textual")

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
