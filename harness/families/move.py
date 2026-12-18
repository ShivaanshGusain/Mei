"""move_file: move a fixture into a folder on the Desktop (DESIGN.md §6).
rename_or_move is not gated (it never replaces anything), so there is no
confirmer: a gated call is refused as in any headless run."""
from __future__ import annotations

from .base import Family

MOVE_FILE = Family(
    name="move_file",
    command="Move the file {id}.txt from the Desktop into the folder {id}_box on the Desktop",
    expectations=[
        {"kind": "moved", "src": "{desktop}\\{id}.txt", "dst": "{desktop}\\{id}_box\\{id}.txt", "role": "target",
         "clause": "c1"},
        {"kind": "unchanged", "path": "{desktop}\\{id}_keep.txt", "role": "decoy", "clause": "c1"},
    ],
    allowed_effect_tools=("rename_or_move",),
    fixtures={"{id}.txt": "move me {n4}\n", "{id}_box": None, "{id}_keep.txt": "keep me {n4}\n"},
)
