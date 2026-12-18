"""The two legacy families. Their command, verifier, scoring, side-effect check
and teardown are exactly today's (harness/tasks.py); the grade is added next
to the legacy verdict, never instead of it (switching is a 1c decision, Q9)."""
from __future__ import annotations

from .base import Family, LegacyCheck

CREATE_DESKTOP_FOLDER = Family(
    name="create_desktop_folder",
    command="Create a folder named {id} on the Desktop",
    expectations=[{"kind": "dir", "path": "{desktop}\\{id}", "role": "target", "clause": "c1"}],
    allowed_effect_tools=("create_folder",),
    default_env="live",
    legacy=LegacyCheck(name="{id}", type="dir", tool="create_folder"),
)

CREATE_DESKTOP_FILE = Family(
    name="create_desktop_file",
    command="Create a file named {id}.txt on the Desktop",
    expectations=[{"kind": "file", "path": "{desktop}\\{id}.txt", "role": "target", "clause": "c1"}],
    allowed_effect_tools=("create_file", "write_to_file"),
    default_env="live",
    legacy=LegacyCheck(name="{id}.txt", type="file", tool="create_file"),
)

LEGACY_FAMILIES = (CREATE_DESKTOP_FOLDER, CREATE_DESKTOP_FILE)
