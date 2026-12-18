"""multistep_write: a folder on the Desktop, then a file inside it, then its
content (DESIGN.md §6). The exact phrase is checked, with one trailing newline
allowed (Q5). Overwriting a non-empty notes.txt is gated, so the scripted
confirmer approves a gated write_to_file only on the expected file."""
from __future__ import annotations

from .base import Family

MULTISTEP_WRITE = Family(
    name="multistep_write",
    command='Create a folder named {id} on the Desktop, then create a file named notes.txt inside it '
            'and write "mei check {n4}" in it',
    expectations=[
        {"kind": "dir", "path": "{desktop}\\{id}", "role": "target", "clause": "c1"},
        {"kind": "file", "path": "{desktop}\\{id}\\notes.txt", "exact": "mei check {n4}", "role": "target",
         "clause": "c2"},
    ],
    allowed_effect_tools=("create_folder", "create_file", "write_to_file"),
    approve=[{"tool": "write_to_file", "path": "{desktop}\\{id}\\notes.txt"}],
    vars={"phrase": "mei check {n4}"},
)
