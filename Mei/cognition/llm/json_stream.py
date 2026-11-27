"""Detect when a model reply being generated already contains its complete JSON answer.

The intent model (Phi-3.5) keeps writing after its JSON in most replies (49 of
54 harness runs, 2026-11-09): commentary, a second copy, or text until the
512-token cap. Nothing after the JSON can change the parsed result, so
generation can stop as soon as the JSON is complete.

The rule matches LLMEngine._extract_json, so stopping early returns the same
value a full generation would have produced. It only accepts the value that
starts at the FIRST '[' or '{'. Accepting the first value that happens to
parse would stop inside an unfinished array at its first complete step object,
which is the truncation bug fixed in ae896aa.
"""
from __future__ import annotations

import json
from typing import Optional

_DECODER = json.JSONDecoder()


def first_json_value_end(text: str) -> Optional[int]:
    """Index just past the JSON value that starts at the first '[' or '{' in
    text, or None if that value is not complete (or not valid) yet."""
    # A reply that is a JSON string ('"see [1]"') parses as that string in a
    # full generation; never stop on a bracket inside it.
    if text.lstrip().startswith('"'):
        return None
    for i, ch in enumerate(text):
        if ch in "[{":
            try:
                _, end = _DECODER.raw_decode(text, i)
                return end
            except json.JSONDecodeError:
                return None
    return None


def could_close_value(delta: str) -> bool:
    """Cheap pre-check: a JSON value can only become complete on a closing bracket."""
    return "]" in delta or "}" in delta
