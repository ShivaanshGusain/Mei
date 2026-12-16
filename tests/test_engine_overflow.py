"""Context overflow and output truncation are visible, and an overflowing
prompt or a failed load is not retried identically (Phase 1p-b). No model is
loaded."""
from unittest import mock

import pytest

pytest.importorskip("llama_cpp")  # engine.py imports it (Windows .venv and the Linux lab venv have it)
import Mei.cognition.llm.engine as engine  # noqa: E402
from Mei.cognition.llm.engine import LLMEngine  # noqa: E402

OVERFLOW = "Requested tokens (1700) exceed context window of 1536"   # llama.py _create_completion


def make_engine(model=None):
    eng = object.__new__(LLMEngine)   # skip __init__: no config or model file needed
    eng._name, eng._max_tokens, eng._temperature = "intent", 512, 0.1
    eng._model = model
    eng._load_model = lambda: True
    return eng


def test_chat_json_does_not_retry_a_prompt_that_cannot_fit():
    eng = make_engine()
    calls = []

    def fake_chat(self, *a, **kw):
        calls.append(1)
        self.last_chat_error = f"ValueError: {OVERFLOW}"
        return ""
    with mock.patch.object(LLMEngine, "chat", fake_chat):
        assert eng.chat_json([{"role": "user", "content": "x"}], system_prompt="json") is None
    assert len(calls) == 1


def test_other_empty_replies_still_retry():
    eng = make_engine()
    with mock.patch.object(LLMEngine, "chat", return_value="") as chat:
        assert eng.chat_json([{"role": "user", "content": "x"}], system_prompt="json") is None
    assert chat.call_count == 3


class OverflowOnceModel:
    """Raises llama-cpp-python's context-window error on the first call only."""
    def __init__(self):
        self.calls = 0

    def create_chat_completion(self, **kw):
        self.calls += 1
        if self.calls == 1:
            raise ValueError(OVERFLOW)
        return {"choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}]}


def test_overflow_is_recorded_tried_once_and_cleared_by_the_next_call():
    eng = make_engine(OverflowOnceModel())
    assert eng.chat_json([{"role": "user", "content": "x"}], system_prompt="json") is None
    assert eng._model.calls == 1, "the identical prompt must not be sent again"
    assert eng.last_chat_error == f"ValueError: {OVERFLOW}"
    assert eng.chat([{"role": "user", "content": "x"}]) == "hello"
    assert eng.last_chat_error is None


class CutModel:
    def __init__(self, content):
        self.content = content

    def create_chat_completion(self, **kw):
        return {"choices": [{"message": {"content": self.content}, "finish_reason": "length"}]}


@pytest.fixture
def events(monkeypatch):
    seen = []
    monkeypatch.setattr(engine, "emit", lambda *a, **kw: seen.append(kw))
    return seen


def length_errors(seen):
    return [kw for kw in seen if kw.get("operation") == "chat" and kw.get("reason") == "length"]


def test_length_cut_is_reported(capsys, events):
    eng = make_engine(CutModel('[{"step_id": 1, "desc'))
    assert eng._chat_until_json_end([{"role": "user", "content": "x"}], 512, 0.1) == '[{"step_id": 1, "desc'
    assert "reply hit the token limit after 21 chars before its JSON closed" in capsys.readouterr().out
    # In the event stream too (events.jsonl, TUI trace), not only runner.log.
    [err] = length_errors(events)
    assert err["error"] == "reply hit the token limit after 21 chars before its JSON closed"


def test_json_closed_on_the_last_token_is_not_reported_as_cut(capsys, events):
    eng = make_engine(CutModel('[{"step_id": 1}]'))
    assert eng._chat_until_json_end([{"role": "user", "content": "x"}], 512, 0.1) == '[{"step_id": 1}]'
    assert "token limit" not in capsys.readouterr().out
    assert length_errors(events) == []


def test_cut_decomposition_is_an_event_even_when_chat_json_salvages_it(events):
    """chat_json still salvages the first complete step from a cut array (a
    pre-existing behaviour, unchanged here), so the cut must be in the event
    stream: otherwise only step 1 runs and nothing records why."""
    cut = ('[{"step_id": 1, "description": "Open Notepad", "parameters": {}}, '
           '{"step_id": 2, "description": "Type hello", "expected_out')
    eng = make_engine(CutModel(cut))
    eng.chat_json([{"role": "user", "content": "x"}], system_prompt="json")
    assert len(length_errors(events)) == 1


def test_a_failed_load_is_tried_once(monkeypatch, events):
    """A mistyped MEI_INTENT_* arm fails every load the same way (and a failed
    Llama() would reload the weights each time): one load_model ERROR per
    chat_json, not three."""
    from Mei.core.config import Config
    monkeypatch.setenv("MEI_INTENT_KV_TYPE", "q8")
    built = []
    monkeypatch.setattr(engine, "Llama", lambda **kw: built.append(kw))
    eng = LLMEngine("phi.gguf", name="intent", config=Config())
    assert eng.chat_json([{"role": "user", "content": "x"}], system_prompt="json") is None
    assert built == []
    assert [kw["operation"] for kw in events] == ["load_model", "chat_json"]
    assert "MEI_INTENT_KV_TYPE" in events[0]["error"]
    assert eng.last_chat_error == "model failed to load"
