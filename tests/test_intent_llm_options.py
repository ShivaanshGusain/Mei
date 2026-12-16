"""Phi (intent) llama.cpp context options (Phase 1p-a).

Defaults must reproduce today's Llama() call exactly; MEI_INTENT_* overrides
must reach Llama() and the LLM_LOADED event, fail loudly when mistyped, and
never be written back by Config.save. No model is loaded: Llama is faked.
"""
import pytest

pytest.importorskip("llama_cpp")  # engine.py imports it (Windows .venv and the Linux lab venv have it)
import Mei.cognition.llm.engine as engine  # noqa: E402
from Mei.core.config import Config  # noqa: E402

ENV_VARS = ("MEI_INTENT_CTX", "MEI_INTENT_KV_TYPE", "MEI_INTENT_FLASH_ATTN",
            "MEI_INTENT_N_UBATCH", "MEI_LLM_VERBOSE")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for v in ENV_VARS:
        monkeypatch.delenv(v, raising=False)


def opts(env=None, **llm):
    cfg = Config()
    for k, v in llm.items():
        setattr(cfg.llm, k, v)
    return engine.intent_context_options(cfg.llm, env or {})


def test_defaults_are_todays_settings():
    assert opts() == {"n_ctx": 2048, "type_k": "f16", "type_v": "f16",
                      "flash_attn": False, "n_ubatch": 512}


def test_env_overrides_config():
    o = opts({"MEI_INTENT_CTX": "1536", "MEI_INTENT_KV_TYPE": "q8_0", "MEI_INTENT_FLASH_ATTN": "1",
              "MEI_INTENT_N_UBATCH": "256"},
             intent_context_length=1792)
    assert o == {"n_ctx": 1536, "type_k": "q8_0", "type_v": "q8_0", "flash_attn": True, "n_ubatch": 256}


def test_config_yaml_values_used_without_env():
    o = opts(intent_context_length=1792, intent_type_k="q8_0", intent_flash_attn=False, intent_n_ubatch=256)
    assert o == {"n_ctx": 1792, "type_k": "q8_0", "type_v": "f16", "flash_attn": False, "n_ubatch": 256}


def test_k_only_quantization_needs_no_flash_attn():
    o = opts({"MEI_INTENT_KV_TYPE": "q8_0,f16"})
    assert (o["type_k"], o["type_v"], o["flash_attn"]) == ("q8_0", "f16", False)


def test_env_values_tolerate_case_and_blanks():
    o = opts({"MEI_INTENT_CTX": " 1792 ", "MEI_INTENT_KV_TYPE": " Q8_0 ", "MEI_INTENT_FLASH_ATTN": "True"})
    assert (o["n_ctx"], o["type_k"], o["type_v"], o["flash_attn"]) == (1792, "q8_0", "q8_0", True)
    # An empty or whitespace-only variable counts as unset (bash `export X=`).
    blank = {v: " " for v in ENV_VARS}
    assert opts(blank, intent_context_length=1792) == opts(intent_context_length=1792)


@pytest.mark.parametrize("env, needle", [
    ({"MEI_INTENT_KV_TYPE": "q8_0"}, "flash"),                 # quantized V without FA
    ({"MEI_INTENT_KV_TYPE": "f16,q8_0"}, "flash"),
    ({"MEI_INTENT_KV_TYPE": "q9"}, "MEI_INTENT_KV_TYPE"),
    ({"MEI_INTENT_KV_TYPE": "f16,f16,f16"}, "MEI_INTENT_KV_TYPE"),
    ({"MEI_INTENT_CTX": "big"}, "MEI_INTENT_CTX"),
    ({"MEI_INTENT_CTX": "256"}, "n_ctx"),
    ({"MEI_INTENT_FLASH_ATTN": "maybe"}, "MEI_INTENT_FLASH_ATTN"),
    ({"MEI_INTENT_N_UBATCH": "0"}, "n_ubatch"),
    ({"MEI_INTENT_N_UBATCH": "1024"}, "n_ubatch"),
])
def test_bad_values_raise_naming_the_setting(env, needle):
    with pytest.raises(ValueError, match=needle):
        opts(env)


