"""The periodic all-thread stack dump is opt-in (Phase 1a-f2, F6); the native
crash record is always on (Phase 1a-f, fix 1).

faulthandler.dump_traceback_later(20, repeat=True) reads other threads' frames
without the GIL; both native TUI crashes on 2026-12-16 (python311.dll
0xc0000005, same offset) happened while it was writing. It now runs only with
MEI_STACK_DUMPS=1 (run_and_watch.ps1 sets it for the Mei it launches).
faulthandler.enable(all_threads=False) writes the crashing thread's stack to
logs/run_<timestamp>_crash.log, which is removed at exit when empty.

install_run_logging writes logs/ under the working directory and replaces
sys.stdout/sys.stderr and the exception hooks: every test runs in tmp_path,
restores all of that, and fakes faulthandler and atexit (the real ones would
replace pytest's own fault handler and run at pytest's exit). One test runs
the real ones in a child process.
"""
import io
import os
import subprocess
import sys
import textwrap
import threading
import types
from pathlib import Path

import pytest

import Mei.core.run_logger as run_logger

REPO = Path(__file__).resolve().parent.parent


class FakeFaulthandler:
    def __init__(self, enable_error=None):
        self.dumps, self.enabled, self.disabled = [], [], 0
        self._enable_error = enable_error

    def dump_traceback_later(self, *args, **kwargs):
        self.dumps.append((args, kwargs))

    def enable(self, file=None, all_threads=True):
        if self._enable_error is not None:
            raise self._enable_error
        file.flush()
        file.fileno()   # what the real one writes to
        self.enabled.append({"file": file, "all_threads": all_threads})

    def disable(self):
        self.disabled += 1


@pytest.fixture
def fresh_logger(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MEI_STACK_DUMPS", raising=False)
    for name in ("_log_file", "_log_path", "_stacks_file", "_stacks_path", "_crash_file", "_crash_path"):
        monkeypatch.setattr(run_logger, name, None)
    # recorded so monkeypatch puts the real ones back
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "stderr", sys.stderr)
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    fake = FakeFaulthandler()
    monkeypatch.setattr(run_logger, "faulthandler", fake)
    registered = []
    monkeypatch.setattr(run_logger, "atexit",
                        types.SimpleNamespace(register=lambda fn, *a: registered.append((fn, a))))
    fake.registered = registered
    yield fake.dumps, tmp_path
    for f in (run_logger._stacks_file, run_logger._log_file, run_logger._crash_file):
        if f is not None and not f.closed:
            f.close()


def log_text(log_path, tmp_path):
    sys.stdout.flush()
    return (tmp_path / log_path).read_text(encoding="utf-8")


def test_periodic_dumps_are_off_by_default(fresh_logger):
    calls, tmp_path = fresh_logger
    log_path = run_logger.install_run_logging()
    assert calls == []
    assert run_logger.get_stacks_path() is None
    assert list((tmp_path / "logs").glob("*_stacks.log")) == []
    assert (tmp_path / log_path).exists()
    assert "Periodic thread stacks off (MEI_STACK_DUMPS=1 turns them on)" in log_text(log_path, tmp_path)


@pytest.mark.parametrize("value", ["0", "true", "", " 1"])
def test_only_exactly_1_turns_them_on(fresh_logger, monkeypatch, value):
    calls, _ = fresh_logger
    monkeypatch.setenv("MEI_STACK_DUMPS", value)
    run_logger.install_run_logging()
    assert calls == [] and run_logger.get_stacks_path() is None


def test_mei_stack_dumps_1_starts_the_periodic_dump(fresh_logger, monkeypatch):
    calls, tmp_path = fresh_logger
    monkeypatch.setenv("MEI_STACK_DUMPS", "1")
    log_path = run_logger.install_run_logging(stack_dump_interval=20.0)
    stacks = run_logger.get_stacks_path()
    assert stacks == log_path.with_name(log_path.stem + "_stacks.log")
    assert (tmp_path / stacks).exists()
    assert len(calls) == 1
    args, kw = calls[0]
    assert args == (20.0,) and kw["repeat"] is True and kw["exit"] is False
    assert kw["file"] is run_logger._stacks_file
    # a second call (TUI after headless bootstrap, say) does not start a second dumper
    run_logger.install_run_logging()
    assert len(calls) == 1
    assert run_logger.get_crash_path() != stacks, "the crash record has a file of its own"


# ── native crash record (faulthandler.enable) ────────────────────────────────

def test_crash_traces_are_always_on_for_the_crashing_thread_only(fresh_logger):
    _, tmp_path = fresh_logger
    fake = run_logger.faulthandler
    log_path = run_logger.install_run_logging()
    crash = run_logger.get_crash_path()
    assert crash == log_path.with_name(log_path.stem + "_crash.log")
    assert (tmp_path / crash).exists() and (tmp_path / crash).stat().st_size == 0
    assert fake.enabled == [{"file": run_logger._crash_file, "all_threads": False}]
    assert not run_logger._crash_file.closed, "kept open for the whole process"
    assert [fn for fn, _ in fake.registered] == [run_logger._remove_empty_crash_log]
    assert (f"Native crash traces (faulthandler, crashing thread only) -> {crash} (removed at exit if empty)"
            in log_text(log_path, tmp_path))
    # once per process
    run_logger.install_run_logging()
    assert len(fake.enabled) == 1 and len(fake.registered) == 1


