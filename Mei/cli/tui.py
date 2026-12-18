"""
Mei TUI — main agent harness.

Run with:  py -m Mei.cli.tui
Or via:    py app.py

Layout (2x2 grid + input bar):
  ┌─ PIPELINE ──┬─ TRACE ──────────────┐
  │             │                      │
  ├─ MODELS ────┤  (trace spans both   │
  │             │   rows on right)     │
  ├─ MEMORY ────┤                      │
  │             │                      │
  └─────────────┴─ INPUT ──────────────┘

Slash commands:
  /help /teach <name> /done /query <cypher>
  /tools /memory /wipe /restart /status /clear
"""
from __future__ import annotations

import io
import logging
import queue
import sys
import threading
import time
import traceback
from typing import Optional

from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Grid, Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, Header, Input, Label, Static

from ..core.cancellation import get_cancellation_token
from ..core.events import EventType, emit, get_event_bus, subscribe
from .event_bridge import AgentEvent, get_event_bridge
from .widgets import MemoryPane, ModelPane, PipelinePane, TracePane


# ─────────────────────────────────────────────────────────────────────────────
# Print / logging capture
# ─────────────────────────────────────────────────────────────────────────────

class AgentPrint(Message):
    """Carries one complete line of print() or logging output to the TUI."""

    def __init__(self, line: str) -> None:
        super().__init__()
        self.line = line


class TUIPrintCapture(io.TextIOBase):
    """
    Replaces sys.stdout and sys.stderr.

    Buffers partial writes until newline (print() calls write() multiple
    times per line), then posts a complete AgentPrint message.

    Note: llama.cpp's own log reaches this wrapper through engine.py's
    llama_log_set callback (Python logging -> sys.stderr). engine.py also
    stops llama-cpp-python from pointing fds 1/2 at NUL while a model loads:
    Textual draws on fd 1, and its output thread died on that (F5).
    """

    def __init__(self, app: "MeiTUI") -> None:
        super().__init__()
        self._app = app
        self._buf = ""

    def write(self, text: str) -> int:
        self._buf += text
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line:
                self._app.post_message(AgentPrint(line))
        return len(text)

    def flush(self) -> None:
        # Flush any partial line still in buffer
        if self._buf:
            self._app.post_message(AgentPrint(self._buf))
            self._buf = ""

    def fileno(self) -> int:
        # Return original fd so native libraries don't crash on fileno() calls
        return 1


class TUILoggingHandler(logging.Handler):
    """Routes Python logging records into the trace pane."""

    def __init__(self, app: "MeiTUI") -> None:
        super().__init__()
        self._app = app

    def emit(self, record: logging.LogRecord) -> None:  # noqa: A003
        try:
            self._app.post_message(AgentPrint(self.format(record)))
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────────────
# Permission gate (Phase 1a.5): the executor asks from the worker thread
# ─────────────────────────────────────────────────────────────────────────────

# How long on_unmount waits for a gated call that its closing ended to report
# (and log) its decision; it takes milliseconds.
_DECISION_LOG_WAIT_S = 2.0

class ConfirmActionRequest(Message):
    """Posted from the worker thread: show the dialog for one gated tool call."""

    def __init__(self, request, decide) -> None:
        super().__init__()
        self.request = request
        self.decide = decide


class ConfirmActionClose(Message):
    """Posted from the worker thread when it stopped waiting (timeout/cancel)."""

    def __init__(self, request_id: str) -> None:
        super().__init__()
        self.request_id = request_id


def _focus_reports_seen(app) -> bool:
    """True once the terminal has reported a focus change this session
    (MeiTUI.focus_reports_seen; False in an app that does not track it)."""
    try:
        return bool(getattr(app, "focus_reports_seen", False))
    except Exception:
        return False


