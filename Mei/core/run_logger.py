"""
Central run logger.

Captures EVERYTHING — stdout, stderr, and uncaught exceptions in the main
thread AND background threads (the TUI/headless worker thread) — into one
timestamped file per run, regardless of whether Mei is running in the TUI or
headless. The TUI already redirects sys.stdout/stderr into the trace pane
(TUIPrintCapture), which means a plain `> file.txt` shell redirect on the
process doesn't capture what the trace pane shows — Python's print() no
longer touches the real OS-level stdout once that reassignment happens. This
module solves that by wrapping whatever sys.stdout/stderr already are with a
"tee" that also appends to a file, so the existing behavior (trace pane
rendering, or plain console output in headless) is unchanged and everything
also lands in logs/run_<timestamp>.log.

Usage: call install_run_logging() once at startup, AFTER any other
sys.stdout/sys.stderr reassignment (e.g. after TUIPrintCapture is installed
in tui.py's on_mount) so this wraps the final stream, not one that then gets
overwritten.

logs/ is relative to the working directory; MEI_LOG_DIR moves it (Phase
1a-f6: the tests point it into each test's temporary folder). The execution
logger (Mei/action/debug/logger.py) writes its execution_*.json there too.
Mei's memory database has the same kind of override, MEI_KUZU_DIR (read on
every call by Mei/core/config.py's kuzu_database_path; never saved to
config.yaml).
"""
from __future__ import annotations

import atexit
import faulthandler
import os
import sys
import threading
import traceback
from datetime import datetime
from pathlib import Path
from typing import Optional, TextIO

_log_file: Optional[TextIO] = None
_log_path: Optional[Path] = None
_stacks_file: Optional[TextIO] = None
_stacks_path: Optional[Path] = None
# faulthandler.enable()'s file: open, and referenced here, for the whole
# process (faulthandler writes to its file descriptor when Python crashes).
_crash_file: Optional[TextIO] = None
_crash_path: Optional[Path] = None


def _open_log_file() -> TextIO:
    global _log_file, _log_path
    if _log_file is not None:
        return _log_file
    log_dir = logs_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    _log_path = log_dir / f"run_{timestamp}.log"
    _log_file = open(_log_path, "a", encoding="utf-8", buffering=1)  # line-buffered
    return _log_file


class _TeeWriter:
    """Writes to an underlying stream AND appends to the run log file."""

    def __init__(self, underlying, log_file: TextIO):
        self._underlying = underlying
        self._log_file = log_file

    def write(self, text: str) -> int:
        try:
            self._log_file.write(text)
        except Exception:
            pass
        return self._underlying.write(text)

    def flush(self) -> None:
        try:
            self._log_file.flush()
        except Exception:
            pass
        try:
            self._underlying.flush()
        except Exception:
            pass

    def __getattr__(self, name):
        # Delegate anything else (fileno, isatty, encoding, ...) to the
        # underlying stream, so code that pokes at sys.stdout beyond
        # write/flush (fairly common) keeps working.
        return getattr(self._underlying, name)


def _log_exception(exc_type, exc_value, exc_tb, thread_name: str = "MainThread") -> None:
    log_file = _open_log_file()
    try:
        log_file.write(f"\n--- UNCAUGHT EXCEPTION in {thread_name} ---\n")
        traceback.print_exception(exc_type, exc_value, exc_tb, file=log_file)
        log_file.flush()
    except Exception:
        pass


