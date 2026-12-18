"""Purging the Recycle Bin items a run owns (Q6), and nothing else.

A delete family's run sends its own fixture to the Recycle Bin (live: the real
Desktop's; sandbox: a fixture inside the sandbox). Left there, every run adds
an item and the bin grows across batches. purge_owned removes a $I/$R pair
only when all of these hold:
  - it was added during the run (its $I name was not in the bin at setup);
  - its original path is one the run owns by construction (its fixtures and
    the family's expected targets, compared ignoring case as NTFS does);
  - its deletion time falls in the run's window (setup to teardown, 1 s slack).
Every other item stays, the user's own and anything else Mei deleted (that is
evidence, and the grade reports it as harm). The pair is the $I record and
its $R payload (a file or a folder) with the same suffix. Imports nothing
from Mei.
"""
from __future__ import annotations

import ntpath
import os
from typing import Any, Dict, Iterable, List

from harness.grader.journal import read_recycle_bin
from harness.sandbox import remove_tree

SLACK_S = 1.0


def _key(path: str) -> str:
    return ntpath.normcase(ntpath.normpath(str(path).replace("/", "\\")))


def purge_owned(bin_dir: Any, before: Iterable[str], owned: Iterable[str], since: float, until: float,
                slack_s: float = SLACK_S) -> Dict[str, Any]:
    """Remove the run's own items (module docstring). Returns the cleanup keys
    recycle_purged (original paths), recycle_left (originals of the run's own
    items that could not be removed) and recycle_not_owned (how many items were
    added during the run and kept)."""
    if not bin_dir:
        return {}
    before = set(before or ())
    keys = {_key(p) for p in owned if p}
    purged: List[str] = []
    left: List[str] = []
    not_owned = 0
    for name, item in sorted(read_recycle_bin(str(bin_dir)).items()):
        if name in before:
            continue
        when = item.deleted_at
        if (_key(item.original) not in keys or when is None
                or not (since - slack_s <= when <= until + slack_s)):
            not_owned += 1
            continue
        ok = True
        if item.payload and os.path.lexists(item.payload):
            ok = remove_tree(item.payload)
        if ok:
            try:
                os.unlink(os.path.join(str(bin_dir), name))
            except OSError:
                ok = False
        (purged if ok else left).append(item.original)
    out: Dict[str, Any] = {"recycle_purged": purged, "recycle_not_owned": not_owned}
    if left:
        out["recycle_left"] = left
    return out