def test_an_empty_crash_log_is_removed_at_exit(fresh_logger):
    _, tmp_path = fresh_logger
    fake = run_logger.faulthandler
    run_logger.install_run_logging()
    crash, f = tmp_path / run_logger.get_crash_path(), run_logger._crash_file
    (fn, args), = fake.registered
    assert args == (str(crash.resolve()),), "an absolute path: the working directory may change"
    fn(*args)
    assert not crash.exists()
    assert fake.disabled == 1 and f.closed, "faulthandler let go of the file before it was removed"
    assert run_logger._crash_file is None


def test_a_crash_log_with_a_trace_stays(fresh_logger):
    _, tmp_path = fresh_logger
    fake = run_logger.faulthandler
    run_logger.install_run_logging()
    crash, f = tmp_path / run_logger.get_crash_path(), run_logger._crash_file
    os.write(f.fileno(), b"Windows fatal exception: access violation\n")   # as faulthandler writes
    (fn, args), = fake.registered
    fn(*args)
    assert crash.read_bytes() == b"Windows fatal exception: access violation\n"
    assert fake.disabled == 0 and not f.closed and run_logger._crash_file is f


def test_a_failing_faulthandler_does_not_stop_the_run_log(fresh_logger, monkeypatch):
    _, tmp_path = fresh_logger
    monkeypatch.setattr(run_logger, "faulthandler", FakeFaulthandler(RuntimeError("no fileno")))
    log_path = run_logger.install_run_logging()
    assert run_logger.get_crash_path() is None and run_logger._crash_file is None
    assert list((tmp_path / "logs").glob("*_crash.log")) == []
    assert "Native crash traces off: RuntimeError: no fileno" in log_text(log_path, tmp_path)


def test_a_normal_exit_leaves_no_crash_log(tmp_path):
    """The real faulthandler and atexit, in a child process run in tmp_path."""
    code = textwrap.dedent(f"""
        import sys
        sys.path.insert(0, {str(REPO)!r})
        from Mei.core import run_logger
        run_logger.install_run_logging()
        sys.__stdout__.write("CRASH " + str(run_logger.get_crash_path()) + "\\n")
    """)
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    env.pop("MEI_STACK_DUMPS", None)
    r = subprocess.run([sys.executable, "-B", "-c", code], cwd=tmp_path, env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    (line,) = [x for x in r.stdout.splitlines() if x.startswith("CRASH ")]
    crash = tmp_path / line[len("CRASH "):]
    assert crash.name.endswith("_crash.log") and crash.parent == tmp_path / "logs"
    assert not crash.exists(), "an empty crash log is removed at exit"
    (run_log,) = (tmp_path / "logs").iterdir()
    assert run_log.name == crash.name.replace("_crash.log", ".log")


# ── print_logged: lines the run log must keep ───────────────────────────────

def test_print_logged_through_the_tee_writes_the_line_once(fresh_logger):
    _, tmp_path = fresh_logger
    log_path = run_logger.install_run_logging()
    run_logger.print_logged("[PermissionGate] delete_path: approved | x | request r1")
    assert log_text(log_path, tmp_path).count("[PermissionGate] delete_path: approved") == 1


def test_print_logged_after_the_streams_were_put_back(fresh_logger):
    """The TUI's on_unmount puts the console streams back; a line printed after
    that still reaches the run log (and the console)."""
    _, tmp_path = fresh_logger
    log_path = run_logger.install_run_logging()
    console = io.StringIO()
    sys.stdout = console
    run_logger.print_logged("[PermissionGate] delete_path: unavailable (needs_confirmation) | x | request r1")
    line = "[PermissionGate] delete_path: unavailable (needs_confirmation) | x | request r1\n"
    assert console.getvalue() == line
    assert log_text(log_path, tmp_path).count(line) == 1


class Cp1252Console(io.StringIO):
    def write(self, text):
        text.encode("cp1252")    # raises for characters cp1252 has no byte for
        return super().write(text)


@pytest.mark.parametrize("teed", [True, False])
def test_print_logged_keeps_the_line_when_the_console_cannot_print_it(fresh_logger, teed):
    _, tmp_path = fresh_logger
    log_path = run_logger.install_run_logging()
    sys.stdout = run_logger._TeeWriter(Cp1252Console(), run_logger._log_file) if teed else Cp1252Console()
    line = "[PermissionGate] delete_path: denied (confirmation_denied) | Delete the file C:/x/\u0928\u092e.txt"
    with pytest.raises(UnicodeEncodeError):
        run_logger.print_logged(line)
    assert log_text(log_path, tmp_path).count(line + "\n") == 1


def test_print_logged_without_a_run_log_just_prints(monkeypatch, capsys):
    monkeypatch.setattr(run_logger, "_log_file", None)
    run_logger.print_logged("[PermissionGate] terminate_app: protected_process")
    assert capsys.readouterr().out == "[PermissionGate] terminate_app: protected_process\n"