@pytest.mark.parametrize("llm, needle", [
    ({"intent_flash_attn": "maybe"}, "llm.intent_flash_attn"),
    ({"intent_context_length": "big"}, "llm.intent_context_length"),
    ({"intent_context_length": True}, "llm.intent_context_length"),
    ({"intent_n_ubatch": 256.5}, "llm.intent_n_ubatch"),
    ({"intent_type_k": "q4_0"}, "llm.intent_type_k"),
])
def test_bad_config_values_raise_naming_the_setting(llm, needle):
    """config.yaml values are checked too: a quoted 'maybe' must not count as
    flash attention on, a bool must not count as n_ctx 1."""
    with pytest.raises(ValueError, match=needle):
        opts(**llm)


def test_quoted_config_flags_are_read_as_written():
    # bool("false") would be True; a quoted YAML flag must mean what it says.
    assert opts(intent_flash_attn="false")["flash_attn"] is False
    assert opts(intent_flash_attn="1", intent_type_v="q8_0")["flash_attn"] is True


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


def test_default_intent_load_matches_previous_call(fake_load):
    events, _ = fake_load
    assert engine.LLMEngine("phi.gguf", name="intent")._load_model()
    kw = FakeLlama.calls[0]
    # Today's call was model_path, n_ctx, n_gpu_layers, n_threads, verbose=False.
    # The added kwargs carry llama.cpp's own defaults (f16 = 1, no FA, n_ubatch 512).
    assert kw == {"model_path": "phi.gguf", "n_ctx": 2048, "n_gpu_layers": -1, "n_threads": 16,
                  "verbose": False, "type_k": 1, "type_v": 1, "flash_attn": False, "n_ubatch": 512}
    ev = loaded_event(events)
    assert ev == {"source": "LLMEngine_intent", "n_gpu_layers": -1, "n_ctx": 2048, "type_k": "f16",
                  "type_v": "f16", "flash_attn": False, "n_ubatch": 512}


def test_env_arm_reaches_llama_and_event(fake_load, monkeypatch):
    events, _ = fake_load
    monkeypatch.setenv("MEI_INTENT_KV_TYPE", "q8_0")
    monkeypatch.setenv("MEI_INTENT_FLASH_ATTN", "1")
    monkeypatch.setenv("MEI_INTENT_N_UBATCH", "256")
    monkeypatch.setenv("MEI_LLM_VERBOSE", "1")
    assert engine.LLMEngine("phi.gguf", name="intent")._load_model()
    kw = FakeLlama.calls[0]
    assert (kw["type_k"], kw["type_v"], kw["flash_attn"], kw["n_ubatch"], kw["verbose"]) == (8, 8, True, 256, True)
    ev = loaded_event(events)
    assert (ev["type_k"], ev["type_v"], ev["flash_attn"], ev["n_ubatch"]) == ("q8_0", "q8_0", True, 256)


def test_k_only_arm_reaches_llama_unswapped(fake_load, monkeypatch):
    """The no-FA arms quantize K only. Swapping K and V on the way to Llama()
    would pass validation but hand llama.cpp a quantized V without flash
    attention (or, with it, silently quantize the wrong cache)."""
    events, _ = fake_load
    monkeypatch.setenv("MEI_INTENT_KV_TYPE", "q8_0,f16")
    assert engine.LLMEngine("phi.gguf", name="intent")._load_model()
    kw = FakeLlama.calls[0]
    assert (kw["type_k"], kw["type_v"], kw["flash_attn"]) == (8, 1, False)
    ev = loaded_event(events)
    assert (ev["type_k"], ev["type_v"], ev["flash_attn"]) == ("q8_0", "f16", False)


