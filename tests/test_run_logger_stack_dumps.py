"""The periodic all-thread stack dump is opt-in (Phase 1a-f2, F6).

faulthandler.dump_traceback_later(20, repeat=True) reads other threads' frames
without the GIL; both native TUI crashes on 2026-12-16 (python311.dll
0xc0000005, same offset) happened while it was writing. It now runs only with
MEI_STACK_DUMPS=1 (run_and_watch.ps1 sets it for the Mei it launches).

install_run_logging writes logs/ under the working directory and replaces
sys.stdout/sys.stderr and the exception hooks: every test runs in tmp_path,
restores all of that, and fakes faulthandler (a real dump_traceback_later
would replace pytest's own).
"""
import sys
import threading
import types

import pytest

import Mei.core.run_logger as run_logger


@pytest.fixture
def fresh_logger(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MEI_STACK_DUMPS", raising=False)
    for name in ("_log_file", "_log_path", "_stacks_file", "_stacks_path"):
        monkeypatch.setattr(run_logger, name, None)
    # recorded so monkeypatch puts the real ones back
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "stderr", sys.stderr)
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    calls = []
    fake = types.SimpleNamespace(dump_traceback_later=lambda *a, **kw: calls.append((a, kw)))
    monkeypatch.setattr(run_logger, "faulthandler", fake)
    yield calls, tmp_path
    for f in (run_logger._stacks_file, run_logger._log_file):
        if f is not None:
            f.close()


def test_periodic_dumps_are_off_by_default(fresh_logger):
    calls, tmp_path = fresh_logger
    log_path = run_logger.install_run_logging()
    assert calls == []
    assert run_logger.get_stacks_path() is None
    assert list((tmp_path / "logs").glob("*_stacks.log")) == []
    assert (tmp_path / log_path).exists()
    sys.stdout.flush()
    text = (tmp_path / log_path).read_text(encoding="utf-8")
    assert "Periodic thread stacks off (MEI_STACK_DUMPS=1 turns them on)" in text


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
