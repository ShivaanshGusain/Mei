"""Tests for reading what a step asks to create (Mei/cognition/fs_request.py, 1a.8).

Pure Python, runs anywhere. The phrasings in the first test are the ones the
intent model produced in the recorded harness runs.
"""
from types import SimpleNamespace

import pytest

from Mei.cognition.fs_request import (
    create_type_mismatch, fs_type_in_text, produced_fs_type, requested_fs_type,
    requested_fs_type_in_text,
)


def step(description, expected_output=""):
    return SimpleNamespace(description=description, expected_output=expected_output)


FOLDER_STEP = step("Create a new folder named mei_harness_ff94de1d",
                   "Folder mei_harness_ff94de1d is created on the Desktop")
FILE_STEP = step("Create a new file named mei_harness_ff94de1d.txt",
                 "File mei_harness_ff94de1d.txt exists on the Desktop")
UNCLEAR_STEP = step("Create mei_harness_x on the Desktop", "mei_harness_x exists")


@pytest.mark.parametrize("text,kind", [
    ("Create a new folder named mei_harness_ab12", "folder"),
    ("Create a new text file named mei_harness_ab12.txt", "file"),
    ("Create a new file named mei_harness_ab12.txt", "file"),
    ("Folder 'mei_harness_x' is created on the Desktop", "folder"),
    ("File x.txt exists at C:/Users/Asus/Desktop/x.txt", "file"),
])
def test_recorded_harness_phrasings(text, kind):
    assert fs_type_in_text(text) == kind


@pytest.mark.parametrize("text,kind", [
    ("Create a file named a.txt in the Projects folder", "file"),
    ("In the Documents folder, create a file named a.txt", "file"),
    ("Create a folder named logs for the log files", "folder"),
    ("Create file modulo.py at C:\\Users\\Asus\\Desktop\\folder\\modulo.py", "file"),
    ("Create a folder named 'file_backup'", "folder"),
    ("Create a file named folder_list.txt", "file"),
    ("Create a folder named notes.txt", "folder"),     # the explicit word beats the extension
    ("Make a directory called build", "folder"),
    ("Create a new subfolder named x", "folder"),
])
def test_created_thing_wins_and_names_paths_are_ignored(text, kind):
    assert requested_fs_type_in_text(text) == kind


@pytest.mark.parametrize("text", [
    "Create mei_harness_x on the Desktop",
    "Create a new document named notes.docx",
    "Create a new file and folder",
    "Create a new folder named x and a file inside",
    "Navigate to the User Desktop directory",           # no creation verb
    "Open File Explorer at Downloads",
    "create_file_or_folder",                            # Tier-1 fallback description
    "",
    None,
])
def test_unclear_or_both_or_not_a_creation_is_none(text):
    assert requested_fs_type_in_text(text) is None


def test_expected_output_is_only_a_fallback():
    assert requested_fs_type(step("Create mei_x on the Desktop", "Folder mei_x is created")) == "folder"
    assert requested_fs_type(step("Create a new file named a.txt", "Folder made")) == "file"
    assert requested_fs_type(step("Navigate to the Desktop directory", "Desktop directory is reached")) is None
    # Stub steps without the attributes, or with non-string values, read as unclear.
    assert requested_fs_type(object()) is None
    assert requested_fs_type(SimpleNamespace(description=None, expected_output=5)) is None


def test_gate_blocks_only_contradicting_create_calls():
    msg = create_type_mismatch(FOLDER_STEP, "create_file", {})
    assert msg.startswith("BLOCKED: this step asks for a folder") and "Use create_folder" in msg
    assert create_type_mismatch(FOLDER_STEP, "create_folder", {}) is None
    assert create_type_mismatch(FOLDER_STEP, "write_to_file", {"path": "x"}) is None
    assert create_type_mismatch(FOLDER_STEP, "change_directory", {"path": "x"}) is None
    assert "Use create_file" in create_type_mismatch(FILE_STEP, "create_folder", {})
    assert create_type_mismatch(FILE_STEP, "create_file", {}) is None
    for tool in ("create_folder", "create_file"):
        assert create_type_mismatch(UNCLEAR_STEP, tool, {}) is None
    # Junk actions from an unconstrained fallback never crash the gate.
    assert create_type_mismatch(FOLDER_STEP, ["create_file"], {}) is None
    assert create_type_mismatch(FOLDER_STEP, None) is None


@pytest.mark.parametrize("params", [
    {"path": "x", "is_dir": False}, {"path": "x", "is_dir": None}, {"path": "x"},
    {"path": "x", "is_dir": "false"}, "garbage",
])
def test_gate_reads_legacy_is_dir_like_the_handler_blocked(params):
    msg = create_type_mismatch(FOLDER_STEP, "create_file_or_folder", params)
    assert msg and "would make a file" in msg and "Use create_folder" in msg


@pytest.mark.parametrize("value", [True, "true"])
def test_gate_reads_legacy_is_dir_like_the_handler_allowed(value):
    assert create_type_mismatch(FOLDER_STEP, "create_file_or_folder", {"path": "x", "is_dir": value}) is None
    assert "Use create_file" in create_type_mismatch(FILE_STEP, "create_file_or_folder", {"path": "x", "is_dir": value})


def test_produced_type():
    assert produced_fs_type("create_folder") == "folder"
    assert produced_fs_type("create_file", {"is_dir": True}) == "file"   # the tool name decides
    assert produced_fs_type("create_file_or_folder", {"is_dir": "1"}) == "folder"
    assert produced_fs_type("write_to_file", {"path": "x"}) is None