class PaddingLlama(FakeLlama):
    """Pads n_ctx as llama.cpp 0.3.4 does: to a multiple of 256 with flash
    attention, else of 32 (measured: 1600 -> 1792 with FA, 1500 -> 1504)."""

    def __init__(self, **kw):
        super().__init__(**kw)
        pad = 256 if kw.get("flash_attn") else 32
        self._n_ctx = -(-kw["n_ctx"] // pad) * pad

    def n_ctx(self):
        return self._n_ctx


@pytest.mark.parametrize("env, effective, requested", [
    ({"MEI_INTENT_CTX": "1600", "MEI_INTENT_FLASH_ATTN": "1"}, 1792, 1600),
    ({"MEI_INTENT_CTX": "1500"}, 1504, 1500),
    ({"MEI_INTENT_CTX": "1792", "MEI_INTENT_FLASH_ATTN": "1"}, 1792, None),
])
def test_loaded_event_reports_the_n_ctx_llama_cpp_uses(fake_load, monkeypatch, capsys, env, effective, requested):
    """The KV cache and the overflow check use the padded n_ctx, so the run's
    LLM_LOADED event must carry that one (and the request when it differs)."""
    events, _ = fake_load
    monkeypatch.setattr(engine, "Llama", PaddingLlama)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert engine.LLMEngine("phi.gguf", name="intent")._load_model()
    assert FakeLlama.calls[0]["n_ctx"] == int(env["MEI_INTENT_CTX"])
    ev = loaded_event(events)
    assert ev["n_ctx"] == effective and ev.get("requested_n_ctx") == requested
    out = capsys.readouterr().out
    assert ("padded the requested" in out) == (requested is not None)


def test_planner_untouched_by_intent_overrides(fake_load, monkeypatch):
    monkeypatch.setenv("MEI_INTENT_CTX", "1536")
    monkeypatch.setenv("MEI_INTENT_KV_TYPE", "q8_0")
    assert engine.LLMEngine("xlam.gguf", name="planner")._load_model()
    assert FakeLlama.calls[0] == {"model_path": "xlam.gguf", "n_ctx": 4096, "n_gpu_layers": -1,
                                  "n_threads": 16, "verbose": False}


def test_bad_arm_fails_load_without_loading_or_evicting(fake_load, monkeypatch):
    events, swaps = fake_load
    monkeypatch.setenv("MEI_INTENT_KV_TYPE", "q9")
    eng = engine.LLMEngine("phi.gguf", name="intent")
    assert eng._load_model() is False
    assert FakeLlama.calls == [] and swaps == [], "a bad value must not swap out the other model"
    errors = [kw for a, kw in events if kw.get("operation") == "load_model"]
    assert errors and "MEI_INTENT_KV_TYPE" in errors[0]["error"]


def test_explicit_config_is_used_instead_of_the_global(fake_load):
    cfg = Config()
    cfg.llm.planner_context_length = 3072
    eng = engine.LLMEngine("xlam.gguf", name="planner", config=cfg)
    assert eng.config is cfg and eng._llama_kwargs(eng._context_options())["n_ctx"] == 3072


def test_save_keeps_intent_fields_and_never_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MEI_INTENT_CTX", "1536")
    cfg = Config()
    cfg.llm.intent_context_length = 1792
    cfg.llm.intent_flash_attn = True
    path = tmp_path / "config.yaml"
    cfg.save(str(path))
    back = Config.load(str(path))
    assert back.llm.intent_context_length == 1792      # was dropped by save() before
    assert back.llm.intent_flash_attn is True
    assert back.llm.planner_context_length == 4096
    assert back.llm.intent_type_k == "f16"
    assert "1536" not in path.read_text(encoding="utf-8")


def test_old_config_yaml_without_new_keys_loads_defaults(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("llm:\n  context_length: 2500\n  intent_gpu_layers: -1\n", encoding="utf-8")
    llm = Config.load(str(path)).llm
    assert (llm.intent_context_length, llm.intent_type_k, llm.intent_flash_attn) == (2048, "f16", False)


def test_kv_type_ids_match_llama_cpp():
    import llama_cpp
    assert engine._KV_TYPES == {"f16": llama_cpp.GGML_TYPE_F16, "q8_0": llama_cpp.GGML_TYPE_Q8_0}
