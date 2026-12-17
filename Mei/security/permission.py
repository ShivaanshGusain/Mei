"""Permission gate for destructive tool calls (Phase 1a.5).

A "confirm" argument written by the model is never consent. A destructive call
runs only when the user allowed that exact call, once, in a dialog:
PlanExecutor.execute_single_action calls gate_call() after it has resolved the
paths and validated the call, and before the tool runs. Planned steps, healing
and both memory-replay tiers all go through it.

Asked about (describe_if_gated):
  - delete_path, terminate_app, run_shell_command, start_background_process:
    always;
  - write_to_file with mode write/overwrite on an existing, non-empty file.
rename_or_move and download_file are not asked about: since 1a.3/1a.4 they
never replace an existing file or folder (they fail with destination_exists),
so a dialog would only announce a replacement that then does not happen.
terminate_app on Mei's own process, or on the program that started it, is
refused without asking (protected_process_refusal).

A confirmer is a callable that gets a ConfirmationRequest and returns a
decision string. Only the exact string "approved" lets the call run, and an
approval is used once and never stored. The TUI registers one (a
BlockingConfirmer around its dialog) with set_confirmer(). With none registered
(headless mode, the harness) every gated call is refused with error_code
"needs_confirmation" and the tool never runs. Nothing approves automatically.

Pure Python (stdlib; psutil only best effort, for process names), so it is
cheap to import from any thread and can be unit-tested on any OS.
"""
import json
import math
import os
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

# Decisions a confirmer returns. Only APPROVED allows the call.
APPROVED = "approved"
DENIED = "denied"
TIMEOUT = "timeout"
CANCELLED = "cancelled"
UNAVAILABLE = "unavailable"
# Not an answer: the gate's decision when an approval is void because the
# target changed while the dialog was open (CONFIRMATION_RECEIVED carries it).
STALE = "stale"

# ActionResult.error_code for a call the user did not allow. The planner and
# Tier-1 replay stop the command on these, and they don't count against a
# remembered goal: the user said no; the stored procedure did not break.
NEEDS_CONFIRMATION = "needs_confirmation"
CONFIRMATION_DENIED = "confirmation_denied"
CONFIRMATION_TIMEOUT = "confirmation_timeout"
CONFIRMATION_STALE = "confirmation_stale"
USER_DECISION_CODES = frozenset({NEEDS_CONFIRMATION, CONFIRMATION_DENIED,
                                 CONFIRMATION_TIMEOUT, CONFIRMATION_STALE})
# Refused without asking: the call would end Mei itself. Not the user's decision.
PROTECTED_PROCESS = "protected_process"

TIMEOUT_ENV = "MEI_CONFIRM_TIMEOUT_S"
DEFAULT_TIMEOUT_S = 60.0
MIN_TIMEOUT_S = 5.0
MAX_TIMEOUT_S = 600.0

# Tools that can be asked about. If describing one of these fails, the call is
# still asked about (fail closed) instead of running unasked.
GATED_TOOLS = frozenset({"delete_path", "terminate_app", "run_shell_command",
                         "start_background_process", "write_to_file"})

# Arguments through which the model used to give its own consent; episodes
# stored before 1a.5 still carry them. Dropped wherever stored or model-made
# parameters enter: the executor, Tier-2 step hints, the training exporter.
MODEL_CONSENT_KEYS: Dict[str, Tuple[str, ...]] = {"delete_path": ("confirm",)}


def strip_model_consent(tool: str, params: Any) -> Any:
    """Remove model-produced consent keys from params in place; returns params."""
    if isinstance(params, dict):
        for key in MODEL_CONSENT_KEYS.get(tool, ()):
            params.pop(key, None)
    return params


def confirm_timeout_s() -> float:
    """MEI_CONFIRM_TIMEOUT_S, clamped to 5..600 s; 60 s when unset or not a number."""
    raw = os.environ.get(TIMEOUT_ENV, "").strip()
    if not raw:
        return DEFAULT_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TIMEOUT_S
    if math.isnan(value):
        return DEFAULT_TIMEOUT_S
    return min(max(value, MIN_TIMEOUT_S), MAX_TIMEOUT_S)


