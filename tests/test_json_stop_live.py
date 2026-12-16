"""Live check of the early JSON stop against the REAL llama-cpp-python (Phase 0.2a).

The unit tests (test_json_stream.py) use a fake model. This one proves, on the
installed library, that the logits processor really ends generation at the end
of the JSON and that the text equals a full generation cut at that point.

Opt-in, because it loads a model: set MEI_LIVE_TESTS=1. Mei must not be running
(on Windows the model goes on the GPU).
xLAM-2-1B is loaded with the Llama() arguments Mei's planner load passes
(LLMEngine._llama_kwargs over the repo's config.yaml, Phase 1p), so on Windows
it runs on the GPU. MEI_LIVE_CPU=1 runs it on the CPU with n_batch = n_ubatch = 16
instead (MEI_LIVE_CPU_BATCH overrides 16): on the Windows CUDA build of
llama-cpp-python 0.3.4, the CPU with the default batch (512) returned only
"!!!!" (Windows test run 2026-11-28, F1), while n_batch=16 and the GPU both
returned the JSON.

Garbage output, or a reply without complete JSON, FAILS the test (Phase 1a.10).
It used to skip, which reported a broken setup as "skipped". With
MEI_LIVE_TESTS=1, a missing llama_cpp or model is an error too, never a skip.
"""
import os
import sys
import types
from pathlib import Path

import pytest

from Mei.cognition.llm.json_stream import first_json_value_end

REPO = Path(__file__).resolve().parent.parent
MODEL = REPO / "models" / "xLAM-2-1B-fc-r-Q4_0.gguf"
LIVE = os.environ.get("MEI_LIVE_TESTS") == "1"
CPU = os.environ.get("MEI_LIVE_CPU") == "1"
MESSAGES = [{"role": "system", "content": "Answer with a JSON array of two objects with keys name and age, "
                                          "then explain your answer in two sentences."},
            {"role": "user", "content": "Invent two people."}]


def degenerate(text: str) -> bool:
    """Empty, or one character repeated. "!" is token 0 of xLAM's (qwen2)
    vocabulary, which greedy decoding returns when the logits are broken
    (probably NaN; inferred, not proven)."""
    return len(set("".join(text.split()))) <= 1


def test_degenerate_detector():
    """Runs without MEI_LIVE_TESTS: the guard that turns garbage into a failure."""
    assert degenerate("") and degenerate("  \n") and degenerate("!" * 200) and degenerate("! !\n!!")
    assert not degenerate('[{"name": "Ann", "age": 31}]') and not degenerate("ok")


def cpu_batch() -> int:
    """n_batch = n_ubatch for MEI_LIVE_CPU=1. 16 works on the Windows CUDA
    build; MEI_LIVE_CPU_BATCH=512 (the library default) is expected to reproduce
    F1 and FAIL. Read only for a live CPU run: parsing it at import made a bad or
    empty value (bash `export MEI_LIVE_CPU_BATCH=`) stop the whole pytest run at
    collection."""
    raw = os.environ.get("MEI_LIVE_CPU_BATCH", "").strip() or "16"
    try:
        return int(raw)
    except ValueError:
        pytest.fail(f"MEI_LIVE_CPU_BATCH must be a whole number, got {raw!r}")


def llama_kwargs() -> dict:
    """The Llama() arguments LLMEngine._load_model passes for the "planner"
    engine, from the same helper (LLMEngine._llama_kwargs), plus a fixed seed;
    or the CPU variant. The repo's config.yaml is passed explicitly, never
    get_config(), so the result does not depend on the working directory."""
    from Mei.core.config import Config
    from Mei.cognition.llm.engine import LLMEngine
    cfg = Config.load(str(REPO / "config.yaml"))
    path = Path(cfg.llm.planner_model_path)
    if not path.exists():   # config.yaml holds a Windows path; elsewhere use the repo copy
        path = MODEL
    eng = LLMEngine(str(path), name="planner", config=cfg)
    kw = eng._llama_kwargs(eng._context_options())
    kw["seed"] = 7
    if CPU:
        batch = cpu_batch()
        kw.update(n_gpu_layers=0, n_batch=batch, n_ubatch=batch)
    return kw


def live_model_args():
    """The `llm` fixture's guard, testable without a model: skip only when
    MEI_LIVE_TESTS is not 1; with it set, a missing llama_cpp or model FAILS
    (Phase 1a.10 Q3). Returns (llama_cpp.Llama, its kwargs)."""
    if not LIVE:
        pytest.skip("live model test: set MEI_LIVE_TESTS=1 to run")
    try:
        import llama_cpp
    except ImportError as e:
        pytest.fail(f"MEI_LIVE_TESTS=1 but llama_cpp can't be imported: {e}")
    kw = llama_kwargs()
    if not Path(kw["model_path"]).exists():
        pytest.fail(f"MEI_LIVE_TESTS=1 but the model is missing: {kw['model_path']}")
    return llama_cpp.Llama, kw


@pytest.fixture(scope="module")
def llm():
    Llama, kw = live_model_args()
    print(f"live xLAM: n_gpu_layers={kw['n_gpu_layers']} n_ctx={kw['n_ctx']} n_batch={kw.get('n_batch', 'default')}")
    model = Llama(**kw)
    yield model
    model.close()


