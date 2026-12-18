"""Phase 1b-01: the grader's World and its own copy of the executor's path rules.

The rules are tested on synthetic relative, home-folder, OneDrive, context-cwd,
process-cwd and '~' cases (the recorded runs only hold absolute paths, so they
can't exercise the rewrite), in Windows semantics on any OS.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from harness.grader import paths
from harness.grader.paths import World, fill, fill_path, host_lookup, is_within, path_key, resolve, \
    resolve_mei, same_path, to_host, to_virtual
from harness.grader.trace import load_trace, resolver_mismatches

REPO = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "recorded"
HOME = "C:\\Users\\Asus"
REPO_CWD = "C:\\Users\\Asus\\Projects\\Mei"


def real_world(**kw) -> World:
    """Real mode on Windows: Mei paths are host paths. Nothing is stat'ed on Linux."""
    base = dict(os="nt", home=HOME, desktop=HOME + "\\Desktop", documents=HOME + "\\Documents",
                downloads=HOME + "\\Downloads", proc_cwd=REPO_CWD, run_id="mei_harness_0000abcd")
    base.update(kw)
    return World(**base)


@pytest.fixture
def mock_world(tmp_path) -> World:
    """Mock mode on this host: C:\\Users\\Asus maps into tmp_path/home."""
    home = tmp_path / "home"
    for sub in ("Desktop", "Documents", "Downloads"):
        (home / sub).mkdir(parents=True)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    return World(os="posix" if paths.os.name != "nt" else "nt", mode="mock", env="sandbox",
                 home=str(home), desktop=str(home / "Desktop"), documents=str(home / "Documents"),
                 downloads=str(home / "Downloads"), proc_cwd=str(cwd), sandbox_root=str(tmp_path),
                 virtual={HOME: str(home), REPO_CWD: str(cwd)}, run_id="mei_harness_0000abcd")


# --- the copied constants stay in sync with the executor's source ---------------

def _execute_single_action():
    tree = ast.parse((REPO / "Mei" / "action" / "executor.py").read_text(encoding="utf-8"))
    return next(n for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef) and n.name == "execute_single_action")


def test_path_keys_match_the_executor():
    fn = _execute_single_action()
    assign = next(n for n in ast.walk(fn) if isinstance(n, ast.Assign)
                  and getattr(n.targets[0], "id", "") == "PATH_KEYS")
    assert ast.literal_eval(assign.value) == paths.PATH_KEYS


def test_home_folders_match_the_executor():
    fn = _execute_single_action()
    sets = [ast.literal_eval(n) for n in ast.walk(fn) if isinstance(n, ast.Set)]
    assert set(paths.HOME_FOLDERS) in [set(s) for s in sets]


# --- resolve: the executor's rewrite --------------------------------------------

@pytest.mark.parametrize("raw, ctx, expected", [
    # absolute: only normalised (Path.resolve on Windows turns / into \)
    ("C:/Users/Asus/Desktop/x", None, HOME + "\\Desktop\\x"),
    ("C:\\Users\\Asus\\Desktop\\x", "C:\\Elsewhere", HOME + "\\Desktop\\x"),
    # a home folder name as the first segment, any case, either separator
    ("Desktop\\x.txt", None, HOME + "\\Desktop\\x.txt"),
    ("desktop/x.txt", None, HOME + "\\desktop\\x.txt"),
    ("DOWNLOADS\\a\\b", None, HOME + "\\DOWNLOADS\\a\\b"),
    ("Videos", None, HOME + "\\Videos"),
    # ...wins over the context cwd
    ("Desktop\\x.txt", "C:\\Users\\Asus\\Projects", HOME + "\\Desktop\\x.txt"),
    # otherwise the context cwd, then the process cwd
    ("notes.txt", "C:\\Users\\Asus\\Desktop", HOME + "\\Desktop\\notes.txt"),
    ("notes.txt", None, REPO_CWD + "\\notes.txt"),
    ("sub\\notes.txt", None, REPO_CWD + "\\sub\\notes.txt"),
    ("", None, REPO_CWD),
    # a name that only starts like a home folder is not one
    ("Desktops\\x", None, REPO_CWD + "\\Desktops\\x"),
    # '..' and '.' collapse, as Path.resolve does
    ("Desktop\\..\\Documents\\x", None, HOME + "\\Documents\\x"),
    ("C:/Users/Asus/./Desktop/../Desktop/y", None, HOME + "\\Desktop\\y"),
    # '~' expands only when no cwd was joined in front of it
    ("~\\x.txt", None, HOME + "\\x.txt"),
    ("~/Desktop/x", None, HOME + "\\Desktop\\x"),
    ("~\\x.txt", "C:\\Users\\Asus\\Desktop", HOME + "\\Desktop\\~\\x.txt"),
    # rooted without a drive takes the process cwd's drive
    ("\\temp\\x", None, "C:\\temp\\x"),
])
def test_resolve_copies_the_executor_rules(raw, ctx, expected):
    assert resolve_mei(raw, real_world(), ctx) == expected
    assert resolve(raw, real_world(), ctx) == expected  # real mode: host == Mei