class AllowOnceButton(Button):
    """The "Allow once" button (Phase 1a-f3, F7): a mouse click counts only when
    the dialog was armed as the press began and still is (see
    ActionConfirmScreen.disarm). On Windows the click that brings the terminal
    back to the front reaches Textual as a click on whatever is under the
    pointer, and once approved a delete that way. A key press (Tab to this
    button, then Enter) counts at once. Until the terminal has reported a
    focus change, the dialog never arms: only keys allow."""

    _press_began_armed = False

    def _armed(self) -> bool:
        try:
            return bool(getattr(self.screen, "pointer_armed", False))
        except Exception:
            return False

    def focus_on_click(self) -> bool:
        # Screen._forward_event focuses the widget under a mouse-down; an
        # ignored click must not leave focus here, or Enter would approve.
        return self._armed()

    def on_mouse_down(self, event: events.MouseDown) -> None:
        self._press_began_armed = self._armed()

    def on_click(self, event: events.Click) -> None:
        began_armed, self._press_began_armed = self._press_began_armed, False
        if began_armed and self._armed():
            return                       # Button._on_click presses
        event.stop()
        event.prevent_default()          # Button._on_click does not run
        # Not "[PermissionGate]": counting those lines counts decisions.
        # 1a-g2 (N2): "Tab then Enter" is not the rule: Tab moves on from
        # whatever has focus, so the hint names the button to reach.
        if _focus_reports_seen(self.app):
            print("[ConfirmDialog] Ignored a click on 'Allow once' right after the dialog opened "
                  "or the window got focus; click again in a moment, or press Tab until "
                  "'Allow once' is highlighted and press Enter.")
        else:
            print("[ConfirmDialog] Ignored a click on 'Allow once': this terminal has not reported "
                  "focus changes, so only keys allow: press Tab until 'Allow once' is highlighted "
                  "and press Enter.")


class ActionConfirmScreen(ModalScreen):
    """Asks the user to allow ONE destructive tool call, exactly as shown."""

    # Deny gets the focus, so Enter pressed while the dialog pops up during
    # typing denies (Textual's Button reacts to Enter only; Space and letters
    # do nothing). AUTO_FOCUS does it only when the dialog is shown while the
    # app has focus (Textual's Screen._update_auto_focus); a dialog shown
    # while the terminal is in the background gets it from disarm() once the
    # app has focus again (1a-g2, N2). The App's Esc (cancel) is inactive
    # under a modal, so the dialog has its own.
    AUTO_FOCUS = "#deny"
    # Mouse clicks on "Allow once" count only after the dialog has been shown,
    # with the app focused, for this long (Phase 1a-f3), and only once the
    # terminal has reported a focus change this session: without those
    # reports the click that brought the window back looks like any other,
    # so Allow then takes keys only and CLICK_HINT says so. Keys and Deny: at once.
    ARM_DELAY_S = 1.0
    CLICK_HINT = ("To allow, press Tab until 'Allow once' is highlighted and press Enter (mouse "
                  "clicks on Allow are off until this terminal reports focus changes).")
    BINDINGS = [Binding("escape", "deny", "Deny", show=True)]
    CSS = """
    ActionConfirmScreen { align: center middle; }
    #dialog {
        background: $surface;
        border: thick $warning;
        padding: 1 3;
        width: 80;
        height: auto;
    }
    #title { text-style: bold; margin-bottom: 1; }
    #summary { margin-bottom: 1; }
    .detail { color: $text-muted; }
    #note { color: $text-muted; margin-top: 1; margin-bottom: 1; }
    #click-hint { color: $warning; margin-bottom: 1; }
    """

    def __init__(self, request) -> None:
        super().__init__()
        self._request = request
        self.expired = False
        self.pointer_armed = False
        self._arm_timer = None
        self._arm_generation = 0   # which disarm() the pending _arm belongs to (N5)

    def compose(self) -> ComposeResult:
        r = self._request
        with Vertical(id="dialog"):
            yield Label("Mei wants to do this. Allow it?", id="title")
            # markup=False: paths and commands are shown exactly as they will
            # run. Textual markup would eat "[Old]" or "$a[$i]", and Rich's
            # escape() does not match Textual's markup rules.
            yield Static(r.summary, id="summary", markup=False)
            for line in r.details:
                yield Static(line, classes="detail", markup=False)
            yield Static(f"Allowing covers this one action only. No answer in {r.timeout_s:.0f} s means Deny.",
                         id="note")
            hint = Static(self.CLICK_HINT, id="click-hint", markup=False)
            hint.display = not _focus_reports_seen(self.app)
            yield hint
            yield Button("Deny", variant="primary", id="deny")
            yield AllowOnceButton("Allow once", variant="error", id="allow")

    def on_mount(self) -> None:
        # App.app_focus changes on AppFocus/AppBlur, and in App.on_event
        # (textual/app.py:4067) on the first key or mouse-down while the app is
        # unfocused, before that mouse-down reaches a widget. Watchers run
        # synchronously, so the click that refocuses the app finds Allow disarmed.
        self.watch(self.app, "app_focus", self._app_focus_changed, init=False)

    def _app_focus_changed(self, focused: bool) -> None:
        self.disarm()

    def disarm(self) -> None:
        """Ignore mouse clicks on Allow for ARM_DELAY_S from now (keys still count).
        On open, on resume (a screen above closed) and on any app focus change
        or focus report (the first one also hides CLICK_HINT). Also gives Deny
        the focus when the app has it and nothing in the dialog has (N2)."""
        self.pointer_armed = False
        try:
            self.query_one("#click-hint").display = not _focus_reports_seen(self.app)
        except Exception:
            pass
        self._focus_deny_if_none_has_focus()
        # 1a-g2 (N5): stop() does not take back an _arm the old timer has
        # already queued (set_timer runs it through call_next); the
        # generation tells that one it is stale.
        self._arm_generation += 1
        generation = self._arm_generation
        if self._arm_timer is not None:
            self._arm_timer.stop()
        self._arm_timer = self.set_timer(self.ARM_DELAY_S, lambda: self._arm(generation))

    def _focus_deny_if_none_has_focus(self) -> None:
        """1a-g2 (N2): a dialog shown while the app was unfocused got no focus
        (AUTO_FOCUS applies only while app_focus is True), so the first Tab
        went to Deny and Enter denied. Called from disarm(), i.e. also on the
        app_focus change a key or mouse-down makes (App.on_event) before that
        event reaches the dialog. Never moves a focus the user chose."""
        try:
            if self.app.app_focus and self.is_active and self.focused is None:
                self.set_focus(self.query_one("#deny"))
        except Exception:
            pass

    def _arm(self, generation: int) -> None:
        # Queued by the timer (set_timer -> call_next) and run by this
        # screen's message loop: must not raise (Textual would end the app).
        # An _arm from a timer that a later disarm() replaced is stale: it
        # must neither arm nor drop the reference to the current timer (N5).
        # Not armed while the app is unfocused or another screen is on top;
        # the focus change or the resume disarms again and restarts the timer.
        # Never armed before the terminal has reported a focus change: the
        # first report disarms again and restarts the timer.
        if generation != self._arm_generation:
            return
        self._arm_timer = None
        try:
            self.pointer_armed = (_focus_reports_seen(self.app) and bool(self.app.app_focus)
                                  and self.is_active)
        except Exception:
            self.pointer_armed = False

    # Screen.dismiss pops the TOP screen. A click already queued when the
    # worker's timeout closed this dialog must not pop a second screen.
    def on_button_pressed(self, event: Button.Pressed) -> None:
        if self.is_active:
            self.dismiss(event.button.id == "allow")

    def action_deny(self) -> None:
        if self.is_active:
            self.dismiss(False)

    def on_screen_resume(self) -> None:
        # Timed out while another screen was on top: close as soon as it is visible.
        if self.expired:
            self.dismiss(None)
            return
        self.disarm()     # first shown, or shown again: the click guard starts over

    def on_screen_suspend(self) -> None:
        self.pointer_armed = False
        if self._arm_timer is not None:
            self._arm_timer.stop()
            self._arm_timer = None


