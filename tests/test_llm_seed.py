"""MEI_LLM_SEED, Mei's opt-in seed hook (Phase 1b-09, hook A).

Unset (or blank), every Llama() call, the LLM_LOADED event and the load line
are exactly what they were before the hook. Set, the seed reaches Llama() and
LLM_LOADED for every model Mei loads (Phi and xLAM). A bad value fails the
load naming the variable, before any other model is swapped out. No model is
loaded: Llama is faked, as in tests/test_intent_llm_options.py.
"""
from pathlib import Path

import pytest

pytest.importorskip("llama_cpp")  # engine.py imports it (Windows .venv and the Linux lab venv have it)
import Mei.cognition.llm.engine as engine  # noqa: E402
from Mei.core.config import Config  # noqa: E402

ENGINE_PY = Path(engine.__file__)
ENV_VARS = ("MEI_LLM_SEED", "MEI_INTENT_CTX", "MEI_INTENT_KV_TYPE", "MEI_INTENT_FLASH_ATTN",
            "MEI_INTENT_N_UBATCH", "MEI_LLM_VERBOSE")

# The calls and events before the hook (Phase 1p-a's defaults; Config() values).
BEFORE = {
    "intent": {
        "llama": {"model_path": "phi.gguf", "n_ctx": 2048, "n_gpu_layers": -1, "n_threads": 16,
                  "verbose": False, "type_k": 1, "type_v": 1, "flash_attn": False, "n_ubatch": 512},
        "loaded": {"source": "LLMEngine_intent", "n_gpu_layers": -1, "n_ctx": 2048, "type_k": "f16",
                   "type_v": "f16", "flash_attn": False, "n_ubatch": 512},
        "line": "Loading Model [intent]: phi.gguf (GPU Layers: -1, n_ctx 2048, type_k f16, type_v f16, "
                "flash_attn False, n_ubatch 512)",
    },
    "planner": {
        "llama": {"model_path": "xlam.gguf", "n_ctx": 4096, "n_gpu_layers": -1, "n_threads": 16,
                  "verbose": False},
        "loaded": {"source": "LLMEngine_planner", "n_gpu_layers": -1, "n_ctx": 4096},
        "line": "Loading Model [planner]: xlam.gguf (GPU Layers: -1, n_ctx 4096)",
    },
}
MODEL = {"intent": "phi.gguf", "planner": "xlam.gguf"}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for v in ENV_VARS:
        monkeypatch.delenv(v, raising=False)


class FakeLlama:
    calls = []

    def __init__(self, **kw):
        FakeLlama.calls.append(kw)


@pytest.fixture
def fake_load(monkeypatch):
    FakeLlama.calls = []
    events, swaps = [], []
    monkeypatch.setattr(engine, "Llama", FakeLlama)
    monkeypatch.setattr(engine, "get_config", lambda: Config())
    monkeypatch.setattr(engine, "_ensure_gpu_exclusive", swaps.append)
    monkeypatch.setattr(engine, "emit", lambda *a, **kw: events.append((a, kw)))
    return events, swaps


def loaded_event(events):
    return [kw for a, kw in events if (a and a[0] == engine.EventType.LLM_LOADED)
            or kw.get("event_type") == engine.EventType.LLM_LOADED][0]


def load_line(out: str, name: str) -> str:
    return next(line for line in out.splitlines() if line.startswith(f"Loading Model [{name}]"))


@pytest.mark.parametrize("raw", [None, "", "   "])
@pytest.mark.parametrize("name", ["intent", "planner"])
def test_unset_or_blank_is_the_call_before_the_hook(fake_load, monkeypatch, capsys, name, raw):
    events, _ = fake_load
    if raw is not None:
        monkeypatch.setenv("MEI_LLM_SEED", raw)
    assert engine.LLMEngine(MODEL[name], name=name)._load_model()
    assert FakeLlama.calls == [BEFORE[name]["llama"]], "no seed keyword at all when unset"
    assert loaded_event(events) == BEFORE[name]["loaded"]
    assert load_line(capsys.readouterr().out, name) == BEFORE[name]["line"]


@pytest.mark.parametrize("raw, seed", [("42", 42), (" 7 ", 7), ("0", 0), ("4294967295", 4294967295)])
@pytest.mark.parametrize("name", ["intent", "planner"])
def test_a_seed_reaches_llama_and_the_loaded_event(fake_load, monkeypatch, capsys, name, raw, seed):
    """Seed 0 too: it is a seed the harness asked for, not 'unset' (llama-cpp-python
    0.3.4 maps it to its default seed, which the hook does not hide)."""
    events, _ = fake_load
    monkeypatch.setenv("MEI_LLM_SEED", raw)
    assert engine.LLMEngine(MODEL[name], name=name)._load_model()
    assert FakeLlama.calls == [dict(BEFORE[name]["llama"], seed=seed)], "only the seed is added"
    assert loaded_event(events) == dict(BEFORE[name]["loaded"], seed=seed)
    assert load_line(capsys.readouterr().out, name) == BEFORE[name]["line"][:-1] + f", seed {seed})"


def test_the_seed_is_read_when_the_model_loads(fake_load, monkeypatch):
    """Mei builds its engines at start-up and loads them on first use; the
    variable is read at that load, like MEI_INTENT_*."""
    eng = engine.LLMEngine("xlam.gguf", name="planner")
    monkeypatch.setenv("MEI_LLM_SEED", "3")
    assert eng._load_model()
    assert FakeLlama.calls[0]["seed"] == 3


def test_the_kwargs_helper_adds_the_seed_only_when_given():
    """tests/test_json_stop_live.py builds its live load from this helper and
    adds its own seed: without one the helper's call is the pre-hook call."""
    eng = engine.LLMEngine("xlam.gguf", name="planner", config=Config())
    opts = eng._context_options()
    assert "seed" not in eng._llama_kwargs(opts)
    assert eng._llama_kwargs(opts, 0)["seed"] == 0
    assert {k: v for k, v in eng._llama_kwargs(opts, 9).items() if k != "seed"} == eng._llama_kwargs(opts)


@pytest.mark.parametrize("raw", ["abc", "1.5", "-1", "4294967296", "0x10", "seven"])
def test_a_bad_value_fails_the_load_naming_the_variable(fake_load, monkeypatch, capsys, raw):
    events, swaps = fake_load
    monkeypatch.setenv("MEI_LLM_SEED", raw)
    with pytest.raises(ValueError, match="MEI_LLM_SEED"):
        engine._llm_seed()
    eng = engine.LLMEngine("phi.gguf", name="intent")
    assert eng._load_model() is False
    assert FakeLlama.calls == [] and swaps == [], "a bad seed must not load or swap out the other model"
    errors = [kw for a, kw in events if kw.get("operation") == "load_model"]
    assert errors and "MEI_LLM_SEED" in errors[0]["error"] and repr(raw) in errors[0]["error"]
    assert "MEI_LLM_SEED" in capsys.readouterr().out    # Mei's own "Failed to load model" line


def test_llm_seed_reads_a_given_environment():
    assert engine._llm_seed({}) is None
    assert engine._llm_seed({"MEI_LLM_SEED": " "}) is None
    assert engine._llm_seed({"MEI_LLM_SEED": "12"}) == 12


def test_engine_py_stays_crlf():
    data = ENGINE_PY.read_bytes()
    assert data.count(b"\r\n") == data.count(b"\n") > 0, "engine.py is a CRLF file; no bare LF lines"