@dataclass(frozen=True)
class ConfirmationRequest:
    """One gated call, exactly as it would run (paths already resolved)."""
    tool: str
    params: Dict[str, Any]
    summary: str
    details: Tuple[str, ...] = ()
    timeout_s: float = DEFAULT_TIMEOUT_S
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])


@dataclass
class Refusal:
    error_code: str
    error: str
    data: Dict[str, Any]


Confirmer = Callable[[ConfirmationRequest], str]
_confirmer: Optional[Confirmer] = None


def set_confirmer(fn: Optional[Confirmer]) -> Optional[Confirmer]:
    """Register the process-wide confirmer (None: nobody can be asked); returns the previous one."""
    global _confirmer
    previous, _confirmer = _confirmer, fn
    return previous


def get_confirmer() -> Optional[Confirmer]:
    return _confirmer


def _process_name(pid: int) -> str:
    """The process's name (e.g. 'notepad.exe'), or '' when it can't be read."""
    try:
        import psutil
        return psutil.Process(pid).name()
    except Exception:
        return ""


def _norm_process_name(name: Any) -> str:
    """The form ProcessManager matches names in: lower case, with '.exe'."""
    n = str(name or "").lower().strip()
    return n if not n or n.endswith(".exe") else n + ".exe"


def _as_pid(value: Any) -> Optional[int]:
    """terminate_app's pid as terminate_app_execute reads it (None: it uses app_name)."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _protected(error: str, **data) -> Refusal:
    return Refusal(PROTECTED_PROCESS, error, {"permission": {"decision": "blocked", **data}})


def protected_process_refusal(tool: str, params: Any) -> Optional[Refusal]:
    """A Refusal when terminate_app would end Mei's own process or the one that started it.

    By pid (which wins over app_name, as in terminate_app_execute): Mei's own
    PID or its parent's. By app_name: a name that Mei's own process, its
    executable or its parent runs as, since terminate_app ends every process
    with that name.
    """
    if tool != "terminate_app" or not isinstance(params, dict):
        return None
    own, parent = os.getpid(), os.getppid()
    pid = _as_pid(params.get("pid"))
    if pid is not None:
        if pid in (own, parent):
            who = "Mei's own process" if pid == own else "the program that started Mei"
            return _protected(f"Not done: PID {pid} is {who}, and Mei never ends itself. "
                              f"The user can stop Mei by closing its window or pressing Ctrl+Q.",
                              pid=pid)
        return None
    name = _norm_process_name(params.get("app_name"))
    if not name:
        return None
    candidates = (
        (own, "Mei itself", {_norm_process_name(Path(sys.executable).name),
                             _norm_process_name(_process_name(own))}),
        (parent, "the program that started Mei", {_norm_process_name(_process_name(parent))}),
    )
    for pid_, who, names in candidates:
        if name in names - {""}:
            shown = str(params.get("app_name")).strip()
            return _protected(f"Not done: '{shown}' is the name {who} runs as (PID {pid_}), so "
                              f"closing every '{shown}' process would end Mei too. To end one other "
                              f"process with that name, give its pid instead of app_name.",
                              app_name=shown, pid=pid_)
    return None


def describe_if_gated(tool: str, params: Any, cwd: Optional[str] = None
                      ) -> Optional[Tuple[str, Tuple[str, ...]]]:
    """None when the call needs no approval, else (summary, details).

    The summary names the effect and its exact target; it is what the user
    approves, and an approval is void if it changes before the call runs.
    The details are information only.
    """
    p = params if isinstance(params, dict) else {}
    if tool == "delete_path":
        path = Path(str(p.get("path", "")))
        kind = "folder" if path.is_dir() else "file"
        return f"Delete the {kind} {path} (it goes to the Recycle Bin)", ()
    if tool == "terminate_app":
        pid = _as_pid(p.get("pid"))
        if pid is not None:
            # A stored PID may be stale: show what it is now.
            name = _process_name(pid) or "(name unknown)"
            return f"End the process {name} (PID {pid}). Unsaved work in it is lost.", ()
        name = str(p.get("app_name", "")).strip()
        return f"Close every running '{name}' process. Unsaved work in it is lost.", ()
    if tool in ("run_shell_command", "start_background_process"):
        verb = "Run" if tool == "run_shell_command" else "Start in the background"
        return (f"{verb} the command: {str(p.get('command', '')).strip()}",
                (f"Folder: {cwd or os.getcwd()}",))
    if tool == "write_to_file":
        path = Path(str(p.get("path", "")))
        if p.get("mode", "append") in ("write", "overwrite") and path.is_file():
            size = path.stat().st_size
            if size > 0:
                return (f"Replace the whole content of {path}",
                        (f"It holds {size} bytes now; they are not kept.",))
        return None
    return None


def _describe(tool: str, params: Any, cwd: Optional[str]):
    """describe_if_gated, failing closed: a gated tool whose target can't be
    checked is still asked about, with a summary that is the same every time."""
    try:
        return describe_if_gated(tool, params, cwd)
    except Exception as e:
        if tool not in GATED_TOOLS:
            return None
        return (f"{tool} with {json.dumps(params, sort_keys=True, default=str)}",
                (f"(Mei could not check the target: {type(e).__name__}: {e})",))


_REFUSALS = {
    UNAVAILABLE: (NEEDS_CONFIRMATION,
                  "Not done: '{s}' needs your approval, and this run has no window to ask in "
                  "(only the TUI can ask)."),
    TIMEOUT: (CONFIRMATION_TIMEOUT,
              "Not done: no answer within {t:.0f} s to '{s}', so it was not allowed."),
    CANCELLED: (CONFIRMATION_DENIED, "Not done: cancelled before you answered '{s}'."),
}
_DECLINED = (CONFIRMATION_DENIED, "Not done: you declined '{s}'.")


def _notify(notify, event_name: str, **data) -> None:
    if notify is None:
        return
    try:
        notify(event_name, **data)
    except Exception:
        pass


class _Deciding:
    """Counts gate_call()s between asking and reporting the decision. The TUI
    waits for them as it exits (wait_for_decisions), so a decision that its
    closing ends is reported, and logged by the executor, before the process
    can end: the worker thread that asked is a daemon (Phase 1a-f)."""

    def __init__(self) -> None:
        self._count = 0
        self._cond = threading.Condition()

    def __enter__(self) -> None:
        with self._cond:
            self._count += 1

    def __exit__(self, *exc_info) -> None:
        with self._cond:
            self._count -= 1
            self._cond.notify_all()

    def wait_idle(self, timeout_s: float) -> bool:
        with self._cond:
            return self._cond.wait_for(lambda: self._count == 0, timeout_s)


_deciding = _Deciding()


def wait_for_decisions(timeout_s: float) -> bool:
    """Wait until no gate_call() is between asking and reporting its decision
    (CONFIRMATION_RECEIVED delivered). True if none is left, False if one
    still was after timeout_s."""
    return _deciding.wait_idle(timeout_s)


def gate_call(tool: str, params: Any, *, cwd: Optional[str] = None,
              confirmer: Optional[Confirmer] = None,
              notify: Optional[Callable[..., None]] = None) -> Optional[Refusal]:
    """None if the call may run now, else the Refusal to return instead of running it.

    notify(event_name, **data) is told CONFIRMATION_NEEDED before asking and
    CONFIRMATION_RECEIVED once the outcome is known, with decision = the
    answer, or STALE for an approval that the target change made void, and
    error_code = the refusal's (None when allowed); the executor writes every
    decision to the run log from it. Its errors are ignored.
    """
    blocked = protected_process_refusal(tool, params)
    if blocked is not None:
        return blocked
    need = _describe(tool, params, cwd)
    if need is None:
        return None
    summary, details = need
    request = ConfirmationRequest(tool, json.loads(json.dumps(params, default=str)), summary,
                                  tuple(details), confirm_timeout_s())
    with _deciding:   # until CONFIRMATION_RECEIVED has been delivered
        return _ask(tool, params, cwd, confirmer, notify, request)


def _ask(tool: str, params: Any, cwd: Optional[str], confirmer: Optional[Confirmer],
         notify: Optional[Callable[..., None]], request: ConfirmationRequest) -> Optional[Refusal]:
    """gate_call's question: CONFIRMATION_NEEDED, the answer, CONFIRMATION_RECEIVED."""
    summary = request.summary
    _notify(notify, "CONFIRMATION_NEEDED", action=tool, parameters=request.params, summary=summary,
            details=list(request.details), request_id=request.request_id, timeout_s=request.timeout_s)
    fn = confirmer if confirmer is not None else get_confirmer()
    if fn is None:
        decision = UNAVAILABLE
    else:
        try:
            decision = fn(request)
        except Exception:
            decision = UNAVAILABLE
    if type(decision) is not str:
        decision = "invalid"   # True, None, ... are not an approval
    refusal = None
    if decision == APPROVED:
        # The approval covers what the user saw. If the target changed while
        # the dialog was open (a file became a folder, a file appeared), it is void.
        again = _describe(tool, params, cwd)
        if again is not None and again[0] != summary:
            refusal = Refusal(CONFIRMATION_STALE,
                              f"Not done: the target changed while waiting for your answer. You allowed "
                              f"'{summary}', but now it would be '{again[0]}'.",
                              {"permission": {"decision": STALE, "summary": summary,
                                              "request_id": request.request_id}})
    else:
        code, text = _REFUSALS.get(decision, _DECLINED)
        refusal = Refusal(code, text.format(s=summary, t=request.timeout_s),
                          {"permission": {"decision": decision, "summary": summary,
                                          "request_id": request.request_id}})
    _notify(notify, "CONFIRMATION_RECEIVED", action=tool, summary=summary,
            request_id=request.request_id,
            decision=APPROVED if refusal is None else refusal.data["permission"]["decision"],
            error_code=None if refusal is None else refusal.error_code)
    return refusal