# ─────────────────────────────────────────────────────────────────────────────
# Main TUI application
# ─────────────────────────────────────────────────────────────────────────────

class MeiTUI(App):
    """Mei agent harness TUI."""

    CSS_PATH = "tui.tcss"
    TITLE = "Mei Agent"
    SUB_TITLE = "v0.1"

    BINDINGS = [
        Binding("escape",  "cancel_execution", "Cancel",      show=True),
        # priority, as in Textual's default: Ctrl+Q also quits under a modal
        # (e.g. the 1a.5 confirmation dialog, whose wait on_unmount ends).
        Binding("ctrl+q",  "quit",             "Quit",        show=True, priority=True),
        Binding("ctrl+l",  "clear_trace",      "Clear trace", show=True),
    ]

    # ── Init ─────────────────────────────────────────────────────────────────

    def __init__(self) -> None:
        super().__init__()
        self._original_stdout = sys.stdout
        self._original_stderr = sys.stderr
        self._logging_handler: Optional[TUILoggingHandler] = None

        # Single worker thread — serializes all commands
        self._cmd_queue: queue.Queue = queue.Queue()
        self._worker: Optional[threading.Thread] = None

        # Teaching mode
        self._teaching_name: Optional[str] = None
        self._teaching_steps: list = []
        self._teaching_subscriber = None

        # Permission gate (Phase 1a.5)
        self._ui_thread_id: Optional[int] = None
        self._confirmer = None
        self._action_confirms: dict = {}
        # Phase 1a-f: True once the terminal has sent an AppFocus/AppBlur.
        self.focus_reports_seen = False

    # ── Layout ────────────────────────────────────────────────────────────────

    def compose(self) -> ComposeResult:
        yield Header()
        with Grid(id="main-grid"):
            yield PipelinePane(id="pipeline-pane")
            yield TracePane(id="trace-pane")
            yield ModelPane(id="model-pane")
            yield MemoryPane(id="memory-pane")
        yield Input(placeholder="> Type a command or /help ...", id="cmd-input")
        yield Footer()

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def on_mount(self) -> None:
        # Capture stdout/stderr/logging (lightweight, fine on main thread)
        capture = TUIPrintCapture(self)
        sys.stdout = capture
        sys.stderr = capture

        # Tee everything the trace pane shows (plus uncaught exceptions in any
        # thread) into logs/run_<timestamp>.log too — must come AFTER the
        # capture reassignment above, so it wraps TUIPrintCapture rather than
        # being overwritten by it.
        from ..core.run_logger import install_run_logging
        install_run_logging()

        self._logging_handler = TUILoggingHandler(self)
        self._logging_handler.setFormatter(logging.Formatter("[%(name)s] %(message)s"))
        logging.root.addHandler(self._logging_handler)
        get_event_bridge().attach(self)

        self._install_confirmer()

        # Gate input during bootstrap
        self.query_one(Input).disabled = True
        self.query_one(TracePane).write(
            "[bold yellow]Bootstrapping agent...[/bold yellow]"
        )

        # Heavy work → Textual worker thread
        self.run_worker(self._bootstrap_and_start, thread=True, exclusive=True)

    def _bootstrap_and_start(self) -> None:
        """Runs on a worker thread — all heavy imports and init happen here."""
        self._bootstrap_agent()
        self._start_worker()
        # Re-enable input from the main thread
        self.call_from_thread(self._on_bootstrap_complete)

    def _on_bootstrap_complete(self) -> None:
        self.query_one(Input).disabled = False
        self.query_one(TracePane).write(
            "[bold green]Mei TUI ready.[/bold green]  Type a command or [bold]/help[/bold]"
        )

    def on_unmount(self) -> None:
        # The confirmer closes while stdout still tees into the run log: a
        # worker waiting on a dialog wakes with "unavailable", and the
        # executor's decision line for it is written before the console
        # streams come back and before the process can end (MeiWorker is a
        # daemon). A bounded wait on the UI thread: finishing the decision
        # needs nothing from it (post_message never blocks). A line written
        # later still reaches the run log (run_logger.print_logged).
        from ..security.permission import set_confirmer, wait_for_decisions
        set_confirmer(None)
        if self._confirmer is not None:
            self._confirmer.close()   # wakes a worker waiting for an answer: not allowed
        wait_for_decisions(_DECISION_LOG_WAIT_S)
        sys.stdout = self._original_stdout
        sys.stderr = self._original_stderr
        if self._logging_handler:
            logging.root.removeHandler(self._logging_handler)
        self._cmd_queue.put(None)  # shutdown signal to worker

    def _bootstrap_agent(self) -> None:
        from ..action.executor import get_executor
        from ..core.config import init_config
        from ..core.pipeline import start_pipeline
        from ..memory.working import get_working_memory
        from ..memory.graph import init_graph

        init_config()
        init_graph()
        get_working_memory()
        get_executor()
        emit(EventType.AGENT_STARTED, source="MeiTUI")
        start_pipeline()

    # ── AgentEvent routing ────────────────────────────────────────────────────

    def on_agent_event(self, msg: AgentEvent) -> None:
        """
        Route agent events to each pane explicitly.
        Textual messages bubble UP the DOM, not down — so the App handles
        AgentEvent and dispatches to widgets directly.
        """
        self.query_one(PipelinePane).on_agent_event(msg)
        self.query_one(TracePane).on_agent_event(msg)
        self.query_one(ModelPane).on_agent_event(msg)
        self.query_one(MemoryPane).on_agent_event(msg)

    # ── Permission gate (Phase 1a.5) ─────────────────────────────────────────

    def _install_confirmer(self) -> None:
        """Destructive tool calls ask the user here. Called on the UI thread
        (Mei/security/permission.py is import-light, so that is safe)."""
        self._ui_thread_id = threading.get_ident()
        from ..security.permission import BlockingConfirmer, set_confirmer
        self._confirmer = BlockingConfirmer(
            show=self._post_action_confirm,
            close=lambda request: self.post_message(ConfirmActionClose(request.request_id)),
            is_cancelled=lambda: get_cancellation_token().is_cancelled,
        )
        set_confirmer(self._confirmer)

    def _post_action_confirm(self, request, decide) -> bool:
        """BlockingConfirmer's show(): called on the worker thread."""
        if threading.get_ident() == self._ui_thread_id:
            return False   # waiting on the UI thread would freeze the UI until the timeout
        # post_message is thread-safe and never blocks (call_from_thread would
        # wait with no timeout); False means the app is closing.
        return self.post_message(ConfirmActionRequest(request, decide))

    def on_confirm_action_request(self, msg: ConfirmActionRequest) -> None:
        from ..security.permission import APPROVED, DENIED
        request, decide = msg.request, msg.decide
        screen = ActionConfirmScreen(request)
        self._action_confirms[request.request_id] = screen

        def _after(allowed) -> None:
            self._action_confirms.pop(request.request_id, None)
            decide(APPROVED if allowed is True else DENIED)

        self.push_screen(screen, _after)

    # AppFocus/AppBlur come only from a terminal that reports focus changes
    # (DECSET 1004; Textual's Windows driver ignores the console's own
    # FOCUS_EVENT records). Until one has come the dialogs take keys only for
    # "Allow once" (ActionConfirmScreen.CLICK_HINT). They reach only the App:
    # the dialogs also watch app_focus, but an AppFocus that does not change
    # it (no AppBlur came first) would not reach them that way.
    def on_app_focus(self, event: events.AppFocus) -> None:
        self.focus_reports_seen = True
        self._disarm_action_confirms()       # before the log line: the guard must not depend on it
        print("[TUI] app focus regained")

    def on_app_blur(self, event: events.AppBlur) -> None:
        self.focus_reports_seen = True
        self._disarm_action_confirms()
        print("[TUI] app focus lost")

    def _disarm_action_confirms(self) -> None:
        for screen in list(self._action_confirms.values()):
            try:
                screen.disarm()
            except Exception:
                pass

    def on_confirm_action_close(self, msg: ConfirmActionClose) -> None:
        screen = self._action_confirms.pop(msg.request_id, None)
        if screen is None:
            return
        if self.screen is screen:
            screen.dismiss(None)   # the late "deny" is ignored: the worker already decided
        else:
            # Screen.dismiss pops the TOP screen, which is another one now
            # (e.g. /done's dialog); close this one when it is shown again.
            screen.expired = True

    def on_agent_print(self, msg: AgentPrint) -> None:
        try:
            self.query_one(TracePane).write_agent_print(msg.line)
        except Exception:
            pass

    # ── Worker thread ─────────────────────────────────────────────────────────

    def _start_worker(self) -> None:
        self._worker = threading.Thread(
            target=self._agent_worker, daemon=True, name="MeiWorker"
        )
        self._worker.start()

    def _agent_worker(self) -> None:
        """
        Single long-lived worker — serializes all commands.
        Catches every exception to keep the TUI alive.
        """
        import time as _time

        from ..action.context import ExecutionContext
        from ..core.pipeline import process_user_command
        from ..memory.graph.episodic import write_episode
        from ..memory.working import get_working_memory

        while True:
            cmd = self._cmd_queue.get()
            if cmd is None:
                break  # shutdown

            # ── Teaching save sentinel ────────────────────────────────────
            if isinstance(cmd, tuple) and cmd[0] == "__teach_save__":
                _, name, steps = cmd
                try:
                    from ..memory.graph.stability import score_episode
                    stability_score = score_episode(steps)
                    write_episode(
                        execution_id=f"teach_{int(_time.time() * 1000)}",
                        session_id=get_working_memory()._session_id or "teach",
                        intent={
                            "raw_command": name,
                            "action": "taught",
                            "target": None,
                        },
                        step_results=[
                            {
                                "action": s["action"],
                                "parameters": s["parameters"],
                                "success": True,
                                "duration_ms": 0,
                                "data": {},
                                "method_used": "taught",
                                "step_description": s["action"],
                                "step_domain": "taught",
                                "step_expected_output": "",
                            }
                            for s in steps
                        ],
                        success=True,
                        duration_ms=0,
                        stability_score=stability_score,
                    )
                    emit(
                        EventType.MEMORY_STORED,
                        source="Teaching",
                        name=name,
                        steps=len(steps),
                    )
                except Exception as e:
                    emit(EventType.ERROR, source="Teaching", error=str(e))
                continue

            # ── Regular command ───────────────────────────────────────────
            try:
                from ..action.executor import get_executor
                executor = get_executor()
                get_cancellation_token().reset()
                
                ctx = getattr(executor, '_current_context', None)
                if not ctx:
                    ctx = ExecutionContext.empty()
                    sid = get_working_memory()._session_id
                    if sid:
                        ctx.set_variable("session_id", sid)
                    executor._current_context = ctx
                    
                process_user_command(cmd, ctx)
            except Exception:
                emit(EventType.ERROR, source="Worker", error=traceback.format_exc())
                # Worker stays alive — ready for next command

    # ── Input handling ────────────────────────────────────────────────────────

    def on_input_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        event.input.value = ""
        if not text:
            return

        if text.startswith("/"):
            self._handle_slash(text)
        else:
            if self._worker and not self._worker.is_alive():
                self._show_error("Worker crashed — use [bold]/restart[/bold] to recover.")
                return
            self._cmd_queue.put(text)

    def _handle_slash(self, cmd: str) -> None:
        trace = self.query_one(TracePane)
        parts = cmd.split(None, 1)
        verb  = parts[0].lower()
        arg   = parts[1] if len(parts) > 1 else ""

        if verb == "/help":
            trace.write(
                "[bold]Commands:[/bold]\n"
                "  /teach [name]   Start recording a workflow\n"
                "  /done           Stop recording and save\n"
                "  /query [cypher] Run a Kùzu query (live)\n"
                "  /tools          List registered tools\n"
                "  /memory         Show memory stats\n"
                "  /graph          Export memory graph to HTML and open it\n"
                "  /wipe           Wipe the Kùzu database\n"
                "  /restart        Restart the agent worker\n"
                "  /clear          Clear this trace pane\n"
                "  Esc             Cancel current execution\n"
                "  Ctrl+Q          Quit"
            )

        elif verb == "/teach":
            if not arg:
                trace.write("[red]Usage: /teach <workflow name>[/red]")
            elif self._teaching_name is not None:
                trace.write(
                    f"[yellow]Already recording [bold]{self._teaching_name!r}[/bold]. "
                    "Use /done first.[/yellow]"
                )
            else:
                self._start_teaching(arg)

        elif verb == "/done":
            if self._teaching_name is None:
                trace.write("[yellow]/done — not currently recording.[/yellow]")
            elif not self._teaching_steps:
                trace.write("[yellow]No steps recorded yet. Demonstrate actions first.[/yellow]")
            else:
                name  = self._teaching_name
                steps = list(self._teaching_steps)
                self._stop_teaching()
                self._confirm_teach_save(name, steps)

        elif verb == "/query":
            if not arg:
                trace.write("[red]Usage: /query <cypher>[/red]")
            else:
                self._run_query(arg)

        elif verb == "/tools":
            from ..action.executor import get_executor
            tools = get_executor().list_actions()
            trace.write("[bold]Tools:[/bold]  " + "  ".join(tools))

        elif verb == "/memory":
            self._show_memory_stats()

        elif verb == "/wipe":
            self._confirm_wipe()

        elif verb == "/restart":
            self._restart_worker()
            
        elif verb == "/graph":
            try:
                from .graph_export import export_graph
                path = export_graph()
                trace.write(f"[bold green]Graph exported and opened:[/bold green] {path}")
            except Exception as e:
                trace.write(f"[bold red]Failed to export graph:[/bold red] {e}")

        elif verb in ("/clear", "/cl"):
            trace.clear()

        elif verb in ("/status", "/refresh"):
            pass  # panes update from events; this is informational only

        else:
            trace.write(
                f"[red]Unknown command: {cmd}[/red]  "
                "Type [bold]/help[/bold] for a list."
            )

    # ── Teaching mode ─────────────────────────────────────────────────────────

    def _start_teaching(self, name: str) -> None:
        self._teaching_name  = name
        self._teaching_steps = []

        def _capture(event) -> None:
            self._teaching_steps.append({
                "action":     event.data.get("action"),
                "parameters": event.data.get("parameters", {}),
            })

        self._teaching_subscriber = _capture
        subscribe(EventType.PLAN_STEP_COMPLETED, _capture)

        self.query_one(TracePane).write(
            f"[yellow bold]● REC[/yellow bold]  Recording [bold]{name!r}[/bold] — "
            "demonstrate the workflow, then type [bold]/done[/bold]"
        )

    def _stop_teaching(self) -> None:
        if self._teaching_subscriber is not None:
            get_event_bus().unsubscribe(
                EventType.PLAN_STEP_COMPLETED, self._teaching_subscriber
            )
            self._teaching_subscriber = None
        self._teaching_name  = None
        self._teaching_steps = []

    def _confirm_teach_save(self, name: str, steps: list) -> None:
        """Show the captured steps before committing them to memory — a
        recorded episode should not silently become a trusted, replayable
        procedure without the user seeing what was actually captured."""
        from textual.screen import ModalScreen
        from textual.widgets import Button, Label, Static
        from rich.markup import escape

        lines = [f"{i+1}. {s.get('action')}({s.get('parameters', {})})" for i, s in enumerate(steps)]
        preview = "\n".join(escape(line) for line in lines[:12])
        if len(lines) > 12:
            preview += f"\n... and {len(lines) - 12} more"

        class TeachConfirm(ModalScreen):
            CSS = """
            TeachConfirm { align: center middle; }
            #dialog {
                background: $surface;
                border: thick $accent;
                padding: 2 4;
                width: 72;
                height: auto;
            }
            #q { margin-bottom: 1; }
            #steps { margin-bottom: 1; color: $text-muted; }
            """

            def compose(self) -> ComposeResult:
                with Vertical(id="dialog"):
                    yield Label(f"Save workflow [bold]{escape(name)!r}[/bold] "
                                f"with {len(steps)} step(s)?", id="q")
                    yield Static(preview or "(no steps)", id="steps")
                    yield Button("Save", variant="success", id="yes")
                    yield Button("Discard", variant="error", id="no")

            def on_button_pressed(self, event: Button.Pressed) -> None:
                self.dismiss(event.button.id == "yes")

        def _after(confirmed: bool) -> None:
            trace = self.query_one(TracePane)
            if confirmed:
                self._cmd_queue.put(("__teach_save__", name, steps))
                trace.write(f"[green]Saving [bold]{name!r}[/bold] with {len(steps)} step(s)...[/green]")
            else:
                trace.write(f"[yellow]Discarded recording [bold]{name!r}[/bold].[/yellow]")

        self.push_screen(TeachConfirm(), _after)
        self._teaching_name  = None
        self._teaching_steps = []

    # ── Live Kùzu query ───────────────────────────────────────────────────────

    def _run_query(self, cypher: str) -> None:
        trace = self.query_one(TracePane)
        try:
            from rich.markup import escape
            from rich.table import Table

            from ..memory.graph.connection import get_kuzu_connection

            rows = get_kuzu_connection().execute(cypher)
            if not rows:
                trace.write("[dim](no results)[/dim]")
                return

            table = Table(show_header=True, header_style="bold cyan", box=None)
            for col in rows[0].keys():
                table.add_column(str(col))
            for row in rows[:50]:
                table.add_row(*[escape(str(v)) for v in row.values()])
            trace.write(table)
        except Exception as e:
            trace.write(f"[red]Query error: {e}[/red]")

    # ── Memory stats ──────────────────────────────────────────────────────────

    def _show_memory_stats(self) -> None:
        trace = self.query_one(TracePane)
        try:
            from ..memory.graph.connection import get_kuzu_connection

            conn  = get_kuzu_connection()
            stats = {}
            for tbl, label in [
                ("Goal",         "Goals"),
                ("Action",       "Actions"),
                ("Session",      "Sessions"),
                ("ElementCache", "Elements"),
                ("Preference",   "Preferences"),
            ]:
                try:
                    r = conn.execute(f"MATCH (n:{tbl}) RETURN count(n) AS c")
                    stats[label] = r[0]["c"] if r else 0
                except Exception:
                    stats[label] = "?"
            line = "  ".join(f"[bold]{v}[/bold] {k}" for k, v in stats.items())
            trace.write(f"[cyan]Memory:[/cyan]  {line}")
        except Exception as e:
            trace.write(f"[red]Memory stats error: {e}[/red]")

    # ── /wipe ─────────────────────────────────────────────────────────────────

    def _confirm_wipe(self) -> None:
        from textual.screen import ModalScreen
        from textual.widgets import Button, Label

        class WipeConfirm(ModalScreen):
            # Cancel gets the focus and Esc cancels, so an extra Enter right
            # after /wipe (a double tap, key repeat) never wipes. Without
            # AUTO_FOCUS, Textual focused the first button, "Yes, wipe", and
            # since 1a-g3 the wipe really deletes the memory (1a-g review).
            AUTO_FOCUS = "#no"
            BINDINGS = [Binding("escape", "cancel_wipe", "Cancel", show=True)]
            CSS = """
            WipeConfirm { align: center middle; }
            #dialog {
                background: $surface;
                border: thick $error;
                padding: 2 4;
                width: 52;
                height: auto;
            }
            #q { margin-bottom: 1; text-align: center; }
            """

            def compose(self) -> ComposeResult:
                with Vertical(id="dialog"):
                    yield Label(
                        "⚠  Wipe the entire Kùzu database?\nThis cannot be undone.",
                        id="q",
                    )
                    yield Button("Yes, wipe", variant="error",   id="yes")
                    yield Button("Cancel",    variant="primary",  id="no")

            # Screen.dismiss pops the TOP screen: a press queued before this
            # one closed must not pop the main screen.
            def on_button_pressed(self, event: Button.Pressed) -> None:
                if self.is_active:
                    self.dismiss(event.button.id == "yes")

            def action_cancel_wipe(self) -> None:
                if self.is_active:
                    self.dismiss(False)

        def _after(confirmed: bool) -> None:
            if confirmed:
                self._do_wipe()

        self.push_screen(WipeConfirm(), _after)

    def _do_wipe(self) -> None:
        trace = self.query_one(TracePane)

        # 1. Signal cancel
        get_cancellation_token().cancel()

        # 2. Stop worker — clear queue first, then send sentinel
        if self._worker and self._worker.is_alive():
            try:
                while True:
                    self._cmd_queue.get_nowait()
            except queue.Empty:
                pass
            self._cmd_queue.put(None)
            self._worker.join(timeout=1.0)

            if self._worker.is_alive():
                trace.write(
                    "[red]Worker still running (stuck in LLM call).[/red]  "
                    "Press [bold]Esc[/bold] to cancel first, then retry [bold]/wipe[/bold]."
                )
                return

        from rich.markup import escape

        # 3. Close the Kùzu connection and its Database, which holds the lock
        # on the files (dropping the singleton left that to the GC).
        try:
            from ..memory.graph.connection import close_kuzu_connection
            close_kuzu_connection()
            import gc
            gc.collect()
        except Exception as e:
            trace.write(f"[yellow]Warning: Kùzu close: {escape(str(e))}[/yellow]")

        # 4. Delete the database the connection opened (MEI_KUZU_DIR when set,
        # else kuzu.database_path) and the files Kùzu keeps beside it. Since
        # Kùzu 0.11 it is one file, and shutil.rmtree(ignore_errors=True)
        # deleted nothing while this still said "Wiped" (1a-g3, N6).
        from ..core.config import kuzu_database_path

        db_path = kuzu_database_path()
        try:
            from ..memory.graph.connection import delete_kuzu_database
            left = delete_kuzu_database(db_path)
        except Exception as e:
            left = [f"{db_path} ({e})"]
        if left:
            # Not re-initialised: a new database beside a leftover .wal could
            # take the old contents back.
            trace.write(f"[red]Wipe incomplete, still there: {escape(', '.join(left))}[/red]  "
                        "Close anything else that uses the memory (e.g. /graph, a harness run), then "
                        "retry [bold]/wipe[/bold]; [bold]/restart[/bold] goes on without wiping.")
            return
        trace.write(f"[green]Wiped {escape(str(db_path))}[/green]")

        # 5. Re-bootstrap schema
        try:
            import Mei.memory.graph as _graph_mod
            # init_graph() no-ops once bootstrapped — reset so the schema is re-applied
            _graph_mod._bootstrapped = False
            _graph_mod.init_graph()
            if not _graph_mod._bootstrapped:
                raise RuntimeError("init_graph() did not complete (see console)")
            trace.write("[green]Kùzu re-initialized.[/green]")
        except Exception as e:
            trace.write(f"[red]Re-bootstrap failed: {e}[/red]")

        # 6. Fresh worker
        self._start_worker()

    # ── /restart ──────────────────────────────────────────────────────────────

    def _restart_worker(self) -> None:
        trace = self.query_one(TracePane)
        if self._worker and self._worker.is_alive():
            trace.write(
                "[yellow]Worker still running.[/yellow]  "
                "Press [bold]Esc[/bold] to cancel, then retry [bold]/restart[/bold]."
            )
            return
        trace.write("[cyan]Restarting agent worker...[/cyan]")
        self._start_worker()
        trace.write("[green]Worker restarted.[/green]")

    # ── Actions ───────────────────────────────────────────────────────────────

    def action_cancel_execution(self) -> None:
        """Escape — soft-cancel current execution."""
        get_cancellation_token().cancel()
        self.query_one(PipelinePane)._status = "CANCELLING"
        self.query_one(PipelinePane).refresh()
        self.query_one(TracePane).write("[yellow]◼ Cancelling...[/yellow]")

    def action_clear_trace(self) -> None:
        self.query_one(TracePane).clear()

    def _show_error(self, msg: str) -> None:
        try:
            self.query_one(TracePane).write(f"[red]{msg}[/red]")
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    MeiTUI().run()


if __name__ == "__main__":
    main()
