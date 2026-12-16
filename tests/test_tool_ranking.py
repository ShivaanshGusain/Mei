"""Tests for example-augmented tool ranking (Mei/cognition/tool_ranking.py).

Toy 2-D embeddings stand in for the sentence-transformer, so this runs anywhere.
The real-embedding check is harness/probe_retrieval.py (Windows).
"""
from Mei.cognition.tool_ranking import rank_tools, resolve_anchor, score_tools

# Directions: x = "creating things", y = "going to a folder".
# change_directory's *description* points the wrong way (like "Change the
# working directory for subsequent shell commands" vs "Navigate to User
# Desktop"); its example is worded like a real navigation step.
DESC = {"create_file_or_folder": [1.0, 0.0],
        "change_directory": [0.9, -0.44],
        "click": [0.7, -0.7]}
EXAMPLES = {"change_directory": [[0.05, 1.0]]}
NAVIGATE_STEP = [0.2, 0.98]


def test_without_examples_the_description_misses_the_step():
    s = score_tools(NAVIGATE_STEP, DESC)
    assert s["change_directory"] < s["create_file_or_folder"]
    assert rank_tools(s, anchor=None, top_k=1) == ["create_file_or_folder"]


def test_example_brings_the_tool_onto_the_menu():
    s = score_tools(NAVIGATE_STEP, DESC, EXAMPLES)
    assert s["change_directory"] > 0.95
    assert rank_tools(s, anchor=None, top_k=1) == ["change_directory"]


def test_tools_without_examples_are_scored_exactly_as_before():
    before = score_tools(NAVIGATE_STEP, DESC)
    after = score_tools(NAVIGATE_STEP, DESC, EXAMPLES)
    assert after["create_file_or_folder"] == before["create_file_or_folder"]
    assert after["click"] == before["click"]


def test_examples_never_lower_a_score():
    before = score_tools([1.0, 0.0], DESC)
    after = score_tools([1.0, 0.0], DESC, EXAMPLES)
    assert all(after[n] >= before[n] for n in DESC)


def test_anchor_always_first_and_menu_size_kept():
    s = score_tools(NAVIGATE_STEP, DESC, EXAMPLES)
    assert rank_tools(s, anchor="create_file_or_folder", top_k=2) == ["create_file_or_folder", "change_directory"]
    assert rank_tools(s, anchor="click", top_k=2) == ["click", "change_directory"]
    assert len(rank_tools(s, anchor=None, top_k=2)) == 2


def test_resolve_anchor_group():
    # 1a.8: the file domain anchors a group; the requested create tool goes first.
    group = ("create_folder", "create_file")
    assert resolve_anchor(group, "create_file") == "create_file"
    assert resolve_anchor(group, None, {"create_file": 0.9, "create_folder": 0.1}) == "create_file"
    assert resolve_anchor(group, None, {"create_file": 0.5, "create_folder": 0.5}) == "create_folder"
    assert resolve_anchor(group, None, {"click": 0.9}) == "create_folder"
    assert resolve_anchor(group) == "create_folder"
    assert resolve_anchor(group, "launch_app") == "create_folder"
    assert resolve_anchor("launch_app", "create_file") == "launch_app"
    assert resolve_anchor(None) is None
    assert resolve_anchor(()) is None


# 1a.2: tools switched off by policy never reach a menu.
POLICY_SCORES = {"run_shell_command": .9, "get_cwd": .8, "change_directory": .7, "open_folder": .6,
                 "list_files": .5, "kill_process": .4, "x": .3}


def test_excluded_tool_never_ranked():
    off = {"run_shell_command", "kill_process"}
    assert rank_tools(POLICY_SCORES, None, 5, exclude=off) == ["get_cwd", "change_directory", "open_folder",
                                                               "list_files", "x"]
    assert rank_tools(POLICY_SCORES, None, 7, exclude=off) == ["get_cwd", "change_directory", "open_folder",
                                                               "list_files", "x"]


def test_excluded_anchor_is_not_forced():
    off = {"run_shell_command", "kill_process"}
    assert rank_tools(POLICY_SCORES, "run_shell_command", 5, exclude=off) == [
        "get_cwd", "change_directory", "open_folder", "list_files", "x"]
    assert rank_tools(POLICY_SCORES, "kill_process", 2, exclude=off) == ["get_cwd", "change_directory"]
    # An anchor that is not excluded is still forced first.
    assert rank_tools(POLICY_SCORES, "x", 3, exclude=off) == ["x", "get_cwd", "change_directory"]


def test_exclude_default_is_old_behaviour():
    assert rank_tools(POLICY_SCORES, "run_shell_command", 5) == [
        "run_shell_command", "get_cwd", "change_directory", "open_folder", "list_files"]
    assert rank_tools(POLICY_SCORES, "kill_process", 3) == ["kill_process", "run_shell_command", "get_cwd"]
    assert rank_tools(POLICY_SCORES, "kill_process", 3, exclude=()) == rank_tools(POLICY_SCORES, "kill_process", 3)
    assert POLICY_SCORES["run_shell_command"] == .9, "the caller's scores are not modified"
