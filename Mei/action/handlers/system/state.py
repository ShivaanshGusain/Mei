"""
Working directory state management.
The cwd is stored in ExecutionContext.variables, not os.chdir() — the
process's real working directory is never touched, so this is safe to
call repeatedly from a ReAct loop without side effects on other tools.
"""
import os
from pathlib import Path
from typing import Dict, Any, Tuple, Optional

from ....core.config import ActionResult
from ...context import ExecutionContext
from .guardrails import validate_path_safe


# ═══════════════════════════════════════════════════
# change_directory
# ═══════════════════════════════════════════════════

CHANGE_DIR_SCHEMA = {
    "path": {"type": "str", "required": True,
             "description": "Directory path to change to"},
}

def change_dir_validate(params):
    path = params.get("path")
    if not path:
        return (False, "Missing 'path' parameter")
    valid, err, resolved = validate_path_safe(path, must_exist=True)
    if not valid:
        return (False, err)
    if not resolved.is_dir():
        return (False, f"Not a directory: {resolved}")
    return (True, None)

def change_dir_execute(params, context):
    valid, err, path = validate_path_safe(params["path"], must_exist=True)
    if not valid:
        return ActionResult(
            success=False,
            error=err,
            error_code="not_found",
            method_used="context"
        )

    old_cwd = context.get_variable("cwd", os.getcwd())
    context.set_variable("cwd", str(path))

    return ActionResult(
        success=True,
        data={
            "old_cwd": old_cwd,
            "new_cwd": str(path),
        },
        method_used="context"
    )


# ═══════════════════════════════════════════════════
# open_folder
# ═══════════════════════════════════════════════════
# "Open the Downloads folder" is ambiguous: the user may want to *see* the
# folder, or want the next steps to work inside it ("...and open report.pdf").
# This tool does both, so the small planner model never has to pick a reading
# (user decision, 2026-11-09). Both halves are read-only and easy to undo.

OPEN_FOLDER_SCHEMA = {
    "path": {"type": "str", "required": True,
             "description": "Folder to open, e.g. Downloads or C:/Users/Asus/Desktop"},
}

def open_folder_validate(params):
    # Same rules as change_directory: the path must exist and be a directory.
    return change_dir_validate(params)

def open_folder_execute(params, context):
    valid, err, path = validate_path_safe(params["path"], must_exist=True)
    if not valid:
        return ActionResult(success=False, error=err, error_code="not_found",
                            method_used="explorer")
    # Never hand a *file* to the shell: os.startfile on a file runs or opens
    # it with its default program. Only directories get opened here.
    if not path.is_dir():
        return ActionResult(success=False, error=f"Not a directory: {path}",
                            error_code="not_a_directory", method_used="explorer")

    opener = getattr(os, "startfile", None)  # Windows only
    if opener is None:
        return ActionResult(success=False, error="open_folder needs Windows (os.startfile)",
                            error_code="unsupported", method_used="explorer")
    try:
        opener(str(path))  # opens a File Explorer window; doesn't block
    except OSError as e:
        return ActionResult(success=False, error=f"Could not open {path} in File Explorer: {e}",
                            method_used="explorer")

    # Only after the folder is shown: make it the working folder for later
    # steps, exactly as change_directory does (virtual cwd, no os.chdir).
    old_cwd = context.get_variable("cwd", os.getcwd())
    context.set_variable("cwd", str(path))
    return ActionResult(
        success=True,
        data={
            "path": str(path),          # the file-domain step check reads this
            "opened_in_explorer": True,
            "old_cwd": old_cwd,
            "new_cwd": str(path),
        },
        method_used="explorer"
    )


# ═══════════════════════════════════════════════════
# get_cwd
# ═══════════════════════════════════════════════════

GET_CWD_SCHEMA = {}

def get_cwd_validate(params):
    return (True, None)

def get_cwd_execute(params, context):
    cwd = context.get_variable("cwd", os.getcwd())

    return ActionResult(
        success=True,
        data={
            "cwd": cwd,
            "exists": Path(cwd).exists(),
        },
        method_used="context"
    )