def install_run_logging(stack_dump_interval: float = 20.0) -> Path:
    """
    Wraps sys.stdout/sys.stderr so everything printed also lands in
    logs/run_<timestamp>.log, and installs exception hooks so uncaught errors
    in the main thread AND background threads are captured there too — even
    if the process or the TUI itself dies before you can read the console.

    With MEI_STACK_DUMPS=1 (off by default; run_and_watch.ps1 sets it for
    the Mei it launches) it also starts a periodic
    `faulthandler.dump_traceback_later()`: every `stack_dump_interval`
    seconds, the exact stack of EVERY thread is written to
    logs/run_<timestamp>_stacks.log. This runs inside the process itself —
    no external tool, no attach/admin-rights concerns the way py-spy can hit
    on Windows — so if the process hangs, the last dump before it went quiet
    shows exactly which line every thread was on, automatically, with zero
    extra steps at debug time. A periodic snapshot isn't proof of a hang by
    itself (a long model load will legitimately show up in a few dumps in a
    row) — it's evidence to read alongside the regular log, not a verdict.
    It is opt-in because the dumper reads other threads' frames without the
    GIL, and both native TUI crashes on 2026-12-16 (python311.dll 0xc0000005,
    same offset) happened while it was writing (Phase 1a-f2, F6).

    Always on: `faulthandler.enable(all_threads=False)` writes the Python
    stack of the thread that crashed natively (access violation, abort, ...)
    to logs/run_<timestamp>_crash.log, a file of its own that stays open for
    the whole process and is removed at exit when nothing was written to it.
    Only the faulting thread: walking every thread without the GIL is what
    the periodic dumper was doing when Mei crashed (F6). On Windows
    faulthandler also writes there for an access violation that something
    then handled (a first-chance exception) and the run went on, so a
    non-empty crash log is a lead, not proof of a crash.

    Returns the log file path. Safe to call more than once (reuses the same
    files for the process's lifetime).
    """
    global _stacks_file, _stacks_path
    log_file = _open_log_file()

    if not isinstance(sys.stdout, _TeeWriter):
        sys.stdout = _TeeWriter(sys.stdout, log_file)
    if not isinstance(sys.stderr, _TeeWriter):
        sys.stderr = _TeeWriter(sys.stderr, log_file)

    def _excepthook(exc_type, exc_value, exc_tb):
        _log_exception(exc_type, exc_value, exc_tb, "MainThread")
        sys.__excepthook__(exc_type, exc_value, exc_tb)
    sys.excepthook = _excepthook

    def _thread_excepthook(args) -> None:
        name = args.thread.name if args.thread else "UnknownThread"
        _log_exception(args.exc_type, args.exc_value, args.exc_traceback, name)
        threading.__excepthook__(args)
    threading.excepthook = _thread_excepthook

    if stack_dumps_enabled() and _stacks_file is None and _log_path is not None:
        _stacks_path = _log_path.with_name(_log_path.stem + "_stacks.log")
        _stacks_file = open(_stacks_path, "a", encoding="utf-8", buffering=1)
        faulthandler.dump_traceback_later(
            stack_dump_interval, repeat=True, file=_stacks_file, exit=False
        )
    crash_error = _enable_crash_log()

    print(f"[RunLogger] Logging this run to {_log_path}")
    if _stacks_file is not None:
        print(f"[RunLogger] Periodic thread stacks (every {stack_dump_interval:.0f}s) -> {_stacks_path}")
    else:
        print("[RunLogger] Periodic thread stacks off (MEI_STACK_DUMPS=1 turns them on)")
    if _crash_file is not None:
        print(f"[RunLogger] Native crash traces (faulthandler, crashing thread only) -> {_crash_path} "
              "(removed at exit if empty)")
    elif crash_error:
        print(f"[RunLogger] Native crash traces off: {crash_error}")
    return _log_path


def _enable_crash_log() -> Optional[str]:
    """faulthandler.enable() into logs/run_<timestamp>_crash.log, once per
    process. Returns why it could not, or None."""
    global _crash_file, _crash_path
    if _crash_file is not None or _log_path is None:
        return None
    path = _log_path.with_name(_log_path.stem + "_crash.log")
    try:
        f = open(path, "a", encoding="utf-8")
    except OSError as e:
        return f"{type(e).__name__}: {e}"
    try:
        faulthandler.enable(file=f, all_threads=False)
    except Exception as e:
        f.close()
        try:
            path.unlink()
        except OSError:
            pass
        return f"{type(e).__name__}: {e}"
    _crash_file, _crash_path = f, path
    # Absolute now: the working directory may differ at exit.
    atexit.register(_remove_empty_crash_log, os.path.abspath(path))
    return None


def _remove_empty_crash_log(path: str) -> None:
    """atexit: a run that wrote no crash trace leaves no _crash.log behind.
    faulthandler lets go of the file first (Windows can't delete an open
    file), so a crash later in interpreter shutdown is not recorded. A
    non-empty crash log stays, and faulthandler stays on until the end."""
    global _crash_file
    f = _crash_file
    if f is None:
        return
    try:
        if os.fstat(f.fileno()).st_size != 0:
            return
        faulthandler.disable()
        f.close()
        _crash_file = None
        os.remove(path)
    except Exception:
        pass


def print_logged(line: str) -> None:
    """print(line) for a line the run log must keep (the permission gate's
    decisions). sys.stdout normally tees into the run log; when it does not
    (the TUI puts the console streams back while it exits, and the worker
    thread can still be finishing a gated call then), the line is appended
    to the log file directly. Either way it is in the log before the console
    gets it, so an error from the console (one that can't encode a path)
    leaves it in the log; that error propagates. One write() for the line and
    its newline (print() makes two), so the log never keeps half of it."""
    out = sys.stdout
    if _log_file is not None and not (isinstance(out, _TeeWriter) and out._log_file is _log_file):
        try:
            _log_file.write(line + "\n")
        except Exception:
            pass
    if out is not None:
        out.write(line + "\n")


def logs_dir() -> Path:
    """Mei's log folder: MEI_LOG_DIR when set (not empty), else logs/ in the
    working directory. Read on every call."""
    return Path(os.environ.get("MEI_LOG_DIR") or "logs")


def stack_dumps_enabled() -> bool:
    """MEI_STACK_DUMPS=1 (exactly "1"): periodic all-thread stack dumps."""
    return os.environ.get("MEI_STACK_DUMPS") == "1"


def get_log_path() -> Optional[Path]:
    return _log_path


def get_stacks_path() -> Optional[Path]:
    return _stacks_path


def get_crash_path() -> Optional[Path]:
    return _crash_path
