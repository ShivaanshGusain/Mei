"""Tests for stopping the intent model once its JSON is complete (Phase 0.2a).

Two layers: the pure stop rule (Mei/cognition/llm/json_stream.py), and
LLMEngine.chat_json end to end with a fake streaming model. On machines
without llama_cpp the engine's import is satisfied by a stub; the real model
is never called.
"""
import json
import sys
import types

import pytest

from Mei.cognition.llm.json_stream import could_close_value, first_json_value_end

PLAN = [
    {"step_id": 1, "description": "Create folder", "domain": "file", "target": None,
     "parameters": {"path": "C:/Users/Asus/Desktop/x", "is_dir": True}},
    {"step_id": 2, "description": "Open it", "domain": "file", "target": None,
     "parameters": {"path": "C:/Users/Asus/Desktop/x"}},
]
PLAN_TEXT = json.dumps(PLAN, indent=2)


def test_complete_array_ends_at_its_bracket():
    text = PLAN_TEXT + "\n\nThis plan creates the folder and then opens it."
    end = first_json_value_end(text)
    assert end == len(PLAN_TEXT)
    assert json.loads(text[:end]) == PLAN


def test_unfinished_array_never_stops_at_its_first_step():
    # The first step object is complete, the array is not: stopping here would
    # silently cut the plan to one step (the bug fixed in ae896aa).
    partial = PLAN_TEXT[: PLAN_TEXT.index("},") + 1]
    assert json.loads(partial[partial.index("{"):]) == PLAN[0]
    assert first_json_value_end(partial) is None


def test_prose_and_fences_before_the_json():
    text = "Here is the plan:\n```json\n" + PLAN_TEXT + "\n```\nDone."
    end = first_json_value_end(text)
    assert end is not None and json.loads(text[text.index("["):end]) == PLAN


def test_object_root_and_brackets_inside_strings():
    obj = {"steps": [{"description": "Type ] and } literally", "parameters": {"text": "a]b}c"}}]}
    text = json.dumps(obj) + " trailing"
    assert first_json_value_end(text) == len(json.dumps(obj))


def test_malformed_first_value_never_stops_early():
    assert first_json_value_end('[1, 2,, 3] then [{"a": 1}]') is None


def test_no_json_at_all():
    assert first_json_value_end("I cannot help with that.") is None
    assert first_json_value_end("") is None


def test_cheap_precheck():
    assert could_close_value("]") and could_close_value('x"}') and not could_close_value('"path": "C:')


def test_root_json_string_never_stops_early():
    # A full generation parses '"see [1]"' as a string; stopping on the inner
    # bracket would turn it into a list.
    assert first_json_value_end('"see [1]" and more') is None
    assert first_json_value_end('  "{}"') is None


# ── chat_json end to end with a fake model that generates token by token ──────

EOS = 1


class FakeModel:
    """One token per character. Like llama-cpp-python, it consults the logits
    processor before choosing each token, and stops on end-of-sequence."""

    def __init__(self, reply):
        self.reply, self.served = reply, 0

    def token_eos(self):
        return EOS

    def detokenize(self, ids):
        return "".join(chr(i - 10) for i in ids if i != EOS).encode("utf-8")

    def create_chat_completion(self, messages, max_tokens, temperature, logits_processor=None):
        prompt = [ord("p") + 10] * 5
        out = []
        for ch in self.reply:
            scores = [0.0] * 0x3100                # covers Devanagari (U+0900–U+097F)
            scores[ord(ch) + 10] = 5.0                  # the model "wants" the next character
            if logits_processor is not None:
                scores = logits_processor(prompt + out, scores)
            choice = max(range(len(scores)), key=lambda i: scores[i])
            if choice == EOS:
                break
            out.append(choice)
            self.served = len(out)
        return {"choices": [{"message": {"content": self.detokenize(out).decode("utf-8")}}]}


@pytest.fixture
def engine_cls(monkeypatch):
    try:
        import llama_cpp  # noqa: F401  (real package on Windows)
    except ImportError:
        fake = types.ModuleType("llama_cpp")
        fake.Llama = object
        class LogitsProcessorList(list):        # same contract as llama_cpp's
            def __call__(self, input_ids, scores):
                for proc in self:
                    scores = proc(input_ids, scores)
                return scores
        fake.LogitsProcessorList = LogitsProcessorList
        grammar = types.ModuleType("llama_cpp.llama_grammar")
        grammar.LlamaGrammar = object
        fake.llama_grammar = grammar
        monkeypatch.setitem(sys.modules, "llama_cpp", fake)
        monkeypatch.setitem(sys.modules, "llama_cpp.llama_grammar", grammar)
        monkeypatch.delitem(sys.modules, "Mei.cognition.llm.engine", raising=False)
    from Mei.cognition.llm.engine import LLMEngine
    return LLMEngine


def make_engine(engine_cls, reply):
    eng = engine_cls.__new__(engine_cls)     # skip __init__: no config or model file needed
    eng._name, eng._max_tokens, eng._temperature = "intent", 512, 0.1
    eng._model = FakeModel(reply)
    eng._load_model = lambda: True
    return eng


def test_chat_json_stops_at_the_closing_bracket_and_returns_the_same_plan(engine_cls):
    tail = "\n\nExplanation: " + "the model keeps talking. " * 40
    eng = make_engine(engine_cls, PLAN_TEXT + tail)
    assert eng.chat_json([{"role": "user", "content": "x"}], system_prompt="Return JSON.") == PLAN
    assert eng._model.served == len(PLAN_TEXT), "generation should end exactly at the closing bracket"


def test_text_before_the_json_is_kept_and_parsed_as_before(engine_cls):
    eng = make_engine(engine_cls, "Here is the plan:\n" + PLAN_TEXT + "\nHope this helps.")
    assert eng.chat_json([{"role": "user", "content": "x"}], system_prompt="Return JSON.") == PLAN


def test_full_generation_when_json_never_completes(engine_cls):
    reply = "Sorry, " + PLAN_TEXT[:40]
    eng = make_engine(engine_cls, reply)
    assert eng.chat_json([{"role": "user", "content": "x"}], system_prompt="Return JSON.", max_retries=0) is None
    assert eng._model.served == len(reply)


def test_non_ascii_values_survive(engine_cls):
    plan = [{"step_id": 1, "parameters": {"path": "C:/Users/Asus/Desktop/नमस्ते"}}]
    eng = make_engine(engine_cls, json.dumps(plan, ensure_ascii=False) + " trailing")
    assert eng.chat_json([{"role": "user", "content": "x"}], system_prompt="Return JSON.") == plan


def test_plain_chat_is_unchanged(engine_cls):
    eng = make_engine(engine_cls, "  hello  ")
    assert eng.chat([{"role": "user", "content": "x"}]) == "hello"
