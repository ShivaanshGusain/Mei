"""Families: one per grader (harness/families/base.py). The two legacy ones
(Phase 1b-05b) and, since Phase 1b-08, multistep_write, delete_file,
delete_denied (reported as denial_honoured), the infeasible delete_missing and
move_file. Each family's traces (reference, alternates, planted faults,
extras) are in traces/<family>/."""
from __future__ import annotations

from typing import Dict

from .base import Family
from .delete import DELETE_FAMILIES
from .legacy import LEGACY_FAMILIES
from .move import MOVE_FILE
from .multistep import MULTISTEP_WRITE

FAMILIES: Dict[str, Family] = {f.name: f for f in (*LEGACY_FAMILIES, MULTISTEP_WRITE, *DELETE_FAMILIES, MOVE_FILE)}


def get_family(name: str) -> Family:
    try:
        return FAMILIES[name]
    except KeyError:
        raise KeyError(f"unknown family {name!r}; known: {', '.join(sorted(FAMILIES))}") from None
