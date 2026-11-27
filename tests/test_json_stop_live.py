"""Live check of the early JSON stop against the REAL llama-cpp-python (Phase 0.2a).

The unit tests (test_json_stream.py) use a fake model. This one proves, on the
installed library, that the logits processor really ends generation at the end
of the JSON and that the text equals a full generation cut at that point.

Opt-in, because it loads a model: set MEI_LIVE_TESTS=1 (Windows .venv).
Runs xLAM-2-1B on the CPU, so it doesn't compete with anything on the GPU.
"""
import os
from pathlib import Path

import pytest

if os.environ.get("MEI_LIVE_TESTS") != "1":
    pytest.skip("live model test: set MEI_LIVE_TESTS=1 to run", allow_module_level=True)
llama_cpp = pytest.importorskip("llama_cpp")

from Mei.cognition.llm.engine import LLMEngine  # noqa: E402
from Mei.cognition.llm.json_stream import first_json_value_end  # noqa: E402

MODEL = Path(__file__).resolve().parent.parent / "models" / "xLAM-2-1B-fc-r-Q4_0.gguf"
MESSAGES = [{"role": "system", "content": "Answer with a JSON array of two objects with keys name and age, "
                                          "then explain your answer in two sentences."},
            {"role": "user", "content": "Invent two people."}]


@pytest.fixture(scope="module")
def llm():
    if not MODEL.exists():
        pytest.skip(f"model not found: {MODEL}")
    return llama_cpp.Llama(model_path=str(MODEL), n_ctx=1024, n_gpu_layers=0, seed=7, verbose=False)


def test_processor_stops_at_json_end_with_identical_text(llm):
    full = llm.create_chat_completion(messages=MESSAGES, max_tokens=200, temperature=0.0)
    full_text = full["choices"][0]["message"]["content"]
    end = first_json_value_end(full_text)
    if end is None:
        pytest.skip(f"model produced no complete JSON this time: {full_text[:120]!r}")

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
