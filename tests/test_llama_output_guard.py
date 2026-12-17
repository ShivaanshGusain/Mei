"""llama-cpp-python must never swap the process's stdout/stderr (Phase 1a-f1, F5).

With verbose=False, llama-cpp-python 0.3.4 wraps every model load in
_utils.suppress_stdout_stderr, which os.dup2()s NUL onto fds 1 and 2 for the
whole process. Textual's output thread writes the screen to fd 1 meanwhile; on
Windows that write failed with WinError 1, the thread died and the TUI froze
(logs/run_20261216_131231.log). engine.py makes that context manager a no-op at
import and routes llama.cpp's C-side log through Python logging.

The load tests use the real llama_cpp (CPU in the Linux lab venv, the CUDA
build on Windows) with xLAM's vocabulary only (vocab_only=True, no layers on
the GPU), which still runs the library's backend init and model-load paths.
"""
import logging
import os
import sys
import types
from pathlib import Path
from unittest import mock

import pytest

pytest.importorskip("llama_cpp")  # engine.py imports it (Windows .venv and the Linux lab venv have it)
import llama_cpp  # noqa: E402
import Mei.cognition.llm.engine as engine  # noqa: E402
from Mei.core.config import Config  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
MODEL = REPO / "models" / "xLAM-2-1B-fc-r-Q4_0.gguf"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv("MEI_LLM_VERBOSE", raising=False)
    level = engine._llama_log.level
    yield
    engine._llama_log.setLevel(level)


class FdSwap(AssertionError):
    pass


def no_fd_swaps():
    """os.dup / os.dup2 fail (and are recorded) inside the block. Scoped to the
    block, not the whole test: pytest's own capture calls os.dup2 between test
    phases."""
    calls = []

    def refuse(name):
        def fake(*args):
            calls.append((name, args))
            raise FdSwap(f"os.{name}{args}: llama-cpp-python tried to swap a file descriptor")
        return fake

    patches = mock.patch.multiple(os, dup=refuse("dup"), dup2=refuse("dup2"))
    return patches, calls


def load_vocab_only(monkeypatch, verbose_env=None):
    """LLMEngine._load_model (the helper Mei loads every model with) on the real
    library, with xLAM's vocabulary only. Returns (loaded, fd calls, engine)."""
    if not MODEL.exists():
        pytest.skip(f"model not present: {MODEL}")
    if verbose_env is not None:
        monkeypatch.setenv("MEI_LLM_VERBOSE", verbose_env)
    real_llama = engine.Llama
    seen = []

    def vocab_only_llama(**kw):
        seen.append(dict(kw))
        return real_llama(**dict(kw, vocab_only=True, n_gpu_layers=0))

    monkeypatch.setattr(engine, "Llama", vocab_only_llama)
    monkeypatch.setattr(engine, "_ensure_gpu_exclusive", lambda name: None)
    monkeypatch.setattr(engine, "emit", lambda *a, **kw: None)
    eng = engine.LLMEngine(str(MODEL), name="planner", config=Config.load(str(REPO / "config.yaml")))
    patches, calls = no_fd_swaps()
    with patches:
        loaded = eng._load_model()
    assert seen and seen[0]["verbose"] is (verbose_env == "1")
    return loaded, calls, eng


