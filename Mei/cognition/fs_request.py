"""What a plan step asks to create: a folder, a file, or unclear (None).

Read from the intent model's own step text (description, then expected_output),
independent of the tool the planner picked, so a wrong pick can be caught.
Plain Python (re only), unit-testable on any OS. Used by retrieval (which create
tool goes first), the planner's pre-execution gate and the step evaluator.
"""
from __future__ import annotations

import re
from typing import Any, Optional

FOLDER, FILE = "folder", "file"
CREATE_TOOL_TYPES = {"create_folder": FOLDER, "create_file": FILE}
CREATE_TOOL_FOR_TYPE = {FOLDER: "create_folder", FILE: "create_file"}
# Before 1a.8 one tool did both, steered by is_dir. Still registered (hidden from
# the planner) so episodes stored in memory replay; read is_dir like the handler.
LEGACY_CREATE_TOOL = "create_file_or_folder"

_FOLDER_WORD = r"(?:sub-?)?folders?|(?:sub-?)?director(?:y|ies)|dir"
_WORD = _FOLDER_WORD + r"|file"
_VERB = r"creat\w*|make|makes|making|made|add|adds|added|adding|mkdir"
_DET = r"the|my|your|our|their|his|her|its|a|an|this|that|these|those"
_GAP = r"\W+(?:[\w'.-]+\W+){0,3}?"                     # up to 3 words in between
_PATHLIKE = re.compile(r"\S*[\\/]\S*")                 # C:/x/folder/a.txt says nothing
_NOISE = re.compile(r"\bfile\s+(?:explorer|manager)\b", re.I)
# A folder word that only says WHERE ("in the Projects folder", "inside my
# Documents directory", "to the project folder") is never the thing created.
# Up to 3 name words; a determiner, and/or or a create verb ends the phrase, so
# "In Desktop a folder named x" and "to create a folder" keep their folder.
_LOCATION = re.compile(
    r"\b(?:in|inside|into|within|under|to|onto|on|at|from|for|of)\s+(?:(?:" + _DET + r")\s+)?"
    r"(?:(?!(?:" + _DET + r"|and|or|" + _VERB + r")\b)[\w'.-]+\s+){0,3}?"
    r"(?:" + _FOLDER_WORD + r")\b", re.I)
_CREATED = re.compile(r"\b(?:create|make|add)\b" + _GAP + r"(" + _WORD + r")\b", re.I)
_ALSO = re.compile(r"(?:\band\b|\bor\b|\bplus\b|&)" + _GAP + r"(" + _WORD + r")\b", re.I)
_ANY = re.compile(r"\b(" + _WORD + r")\b", re.I)
_CREATION = re.compile(r"\b(?:" + _VERB + r")\b", re.I)


def _clean(text: str) -> str:
    return _NOISE.sub(" ", _PATHLIKE.sub(" ", text))


def _kind(word: str) -> str:
    return FILE if word.lower() == "file" else FOLDER


def fs_type_in_text(text: Any) -> Optional[str]:
    """The thing right after a create verb ("create a new text file ...") wins;
    otherwise the only type the text mentions. Both coordinated ("a folder and a
    file") or neither -> None. Location phrases are dropped first, so
    "Create notes.txt in the Projects folder" names no type (no gate)."""
    if not isinstance(text, str) or not text.strip():
        return None
    t = _LOCATION.sub(" ", _clean(text))
    m = _CREATED.search(t)
    if m:
        kind = _kind(m.group(1))
        if any(_kind(c.group(1)) != kind for c in _ALSO.finditer(t, m.end(1))):
            return None
        return kind
    kinds = {_kind(w) for w in _ANY.findall(t)}
    return kinds.pop() if len(kinds) == 1 else None


def _requested(description: Any, expected_output: Any) -> Optional[str]:
    texts = [t for t in (description, expected_output) if isinstance(t, str)]
    # A navigate step that says "directory" asks for nothing.
    if not any(_CREATION.search(_clean(t)) for t in texts):
        return None
    for t in texts:
        kind = fs_type_in_text(t)
        if kind:
            return kind
    return None


def requested_fs_type(step: Any) -> Optional[str]:
    """None unless the step asks to create something; then the description
    decides, else expected_output. Reads attributes with getattr, so any
    step-like object works."""
    return _requested(getattr(step, "description", None), getattr(step, "expected_output", None))


def requested_fs_type_in_text(text: Any) -> Optional[str]:
    """Same rule for a bare description (retrieval only sees the description)."""
    return _requested(text, None)


def _as_bool(value: Any) -> bool:
    # A copy of fs_write._as_bool (that module needs Windows-only imports):
    # the string "false" is False.
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return bool(value)


def produced_fs_type(action: Any, params: Any = None) -> Optional[str]:
    """What `action` would create: the new tools by name, the legacy alias by
    is_dir (missing or null means a file, as in the handler); None otherwise."""
    if not isinstance(action, str):
        return None
    if action in CREATE_TOOL_TYPES:
        return CREATE_TOOL_TYPES[action]
    if action == LEGACY_CREATE_TOOL:
        value = (params if isinstance(params, dict) else {}).get("is_dir")
        return FOLDER if value is not None and _as_bool(value) else FILE
    return None


def create_type_mismatch(step: Any, action: Any, params: Any = None) -> Optional[str]:
    """Error text if `action` would create the other type than the step asks for."""
    made = produced_fs_type(action, params)
    asked = requested_fs_type(step) if made else None
    if not asked or asked == made:
        return None
    return (f"BLOCKED: this step asks for a {asked}, but {action} would make a {made}. "
            f"Use {CREATE_TOOL_FOR_TYPE[asked]}.")