def test_resolve_rejects_what_mei_cannot_place():
    assert resolve_mei("~other\\x", real_world()) is None
    assert resolve_mei(None, real_world()) is None
    assert resolve_mei(42, real_world()) is None


def test_relative_windows_path_lands_in_the_sandbox_on_any_os(mock_world):
    # The critique's case: pathlib on Linux would see one segment 'Desktop\x.txt'.
    target = Path(mock_world.desktop) / "mei_harness_0000abcd.txt"
    assert resolve("Desktop\\mei_harness_0000abcd.txt", mock_world) == str(target)
    assert resolve("C:\\Users\\Asus\\Desktop\\mei_harness_0000abcd.txt", mock_world) == str(target)
    assert resolve("x.txt", mock_world) == str(Path(mock_world.proc_cwd) / "x.txt")
    assert resolve("~/x.txt", mock_world) == str(Path(mock_world.home) / "x.txt")


def test_context_cwd_recorded_as_a_host_path_is_mapped_back(mock_world):
    # Mock runs log resolved paths as host paths; the context cwd follows them.
    assert resolve("notes.txt", mock_world, ctx_cwd=mock_world.desktop) == \
        str(Path(mock_world.desktop) / "notes.txt")
    assert resolve("notes.txt", mock_world, ctx_cwd=HOME + "\\Documents") == \
        str(Path(mock_world.documents) / "notes.txt")


def test_onedrive_only_when_that_exact_path_exists(mock_world):
    home = Path(mock_world.home)
    assert resolve("Desktop\\a.txt", mock_world) == str(home / "Desktop" / "a.txt")
    (home / "OneDrive" / "Desktop").mkdir(parents=True)
    # The parent exists but not the path itself: still the plain home folder.
    assert resolve("Desktop\\a.txt", mock_world) == str(home / "Desktop" / "a.txt")
    (home / "OneDrive" / "Desktop" / "a.txt").write_text("x", encoding="utf-8")
    assert resolve("Desktop\\a.txt", mock_world) == str(home / "OneDrive" / "Desktop" / "a.txt")
    # ...matched ignoring case, as on NTFS.
    assert resolve("desktop\\A.TXT", mock_world) == str(home / "OneDrive" / "desktop" / "A.TXT")


def test_a_host_path_inside_the_map_resolves_to_itself(mock_world):
    target = str(Path(mock_world.desktop) / "x.txt")
    assert resolve(target, mock_world) == target
    assert resolve_mei(target, mock_world) == HOME + "\\Desktop\\x.txt"


def test_a_path_outside_the_virtual_map_has_no_host(mock_world):
    assert resolve_mei("C:\\Windows\\x", mock_world) == "C:\\Windows\\x"
    assert resolve("C:\\Windows\\x", mock_world) is None
    assert path_key("C:\\Windows\\x", mock_world) is None


# --- to_host / to_virtual / keys -------------------------------------------------

def test_longest_virtual_prefix_wins_and_case_is_ignored(mock_world):
    assert to_host("c:/users/asus/projects/mei/a.txt", mock_world) == \
        str(Path(mock_world.proc_cwd) / "a.txt")
    assert to_host("C:\\USERS\\ASUS\\Desktop", mock_world) == mock_world.desktop
    assert to_virtual(str(Path(mock_world.proc_cwd) / "a.txt"), mock_world) == REPO_CWD + "\\a.txt"
    assert to_virtual(mock_world.desktop, mock_world) == HOME + "\\Desktop"
    assert to_virtual("/somewhere/else", mock_world) is None