def test_processor_stops_at_json_end_with_identical_text(llm):
    full = llm.create_chat_completion(messages=MESSAGES, max_tokens=200, temperature=0.0)
    full_text = full["choices"][0]["message"]["content"]
    assert not degenerate(full_text), (
        f"degenerate model output {full_text[:40]!r}: this llama-cpp-python build/config is broken "
        f"(F1); try MEI_LIVE_CPU=1, or check GPU offload")
    end = first_json_value_end(full_text)
    assert end is not None, f"no complete JSON in the reply, so the early stop can't be checked: {full_text[:120]!r}"

    from Mei.cognition.llm.engine import LLMEngine
    eng = LLMEngine.__new__(LLMEngine)
    eng._name, eng._max_tokens, eng._temperature = "live", 200, 0.0
    eng._model = llm
    eng._load_model = lambda: True
    early = eng._chat_until_json_end(MESSAGES, 200, 0.0)

    # The stop lands at the end of the TOKEN that closed the JSON, which can
    # carry a trailing character ("].", "}`"), so compare as a prefix plus the
    # same JSON end, not as an exact substring.
    assert full_text.strip().startswith(early), "early stop must return a prefix of the full reply"
    assert first_json_value_end(early) == end, "and that prefix must end with the same JSON value"


class FakeLlama:
    """Stands in for llama_cpp.Llama with one fixed reply."""
    def __init__(self, reply):
        self.reply = reply

    def create_chat_completion(self, **kwargs):
        return {"choices": [{"message": {"content": self.reply}}]}


@pytest.mark.parametrize("reply,message", [
    ("!" * 120, "degenerate model output"),                     # the F1 output
    ("Ann is 31 and Bob is 40.", "no complete JSON in the reply"),
])
def test_bad_model_output_fails_the_live_test_instead_of_skipping(reply, message):
    """Runs without MEI_LIVE_TESTS. F1: the Windows CPU run printed only '!!!!'
    and the live test reported 'skipped'."""
    try:
        test_processor_stops_at_json_end_with_identical_text(FakeLlama(reply))
    except AssertionError as e:
        assert message in str(e)
    except pytest.skip.Exception as e:
        pytest.fail(f"bad model output must fail the live test, not skip it: {e}")
    else:
        pytest.fail("bad model output passed the live test")


# ── the guards themselves (run without a model or MEI_LIVE_TESTS) ────────────

def outcome(fn):
    """("skip" | "fail" | "ok", message). A skip must be caught here: left
    alone it would mark the checking test itself "skipped", not failed."""
    try:
        fn()
    except pytest.skip.Exception as e:
        return "skip", str(e)
    except pytest.fail.Exception as e:
        return "fail", str(e)
    return "ok", ""


def test_live_setup_skips_only_without_mei_live_tests(monkeypatch):
    monkeypatch.setitem(globals(), "LIVE", False)
    assert outcome(live_model_args)[0] == "skip"


def test_live_setup_fails_without_llama_cpp(monkeypatch):
    monkeypatch.setitem(globals(), "LIVE", True)
    monkeypatch.setitem(sys.modules, "llama_cpp", None)   # makes `import llama_cpp` raise ImportError
    kind, message = outcome(live_model_args)
    assert kind == "fail" and "llama_cpp can't be imported" in message, (kind, message)


def test_live_setup_fails_without_the_model(monkeypatch):
    monkeypatch.setitem(globals(), "LIVE", True)
    monkeypatch.setitem(sys.modules, "llama_cpp", types.ModuleType("llama_cpp"))
    monkeypatch.setitem(globals(), "llama_kwargs", lambda: {"model_path": str(REPO / "models" / "no-such-model.gguf")})
    kind, message = outcome(live_model_args)
    assert kind == "fail" and "the model is missing" in message, (kind, message)


def test_live_kwargs_are_the_planner_load_kwargs(monkeypatch):
    """The live load uses exactly what Mei's planner load passes to Llama()
    (one shared helper, Phase 1p), plus the seed, so it cannot drift."""
    pytest.importorskip("llama_cpp")
    import Mei.cognition.llm.engine as engine
    from Mei.core.config import Config
    monkeypatch.setitem(globals(), "CPU", False)
    monkeypatch.setenv("MEI_LLM_VERBOSE", "1")   # a hand-made mirror hard-coded verbose=False
    calls = []
    monkeypatch.setattr(engine, "Llama", lambda **kw: calls.append(kw))
    monkeypatch.setattr(engine, "_ensure_gpu_exclusive", lambda name: None)
    monkeypatch.setattr(engine, "emit", lambda *a, **kw: None)
    kw = llama_kwargs()
    planner = engine.LLMEngine(kw["model_path"], name="planner", config=Config.load(str(REPO / "config.yaml")))
    assert planner._load_model()
    assert kw == dict(calls[0], seed=7) and kw["verbose"] is True


def test_cpu_batch_is_read_only_for_a_live_cpu_run(monkeypatch):
    """A bad MEI_LIVE_CPU_BATCH fails the live run, not the collection of the
    whole suite; empty means the default."""
    monkeypatch.setenv("MEI_LIVE_CPU_BATCH", "16.0")
    # Importing this module (as collection does) must not read it.
    exec(compile(Path(__file__).read_text(encoding="utf-8"), __file__, "exec"),
         {"__name__": "_reimport", "__file__": __file__})
    kind, message = outcome(cpu_batch)
    assert kind == "fail" and "MEI_LIVE_CPU_BATCH" in message, (kind, message)
    for raw, expected in (("", 16), ("512", 512)):
        monkeypatch.setenv("MEI_LIVE_CPU_BATCH", raw)
        assert cpu_batch() == expected
    monkeypatch.delenv("MEI_LIVE_CPU_BATCH")
    assert cpu_batch() == 16