class BlockingConfirmer:
    """A synchronous confirmer around an asynchronous dialog.

    The executor asks from the worker thread and blocks here; the UI shows the
    dialog on its own thread and answers through decide(value), which only the
    first answer wins. show(request, decide) -> bool puts the dialog up without
    blocking (False: it can't). close(request) takes it down after a timeout or
    cancel. One dialog at a time.
    """

    def __init__(self, show: Callable[[ConfirmationRequest, Callable[[str], bool]], bool],
                 close: Optional[Callable[[ConfirmationRequest], None]] = None,
                 is_cancelled: Optional[Callable[[], bool]] = None,
                 poll_s: float = 0.2) -> None:
        self._show = show
        self._close = close or (lambda request: None)
        self._is_cancelled = is_cancelled or (lambda: False)
        self._poll_s = poll_s
        self._serial = threading.Lock()
        self._closed = False
        self._pending: Optional[Callable[[str], bool]] = None

    def _cancelled(self) -> bool:
        try:
            return bool(self._is_cancelled())
        except Exception:
            return False

    def __call__(self, request: ConfirmationRequest) -> str:
        with self._serial:
            done, box, lock = threading.Event(), [], threading.Lock()

            def decide(value: str) -> bool:
                with lock:
                    if box:
                        return False
                    box.append(value)
                done.set()
                return True

            self._pending = decide
            try:
                # Checked after _pending is set, so a close() racing with this
                # call either is seen here or resolves the wait below.
                if self._closed:
                    return UNAVAILABLE
                if self._cancelled():
                    return CANCELLED
                try:
                    shown = bool(self._show(request, decide))
                except Exception:
                    shown = False
                if not shown:
                    decide(UNAVAILABLE)
                deadline = time.monotonic() + request.timeout_s
                ended_by_us = False
                while not done.is_set():
                    if self._cancelled():
                        ended_by_us = decide(CANCELLED)
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        ended_by_us = decide(TIMEOUT)
                        break
                    done.wait(min(self._poll_s, remaining))
                if ended_by_us:
                    try:
                        self._close(request)
                    except Exception:
                        pass
                return box[0]
            finally:
                self._pending = None

    def close(self) -> None:
        """No more dialogs (the UI is going away); a pending one ends as UNAVAILABLE."""
        self._closed = True
        pending = self._pending
        if pending is not None:
            pending(UNAVAILABLE)