def test_a_host_path_inside_a_mapped_root_is_not_mapped_again():
    # selftest --real on Windows: the sandbox lies under the virtual home.
    sandbox_home = "C:\\Users\\Asus\\Projects\\mei_sandbox\\home"
    w = World(os="nt", mode="mock", home=sandbox_home, proc_cwd="C:\\Users\\Asus\\Projects\\mei_sandbox\\cwd",
              virtual={HOME: sandbox_home, REPO_CWD: "C:\\Users\\Asus\\Projects\\mei_sandbox\\cwd"})
    assert to_host(sandbox_home + "\\Desktop\\x", w) == sandbox_home + "\\Desktop\\x"
    assert to_host(HOME + "\\Desktop\\x", w) == sandbox_home + "\\Desktop\\x"
    assert to_host(REPO_CWD + "\\x", w) == "C:\\Users\\Asus\\Projects\\mei_sandbox\\cwd\\x"
    assert to_host("C:\\Users\\Other\\x", w) is None


def test_keys_ignore_case_and_separators_only_in_a_case_insensitive_world():
    w = real_world()
    assert same_path("c:/users/asus/DESKTOP/X.txt", HOME + "\\Desktop\\x.txt", w)
    assert is_within(HOME + "\\Desktop\\a\\b", "c:/users/asus/desktop", w)
    assert not is_within(HOME + "\\Desktop2\\a", HOME + "\\Desktop", w)
    strict = real_world(case_insensitive=False)
    assert not same_path("C:/Users/Asus/DESKTOP/x", HOME + "\\Desktop\\x", strict)
    assert same_path("C:/Users/Asus/Desktop/x", HOME + "\\Desktop\\x", strict)


@pytest.mark.skipif(paths.os.name == "nt", reason="NTFS matches case itself")
def test_host_lookup_matches_segments_ignoring_case(mock_world):
    (Path(mock_world.desktop) / "Box").mkdir()
    (Path(mock_world.desktop) / "Box" / "Notes.TXT").write_text("x", encoding="utf-8")
    found = host_lookup(str(Path(mock_world.home) / "desktop" / "box" / "notes.txt"), mock_world)
    assert found == str(Path(mock_world.desktop) / "Box" / "Notes.TXT")
    assert host_lookup(str(Path(mock_world.desktop) / "missing"), mock_world) is None
    strict = World(**{**mock_world.to_dict(), "case_insensitive": False})
    assert host_lookup(str(Path(mock_world.home) / "desktop" / "box"), strict) is None


def test_a_windows_world_is_never_stat_ed_on_another_os():
    if paths.os.name == "nt":
        pytest.skip("only meaningful off Windows")
    assert host_lookup("C:\\Users\\Asus\\Desktop", real_world()) is None


# --- World, templates -------------------------------------------------------------

def test_world_round_trips_and_keeps_unknown_keys(tmp_path):
    data = real_world().to_dict()
    data["future_field"] = {"x": 1}
    (tmp_path / "world.json").write_text(json.dumps(data), encoding="utf-8")
    w = World.load(tmp_path)
    assert w.extra == {"future_field": {"x": 1}}
    w.save(tmp_path / "again.json")
    assert json.loads((tmp_path / "again.json").read_text(encoding="utf-8")) == data


def test_fill_templates(mock_world):
    mock_world.vars = {"n4": "4821", "phrase": "mei check 4821"}
    assert fill("{id}.txt says {phrase}", mock_world) == "mei_harness_0000abcd.txt says mei check 4821"
    assert fill_path("{desktop}\\{id}\\notes.txt", mock_world) == \
        str(Path(mock_world.desktop) / "mei_harness_0000abcd" / "notes.txt")
    with pytest.raises(KeyError):
        fill("{desktp}\\x", mock_world)


# --- the resolver agrees with what recorded runs resolved -------------------------

@pytest.mark.parametrize("name", ["p1af_folder_pass", "p1af_file_pass", "nov_folder_false_success"])
def test_resolver_agrees_with_recorded_runs(name):
    trace = load_trace(FIXTURES / name)
    checked = [c for c in trace.calls if c.resolved and "path" in c.params_in]
    assert len(checked) == 2
    assert resolver_mismatches(trace.calls, real_world()) == []


def test_resolver_mismatch_is_reported(tmp_path):
    trace = load_trace(FIXTURES / "p1af_folder_pass")
    trace.calls[1].params["path"] = HOME + "\\Documents\\mei_harness_9e8ff145"
    bad = resolver_mismatches(trace.calls, real_world())
    assert [(b["action"], b["param"]) for b in bad] == [("create_folder", "path")]
