"""Families: one per grader (harness/families/base.py). Phase 1b-05b ships the
two legacy families; the new ones (multistep_write, delete_file, delete_denied,
delete_missing, move_file) come with Phase 1b-08. Each family's traces
(reference, alternates, planted faults) are in traces/<family>/."""
from __future__ import annotations

from typing import Dict

from .base import Family
from .legacy import LEGACY_FAMILIES

FAMILIES: Dict[str, Family] = {f.name: f for f in LEGACY_FAMILIES}


def get_family(name: str) -> Family:
    try:
        return FAMILIES[name]
    except KeyError:
        raise KeyError(f"unknown family {name!r}; known: {', '.join(sorted(FAMILIES))}") from None
