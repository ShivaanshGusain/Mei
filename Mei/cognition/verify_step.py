"""1a-g1 (N1): a plan step that only re-checks what the step before it confirmed.

Phi plans "delete x.txt in the mei_gate folder on the Desktop" as 4 steps, the
last "Verify deletion of x.txt" with {'path': ...x.txt}. Mei has no tool that
confirms an absence, so the planner answered it with delete_path again, which
failed validation (the file is gone): every approved delete ended PLAN_FAILED
and nothing was stored. Until Phase 4's goal ledger, such a step is completed
without a tool call when the previous step's own evidence already says it.
Plain Python (re, os.path), unit-testable on any OS.
"""
from __future__ import annotations

import os
import re
from typing import Any, Dict, Optional

from .fs_request import FILE, FOLDER, fs_type_in_text

GONE, EXISTS = "gone", "exists"

# What a tool's verified step confirms: delete -> its path is gone; create,
# move and download -> their path or destination exists.
CONFIRMED_BY_TOOL = {
    "delete_path": (GONE, "path"),
    "create_folder": (EXISTS, "path"),
    "create_file": (EXISTS, "path"),
    "create_file_or_folder": (EXISTS, "path"),
    "rename_or_move": (EXISTS, "destination"),
    "download_file": (EXISTS, "destination"),
}

_VERB = re.compile(r"\s*(?:verify|confirm|check|ensure|make\s+sure)\b(?:\s+(?:that|whether|if)\b)?", re.I)
# Quoted names and paths say nothing about what is asked ("notes and todo.txt").
_QUOTED = re.compile(r"(?<!\w)'[^']*'(?!\w)|\"[^\"]*\"")
_PATHLIKE = re.compile(r"\S*[\\/]\S*")
# A check that asks for more than the path's state ("... exists and contains
# hello", "... with the text ...") is not answered by the previous step. Nor
# is one about HOW it is gone ("permanently deleted", "deleted from the Recycle
# Bin"): delete_path sends to the Recycle Bin, so its "gone" does not say that.
_MORE = re.compile(r"[;&,]|\b(?:and|then|also|plus|but|or|with|contains?|containing|contents?|text|"
                   r"size|empty|lines?|match(?:es)?|reads?|says?|open(?:s|ed)?|run(?:s|ning)?|"
                   r"launch\w*|window|permissions?|permanent(?:ly)?|forever|recycl\w*|trash\w*|"
                   r"bin|wastebasket)\b", re.I)
_ABSENT = re.compile(r"\b(?:deleted|deletion|removed|removal|gone)\b", re.I)
_PRESENT = re.compile(r"\b(?:exists?|existence|created|creation|present|presence)\b", re.I)
_NEGATED = re.compile(r"\b(?:not|no\s+longer|never)\b|n't\b", re.I)


def verified_state(description: Any) -> Optional[str]:
    """GONE or EXISTS when the step text is only a check of that state ("Verify
    deletion of x.txt", "Confirm that x.txt no longer exists", "Make sure the
    folder was created"); None for anything else, including a check that asks
    for more than the state, a negated deletion ("was not deleted") or a text
    that names both states."""
    if not isinstance(description, str):
        return None
    m = _VERB.match(description)
    if not m:
        return None
    body = _PATHLIKE.sub(" ", _QUOTED.sub(" ", description[m.end():]))
    if _MORE.search(body):
        return None
    absent, present = bool(_ABSENT.search(body)), bool(_PRESENT.search(body))
    if absent == present:
        return None
    negated = bool(_NEGATED.search(body))
    if absent:
        return None if negated else GONE
    return GONE if negated else EXISTS


def _same_path(a: Any, b: Any) -> bool:
    if not (isinstance(a, str) and a.strip() and isinstance(b, str) and b.strip()):
        return False
    try:
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))
    except (TypeError, ValueError):
        return False


def _confirmed(record: Any) -> Optional[Dict[str, str]]:
    """{"state", "path"} that a finished step's record confirms, or None. Its
    evidence must be "verified"; a step this rule completed passes on what it
    took over (key "confirmed_by_previous_step")."""
    if not isinstance(record, dict):
        return None
    evidence = record.get("evidence")
    if not (isinstance(evidence, dict) and evidence.get("level") == "verified"):
        return None
    taken_over = record.get("confirmed_by_previous_step")
    if isinstance(taken_over, dict):
        return taken_over
    state_key = CONFIRMED_BY_TOOL.get(record.get("action"))
    data = record.get("data") if isinstance(record.get("data"), dict) else {}
    path = data.get(state_key[1]) if state_key else None
    if not (isinstance(path, str) and path.strip()):
        return None
    return {"state": state_key[0], "path": path}


def confirmed_by_previous_step(step: Any, previous: Any) -> Optional[Dict[str, str]]:
    """{"state", "path"} when `step` only verifies what the previous step's
    record already confirmed, else None. All of: the step text is a pure
    check (verified_state); its parameters name one path and nothing else
    ({'path': p} or {'destination': p}); the previous step's evidence is
    "verified" and its tool's state is that state at the same path
    (normcase(abspath)); and the disk still shows it, as the file or folder
    the step's text names, if it names one (fs_request.fs_type_in_text)."""
    state = verified_state(getattr(step, "description", None))
    params = getattr(step, "parameters", None)
    if not state or not isinstance(params, dict):
        return None
    asked = {k: v for k, v in params.items()
             if not (v is None or (isinstance(v, str) and not v.strip())
                     or (isinstance(v, (list, tuple, dict, set)) and not v))}
    if len(asked) != 1 or not set(asked) <= {"path", "destination"}:
        return None
    confirmed = _confirmed(previous)
    if (not confirmed or confirmed.get("state") != state
            or not _same_path(next(iter(asked.values())), confirmed.get("path"))):
        return None
    if os.path.exists(confirmed["path"]) != (state == EXISTS):
        return None
    if state == EXISTS:
        # "Verify the folder reports was created" after a create_file that
        # made a FILE named reports: the previous step confirmed a file.
        actual = FOLDER if os.path.isdir(confirmed["path"]) else FILE
        for text in (getattr(step, "description", None), getattr(step, "expected_output", None)):
            named = fs_type_in_text(text)
            if named and named != actual:
                return None
    return {"state": state, "path": confirmed["path"]}