class Records(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def llama_records():
    h = Records()
    engine._llama_log.addHandler(h)
    yield h.records
    engine._llama_log.removeHandler(h)


# ── the guard itself ─────────────────────────────────────────────────────────

def test_the_fd_swap_is_a_noop_once_the_engine_is_imported():
    assert engine._LLAMA_FDS_GUARDED is True
    cls = sys.modules["llama_cpp._utils"].suppress_stdout_stderr
    # The very class llama.py (backend init) and _internals.py (every model
    # load) use, so one patch covers both.
    assert sys.modules["llama_cpp.llama"].suppress_stdout_stderr is cls
    assert sys.modules["llama_cpp._internals"].suppress_stdout_stderr is cls
    out, err = sys.stdout, sys.stderr
    patches, calls = no_fd_swaps()
    with patches:
        with cls(disable=False):          # what verbose=False does
            assert (sys.stdout, sys.stderr) == (out, err), "Python's streams must stay too"
    assert calls == []


def test_an_exception_inside_the_noop_still_propagates():
    cls = sys.modules["llama_cpp._utils"].suppress_stdout_stderr
    with pytest.raises(ValueError):
        with cls(disable=False):
            raise ValueError("Failed to load model from file")


def test_loading_through_the_engine_never_swaps_fds(monkeypatch):
    loaded, calls, eng = load_vocab_only(monkeypatch)
    assert calls == [], f"llama-cpp-python swapped fds during the load: {calls}"
    assert loaded is True and eng._model.tokenize(b"hello")


def test_llama_cpp_log_goes_to_python_logging(monkeypatch, llama_records, capsys):
    """MEI_LLM_VERBOSE=1: every llama.cpp line becomes a record on Mei.llama_cpp
    at its own level and is written to sys.stderr (the run logger's tee in Mei),
    as llama-cpp-python's own callback printed it before."""
    loaded, calls, _ = load_vocab_only(monkeypatch, verbose_env="1")
    assert loaded and calls == []
    info = [r.getMessage() for r in llama_records if r.levelno == logging.INFO]
    assert any(m.startswith("llama_model_loader: loaded meta data") for m in info), info[:5]
    assert all("\n" not in r.getMessage() for r in llama_records), "one record per line"
    assert "llama_model_loader: loaded meta data" in capsys.readouterr().err


def test_quiet_load_keeps_info_lines_out_of_the_console(monkeypatch, capsys):
    loaded, calls, _ = load_vocab_only(monkeypatch)
    assert loaded and calls == []
    err = capsys.readouterr().err
    assert "llama_model_loader:" not in err and "llm_load_vocab:" not in err


class FakeModel:
    def n_ctx(self):
        return 4096


@pytest.mark.parametrize("loads", [True, False])
def test_each_load_flushes_what_llama_cpp_left_unfinished(monkeypatch, llama_records, loads):
    """llama.cpp can end a load in the middle of a line: the router keeps it
    until the next message, which may come much later. _load_model flushes
    after every load, failed or not, so the line is logged with this load."""
    router = engine._llama_log_router
    assert router is not None and router is llama_cpp._mei_log_router
    router.flush()
    del llama_records[:]
    text = b"llama_model_load: error loading model: unfinished" if not loads else b"load: odd tensor shape"

    def fake_llama(**kw):
        router(4 if not loads else 3, text, None)       # ERROR / WARN, no newline yet
        if not loads:
            raise ValueError("Failed to load model from file")
        return FakeModel()

    monkeypatch.setattr(engine, "Llama", fake_llama)
    monkeypatch.setattr(engine, "_ensure_gpu_exclusive", lambda name: None)
    monkeypatch.setattr(engine, "emit", lambda *a, **kw: None)
    eng = engine.LLMEngine("xlam.gguf", name="planner", config=Config())
    assert eng._load_model() is loads
    assert [(r.levelno, r.getMessage()) for r in llama_records] == [
        (logging.WARNING if loads else logging.ERROR, text.decode())]


# ── the router (no C involved) ───────────────────────────────────────────────

def test_router_joins_pieces_into_lines_with_llama_cpp_levels(llama_records):
    engine._llama_log.setLevel(logging.DEBUG)
    r = engine._LlamaLogRouter(engine._llama_log)
    r(2, b"llama_model_loader: loaded\n", None)   # INFO
    r(2, b"load: progress ", None)
    r(5, b"...", None)                              # CONT: same line, same level
    r(5, b".\n", None)
    r(1, b"control token: 0 is not marked as EOG\n", None)  # DEBUG
    r(3, b"n_ctx_per_seq (2048) < n_ctx_train\n", None)       # WARN
    r(4, b"failed to allocate", None)               # ERROR, unfinished ...
    r(2, b"next\n", None)                           # ... ended by the next message
    r(2, b"tail without newline", None)
    r.flush()
    got = [(x.levelno, x.getMessage()) for x in llama_records]
    assert got == [
        (logging.INFO, "llama_model_loader: loaded"),
        (logging.INFO, "load: progress ...."),
        (logging.DEBUG, "control token: 0 is not marked as EOG"),
        (logging.WARNING, "n_ctx_per_seq (2048) < n_ctx_train"),
        (logging.ERROR, "failed to allocate"),
        (logging.INFO, "next"),
        (logging.INFO, "tail without newline"),
    ]


def test_router_never_raises_into_c(llama_records):
    r = engine._LlamaLogRouter(engine._llama_log)
    r(2, None, None)
    r(99, b"\xff\xfe odd bytes\n", None)
    r("not a level", 12345, None)       # feed() raises TypeError; __call__ swallows it
    r.flush()


def test_quiet_level_shows_warnings_and_errors_only(llama_records, capsys):
    engine._llama_log.setLevel(logging.WARNING)
    r = engine._LlamaLogRouter(engine._llama_log)
    r(2, b"info line\n", None)
    r(3, b"warn line\n", None)
    r(4, b"error line\n", None)
    assert [x.getMessage() for x in llama_records] == ["warn line", "error line"]
    assert capsys.readouterr().err == "warn line\nerror line\n"


def test_records_do_not_reach_the_root_logger(llama_records, capsys):
    """The TUI hangs its trace-pane handler on the root logger: a propagated
    record would show twice there and still miss the run log."""
    root = Records()
    logging.root.addHandler(root)
    try:
        engine._llama_log.setLevel(logging.WARNING)
        engine._LlamaLogRouter(engine._llama_log)(3, b"warn line\n", None)
    finally:
        logging.root.removeHandler(root)
    assert [x.getMessage() for x in llama_records] == ["warn line"]
    assert root.records == []
    assert capsys.readouterr().err == "warn line\n"


def test_lines_land_in_the_run_log_tee(tmp_path):
    """In Mei, sys.stderr is run_logger's tee (wrapping TUIPrintCapture in the
    TUI): a routed line ends up in logs/run_<timestamp>.log (here: tmp_path)."""
    import io
    from Mei.core.run_logger import _TeeWriter
    shown = io.StringIO()
    saved = sys.stderr
    with open(tmp_path / "run.log", "a", encoding="utf-8") as log_file:
        sys.stderr = _TeeWriter(shown, log_file)
        try:
            engine._llama_log.setLevel(logging.WARNING)
            engine._LlamaLogRouter(engine._llama_log)(4, b"ggml_cuda: out of memory\n", None)
        finally:
            sys.stderr = saved
    assert (tmp_path / "run.log").read_text(encoding="utf-8") == "ggml_cuda: out of memory\n"
    assert shown.getvalue() == "ggml_cuda: out of memory\n"


# ── version drift: fall back to verbose=True, never to redirected fds ───────

def fake_lib(users_share_the_class=True):
    class Suppress:
        def __init__(self, disable=True):
            self.disable = disable

        def __enter__(self):
            return "original"

        def __exit__(self, *exc):
            return None

    utils = types.ModuleType("fake_utils")
    utils.suppress_stdout_stderr = Suppress
    llama = types.ModuleType("fake_llama")
    llama.suppress_stdout_stderr = Suppress
    internals = types.ModuleType("fake_internals")
    if users_share_the_class:
        internals.suppress_stdout_stderr = Suppress
    return utils, llama, internals, Suppress


def test_guard_patches_a_matching_layout():
    utils, llama, internals, cls = fake_lib()
    assert engine._guard_llama_fds(utils, llama, internals) is True
    with cls() as entered:
        assert entered != "original"


def test_guard_leaves_a_changed_layout_alone():
    utils, llama, internals, cls = fake_lib(users_share_the_class=False)
    assert engine._guard_llama_fds(utils, llama, internals) is False
    with cls() as entered:
        assert entered == "original"
    assert engine._guard_llama_fds(types.ModuleType("empty"), llama) is False


def test_unguarded_library_loads_with_verbose_true(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "llama_cpp._internals", types.ModuleType("llama_cpp._internals"))
    guarded, router = engine._install_llama_output_guard()
    assert guarded is False
    assert router is engine._llama_log_router, "the C callback is installed once, never replaced"
    assert "models load with verbose=True" in capsys.readouterr().err
    monkeypatch.setattr(engine, "_LLAMA_FDS_GUARDED", False)
    eng = engine.LLMEngine("xlam.gguf", name="planner", config=Config())
    assert eng._llama_kwargs({"n_ctx": 4096})["verbose"] is True
    monkeypatch.setattr(engine, "_LLAMA_FDS_GUARDED", True)
    assert eng._llama_kwargs({"n_ctx": 4096})["verbose"] is False


def test_callback_reference_is_kept():
    """llama.cpp holds a raw pointer to the ctypes callback: it must stay referenced."""
    assert engine._llama_log_callback is not None
    assert getattr(llama_cpp, "_mei_log_callback", None) is engine._llama_log_callback
    assert getattr(llama_cpp, "_mei_log_router", None) is engine._llama_log_router
