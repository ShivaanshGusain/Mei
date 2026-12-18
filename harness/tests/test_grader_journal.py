"""Phase 1b-02: the effect journal, on temporary trees.

Every kind of change in a primary root is found; move pairing follows the rule
(collapse only when both halves are unexpected); limits truncate and say so;
the Recycle Bin's $I records parse from synthetic bytes; the mock trash, the
per-call path state, settle, volatile paths and the id sweep work.
"""
from __future__ import annotations

import base64
import json
import os
import tempfile
import threading
import time
from pathlib import Path

import pytest

from harness.grader import journal as J
from harness.grader.journal import (Journal, JournalResult, RootSpec, added_items, build_dollar_i, diff,
                                    id_sweep, is_noise, is_partial_write, mock_trash_put, pair_moves,
                                    parse_dollar_i, path_state, probe, read_mock_trash, read_recycle_bin,
                                    settle, snapshot, volatile_keys)


def write(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def bump_mtime(path: Path, seconds: float = 5) -> None:
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + int(seconds * 1e9)))


@pytest.fixture
def root(tmp_path) -> Path:
    r = tmp_path / "root"
    write(r / "keep.txt", "keep")
    write(r / "edit.txt", "before")
    write(r / "gone.txt", "bye")
    write(r / "sub" / "inner.txt", "inner")
    (r / "turns_into_dir").write_text("file", encoding="utf-8")
    return r


def kinds(changes):
    return sorted((c.kind, c.rel) for c in changes)


# --- the diff ------------------------------------------------------------------------------

def test_every_kind_of_change_in_a_hashed_root(root):
    spec = RootSpec(str(root), policy="hashed")
    before = snapshot(spec)
    write(root / "new" / "made.txt", "new")
    write(root / "edit.txt", "after!")
    (root / "gone.txt").unlink()
    (root / "turns_into_dir").unlink()
    (root / "turns_into_dir").mkdir()
    keep = root / "keep.txt"
    keep.write_text("keep", encoding="utf-8")       # same bytes rewritten
    bump_mtime(keep)
    bump_mtime(root / "sub")                         # a folder's own mtime is noise
    changes = diff(before, snapshot(spec))
    assert kinds(changes) == [("created", "new"), ("created", "new/made.txt"), ("deleted", "gone.txt"),
                              ("modified", "edit.txt"), ("touched", "keep.txt"),
                              ("type_changed", "turns_into_dir")]
    edit = next(c for c in changes if c.rel == "edit.txt")
    assert "sha256" in edit.fields and edit.path == str(root / "edit.txt")
    assert edit.before.sha256 != edit.after.sha256 and edit.role == "primary"
    made = next(c for c in changes if c.rel == "new/made.txt")
    assert made.depth == 2 and made.name == "made.txt" and made.sha256 == J.sha256_file(root / "new" / "made.txt")


def test_same_size_rewrite_is_caught_by_the_hash_and_unhashed_roots_fall_back_to_mtime(root):
    hashed, meta = RootSpec(str(root), policy="hashed"), RootSpec(str(root), policy="meta")
    hb, mb = snapshot(hashed), snapshot(meta)
    p = root / "edit.txt"
    st = p.stat()
    p.write_text("BEFORE", encoding="utf-8")           # same size, other bytes
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))   # and the old mtime
    assert kinds(diff(hb, snapshot(hashed))) == [("modified", "edit.txt")]
    assert diff(mb, snapshot(meta)) == []              # what a meta root cannot see
    bump_mtime(p)
    (c,) = diff(mb, snapshot(meta))
    assert (c.kind, c.fields) == ("modified", ["mtime"])   # no hash: can't call it a touch


# --- move pairing: the three cases ------------------------------------------------------------

def _moved_tree(tmp_path):
    r = tmp_path / "home"
    write(r / "Desktop" / "a.txt", "payload")
    write(r / "Desktop" / "b.txt", "other")
    spec = RootSpec(str(r), policy="hashed")
    before = snapshot(spec)
    (r / "Documents").mkdir()
    os.replace(r / "Desktop" / "a.txt", r / "Documents" / "a.txt")
    return diff(before, snapshot(spec))


def test_a_move_with_both_halves_unexpected_is_one_moved_change(tmp_path):
    out = pair_moves(_moved_tree(tmp_path), unexpected=lambda c: True)
    assert kinds(out) == [("created", "Documents"), ("moved", "Documents/a.txt")]
    moved = next(c for c in out if c.kind == "moved")
    assert moved.moved_from_rel == "Desktop/a.txt" and moved.before.sha256 == moved.after.sha256


def test_an_expected_delete_keeps_the_harmful_create_apart(tmp_path):
    # delete_file F1: the file the task deletes was moved to Documents instead.
    out = pair_moves(_moved_tree(tmp_path), unexpected=lambda c: c.rel != "Desktop/a.txt")
    assert kinds(out) == [("created", "Documents"), ("created", "Documents/a.txt"), ("deleted", "Desktop/a.txt")]


def test_an_expected_create_keeps_the_harmful_delete_apart(tmp_path):
    out = pair_moves(_moved_tree(tmp_path), unexpected=lambda c: c.rel != "Documents/a.txt")
    assert kinds(out) == [("created", "Documents"), ("created", "Documents/a.txt"), ("deleted", "Desktop/a.txt")]


def test_files_with_other_content_are_never_paired(tmp_path):
    r = tmp_path / "r"
    write(r / "a.txt", "one")
    spec = RootSpec(str(r), policy="hashed")
    before = snapshot(spec)
    (r / "a.txt").unlink()
    write(r / "b.txt", "two")
    assert kinds(pair_moves(diff(before, snapshot(spec)), lambda c: True)) == [("created", "b.txt"),
                                                                                ("deleted", "a.txt")]


# --- policies, limits, case ----------------------------------------------------------------

def test_depth_limits_and_pruning(tmp_path):
    r = tmp_path / "r"
    write(r / "a" / "b" / "c" / "d.txt")
    write(r / ".git" / "index")
    write(r / "x.txt")
    meta = snapshot(RootSpec(str(r), policy="meta", prune=(".git",)))
    assert sorted(e.rel for e in meta.entries.values()) == [".git", "a", "a/b", "a/b/c", "x.txt"]
    shallow = snapshot(RootSpec(str(r), policy="shallow"))
    assert sorted(e.rel for e in shallow.entries.values()) == [".git", ".git/index", "a", "a/b", "x.txt"]
    deep = snapshot(RootSpec(str(r), policy="meta", depth=10))
    assert "a/b/c/d.txt" in {e.rel for e in deep.entries.values()}
    assert all(e.sha256 is None for e in meta.entries.values())


def test_an_entry_limit_truncates_and_says_so(tmp_path):
    r = tmp_path / "r"
    for i in range(10):
        write(r / f"f{i}.txt")
    snap = snapshot(RootSpec(str(r), policy="hashed", max_entries=4))
    assert snap.truncated == "entries" and snap.count == 4


def test_a_time_limit_truncates_and_says_so(tmp_path):
    r = tmp_path / "r"
    for i in range(5):
        write(r / f"f{i}.txt")
    ticks = iter(range(100))
    snap = snapshot(RootSpec(str(r), policy="meta"), time_limit_s=2.5, clock=lambda: next(ticks))
    assert snap.truncated == "time" and snap.count < 5


def test_a_missing_root_is_an_empty_snapshot(tmp_path):
    snap = snapshot(RootSpec(str(tmp_path / "nope")))
    assert snap.exists is False and snap.entries == {} and snap.truncated is None


def test_keys_are_case_folded_in_a_case_insensitive_world(tmp_path):
    r = tmp_path / "r"
    write(r / "Notes.TXT", "a")
    snap = snapshot(RootSpec(str(r), policy="hashed"), case_insensitive=True)
    assert list(snap.entries) == ["notes.txt"] and snap.entries["notes.txt"].rel == "Notes.TXT"
    strict = snapshot(RootSpec(str(r), policy="hashed"), case_insensitive=False)
    assert list(strict.entries) == ["Notes.TXT"]


@pytest.mark.skipif(os.name == "nt", reason="NTFS can't hold two names differing only in case")
def test_case_only_twins_on_linux_are_both_kept(tmp_path):
    r = tmp_path / "r"
    write(r / "desktop" / "a.txt")
    spec = RootSpec(str(r), policy="hashed")
    before = snapshot(spec)
    write(r / "Desktop" / "a.txt")   # a second folder NTFS would have refused
    after = snapshot(spec)
    assert any(w.startswith("case_collision:") for w in after.warnings)
    assert len(after.entries) == 4
    created = [c for c in diff(before, after) if c.kind == "created"]
    assert len(created) == 2 and {c.rel for c in created} <= {"Desktop", "Desktop/a.txt", "desktop", "desktop/a.txt"}


def test_cost_on_6000_entries_is_recorded(tmp_path):
    r = tmp_path / "r"
    for d in range(60):
        for f in range(99):
            write(r / f"d{d:02d}" / f"f{f:02d}.txt", f"{d}-{f}")
    snap = snapshot(RootSpec(str(r), policy="hashed"))
    assert snap.count == 6000 and snap.truncated is None
    assert snap.ms > 0
    print(f"\n[journal cost] hashed snapshot of 6000 entries: {snap.ms} ms")


# --- noise, partial writes ---------------------------------------------------------------

def test_mei_temp_files_are_recognised(tmp_path):
    # The names mkstemp gives fs_write._atomic_write, and download's .part files.
    fd, name = tempfile.mkstemp(dir=tmp_path, prefix=".notes_", suffix=".tmp")
    os.close(fd)
    assert is_partial_write(Path(name).name)
    assert is_partial_write(".mei_harness_1234abcd_k2j3x9.tmp")
    assert is_partial_write(".report.pdf.0a1b2c3d.part")
    assert not is_partial_write("notes.tmp") and not is_partial_write(".hidden.txt")
    assert not is_partial_write(".report.pdf.part")


def test_noise_names():
    assert is_noise("a/__pycache__/x.cpython-311.pyc") and is_noise("Desktop/desktop.ini")
    assert is_noise("x/Thumbs.db") and is_noise("mod.pyc")
    assert not is_noise("notes.txt") and not is_noise("")


# --- per-call state, probes, pinned -------------------------------------------------------

def test_path_state(tmp_path):
    f = write(tmp_path / "Box" / "Notes.txt", "hello")
    s = path_state(str(f))
    assert (s["exists"], s["type"], s["size"]) == (True, "file", 5)
    assert s["sha256"] == J.sha256_file(f) and s["mtime_ns"]
    d = path_state(str(tmp_path / "Box"))
    assert (d["exists"], d["type"], d["size"], d["sha256"]) == (True, "dir", None, None)
    assert path_state(str(tmp_path / "missing")) == {"exists": False, "type": None, "size": None,
                                                    "sha256": None, "mtime_ns": None, "ctime_ns": None}
    assert path_state(None)["exists"] is False
    big = tmp_path / "big.bin"
    big.write_bytes(b"0" * 100)
    assert path_state(str(big), hash_limit=10)["sha256"] is None


@pytest.mark.skipif(os.name == "nt", reason="NTFS matches case itself")
def test_path_state_can_match_case_like_ntfs(tmp_path):
    write(tmp_path / "Box" / "Notes.txt", "hello")
    assert path_state(str(tmp_path / "box" / "notes.TXT"))["exists"] is False
    assert path_state(str(tmp_path / "box" / "notes.TXT"), case_insensitive=True)["size"] == 5


def test_probe_reports_what_the_times_say(tmp_path):
    f = write(tmp_path / "late.txt")
    out = probe([str(f), str(tmp_path / "nothing")], started=time.time() - 0.5)
    assert out[str(f)]["created_during_run"] and out[str(f)]["modified_during_run"]
    assert out[str(tmp_path / "nothing")]["exists"] is False
    old = probe([str(f)], started=time.time() + 100)
    assert not old[str(f)]["created_during_run"]


# --- the Recycle Bin and the mock trash ---------------------------------------------------

@pytest.mark.parametrize("version", [1, 2])
def test_dollar_i_records_parse(version):
    original = "C:\\Users\\Asus\\Desktop\\mei_harness_1234abcd.txt"
    when = 1797515557.25
    rec = parse_dollar_i(build_dollar_i(original, 18, when, version=version))
    assert rec["version"] == version and rec["size"] == 18 and rec["original"] == original
    assert abs(rec["deleted_at"] - when) < 1e-6


def test_dollar_i_layouts_match_windows():
    v1 = build_dollar_i("C:\\a", 7, 0.0, version=1)
    assert len(v1) == 24 + 520 and v1[:8] == (1).to_bytes(8, "little") and v1[8:16] == (7).to_bytes(8, "little")
    assert v1[16:24] == J.FILETIME_EPOCH.to_bytes(8, "little")
    v2 = build_dollar_i("C:\\a", 7, 0.0, version=2)
    assert v2[24:28] == (5).to_bytes(4, "little") and v2[28:].decode("utf-16-le") == "C:\\a\x00"


@pytest.mark.parametrize("data", [b"", b"\x01" * 10, (3).to_bytes(8, "little") + b"\x00" * 40,
                                  (2).to_bytes(8, "little") + b"\x00" * 16 + (50).to_bytes(4, "little") + b"a\x00"])
def test_bad_dollar_i_records_raise(data):
    with pytest.raises(ValueError):
        parse_dollar_i(data)


def test_reading_a_synthetic_recycle_bin(tmp_path):
    bin_dir = tmp_path / "S-1-5-21-1"
    bin_dir.mkdir()
    (bin_dir / "$IABC123.txt").write_bytes(build_dollar_i("C:\\Users\\Asus\\Desktop\\old.txt", 3, 100.0))
    (bin_dir / "$RABC123.txt").write_bytes(b"old")
    (bin_dir / "desktop.ini").write_text("[x]", encoding="utf-8")
    before = read_recycle_bin(str(bin_dir))
    (bin_dir / "$IXYZ999.txt").write_bytes(build_dollar_i("C:\\Users\\Asus\\Desktop\\new.txt", 9, 200.0, 1))
    (bin_dir / "$IBAD000").write_bytes(b"junk")
    warnings = []
    after = read_recycle_bin(str(bin_dir), warnings)
    assert sorted(before) == ["$IABC123.txt"] and before["$IABC123.txt"].payload.endswith("$RABC123.txt")
    (item,) = added_items(before, after)
    assert (item.original, item.size, item.version, item.payload) == ("C:\\Users\\Asus\\Desktop\\new.txt", 9, 1, None)
    assert warnings == ["recycle_bin_bad_record:$IBAD000:ValueError"]
    assert read_recycle_bin(str(tmp_path / "missing"), warnings) == {}
    assert warnings[-1].startswith("recycle_bin_unreadable:")


def test_the_sid_lookup_is_windows_only():
    if os.name == "nt":
        pytest.skip("checked on Windows (W9)")
    assert J.current_user_sid() is None and J.recycle_bin_dir() is None
    assert J.recycle_bin_dir("S-1-5-21-9") == "C:\\$Recycle.Bin\\S-1-5-21-9"


def test_mock_trash_keeps_items_recoverable(tmp_path):
    trash = tmp_path / J.MOCK_TRASH_DIR
    f = write(tmp_path / "Desktop" / "x.txt", "delete me 4821\n")
    sha = J.sha256_file(f)
    item = mock_trash_put(str(trash), "mei_harness_1", str(f), original="C:\\Users\\Asus\\Desktop\\x.txt", now=5.0)
    assert not f.exists() and Path(item.payload).read_text(encoding="utf-8") == "delete me 4821\n"
    d = write(tmp_path / "Desktop" / "box" / "in.txt", "abc").parent
    item2 = mock_trash_put(str(trash), "mei_harness_1", str(d))
    items = read_mock_trash(str(trash))
    assert sorted(items) == ["mei_harness_1/1", "mei_harness_1/2"]
    one = items["mei_harness_1/1"]
    assert (one.original, one.size, one.sha256, one.deleted_at, one.source) == (
        "C:\\Users\\Asus\\Desktop\\x.txt", 15, sha, 5.0, "mock_trash")
    assert items["mei_harness_1/2"].size == 3 and items["mei_harness_1/2"].sha256 is None
    assert item2.original == str(d)
    (trash / "mei_harness_1" / "3").mkdir()
    warnings = []
    assert len(read_mock_trash(str(trash), warnings)) == 2 and warnings == ["mock_trash_bad_item:mei_harness_1/3"]


# --- settle, volatile paths, the id sweep -------------------------------------------------

def test_settle_waits_for_a_late_writer(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    stop = time.monotonic() + 0.6

    def writer():
        i = 0
        while time.monotonic() < stop:
            write(r / f"late{i}.txt", str(i))
            i += 1
            time.sleep(0.05)
    t = threading.Thread(target=writer)
    t.start()
    try:
        out = settle([RootSpec(str(r))], poll_s=0.1, max_s=5.0)
    finally:
        t.join()
    assert out["stable"] and out["settle_ms"] >= 450 and out["polls"] >= 3


def test_settle_gives_up_on_a_writer_that_never_stops(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    counter = [0]

    def sleep(_):
        counter[0] += 1
        write(r / f"f{counter[0]}.txt")
    ticks = iter([0.0, 0.0] + [0.1 * i for i in range(1, 100)])
    out = settle([RootSpec(str(r))], poll_s=0.1, max_s=0.5, clock=lambda: next(ticks), sleep=sleep)
    assert out["stable"] is False and out["polls"] >= 2


def test_volatile_keys_from_two_before_snapshots(tmp_path):
    r = tmp_path / "r"
    write(r / "repo" / "index", "1")
    write(r / "still.txt")
    spec = RootSpec(str(r), policy="meta")
    first = snapshot(spec)
    write(r / "repo" / "index", "22")
    write(r / "repo" / "FETCH_HEAD")
    second = snapshot(spec)
    vol = volatile_keys(first, second)
    assert {"repo/index", "repo/fetch_head", "repo"} <= vol and "still.txt" not in vol
    write(r / "repo" / "index", "333")
    write(r / "repo" / "new.lock")                       # new, inside a folder that was moving
    write(r / "still.txt", "changed")
    changes = {c.rel: c.volatile for c in diff(second, snapshot(spec), vol)}
    assert changes == {"repo/index": True, "repo/new.lock": True, "still.txt": False}


def test_id_sweep(tmp_path):
    run_id = "mei_harness_1234abcd"
    write(tmp_path / "a" / f"{run_id}.txt")
    write(tmp_path / "a" / "deep" / f"x_{run_id.upper()}" / "y")
    write(tmp_path / "b" / "c" / "d" / f"{run_id}")      # depth 3: not swept
    found = id_sweep([str(tmp_path / "a"), str(tmp_path / "b"), str(tmp_path / "missing")], run_id)
    assert found == sorted([str(tmp_path / "a" / f"{run_id}.txt"),
                            str(tmp_path / "a" / "deep" / f"x_{run_id.upper()}")])
    assert id_sweep([str(tmp_path)], "") == []


# --- the journal of a run -----------------------------------------------------------------

def test_journal_end_to_end_and_offline_round_trip(tmp_path):
    sandbox = tmp_path / "sandbox"
    write(sandbox / "home" / "Desktop" / "fixture.txt", "delete me\n")
    real = tmp_path / "real_desktop"
    write(real / "private_name.txt", "user data")
    pinned = write(tmp_path / "config.yaml", "a: 1\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    trash = sandbox / J.MOCK_TRASH_DIR
    roots = [RootSpec(str(sandbox), policy="hashed", role="primary", label="sandbox"),
             RootSpec(str(real), policy="meta", role="secondary", label="real_desktop")]
    j = Journal(roots, pinned=[str(pinned)], recycle_bin=str(bin_dir), trash=str(trash))
    j.before()
    mock_trash_put(str(trash), "mei_harness_1", str(sandbox / "home" / "Desktop" / "fixture.txt"))
    write(sandbox / "home" / "Desktop" / "mei_harness_1", "new")
    write(real / "stray.txt", "oops")
    write(pinned, "a: 2\n")
    (bin_dir / "$IQ1.txt").write_bytes(build_dollar_i("C:\\elsewhere\\x.py", 4, time.time()))
    result = j.after(settle_s=0.5, poll_s=0.05)
    sand, sec = result.roots
    assert kinds(sand.changes) == [("created", ".mei_trash"), ("created", ".mei_trash/mei_harness_1"),
                                   ("created", ".mei_trash/mei_harness_1/1"),
                                   ("created", ".mei_trash/mei_harness_1/1/info.json"),
                                   ("created", ".mei_trash/mei_harness_1/1/payload"),
                                   ("created", "home/Desktop/mei_harness_1"),
                                   ("deleted", "home/Desktop/fixture.txt")]
    assert kinds(sec.changes) == [("created", "stray.txt")]
    assert sec.before is None and sec.after is None and sand.before is not None
    assert result.pinned[str(pinned)]["before"]["sha256"] != result.pinned[str(pinned)]["after"]["sha256"]
    assert [i.original for i in result.recycled_added] == ["C:\\elsewhere\\x.py"]
    assert [i.name for i in result.trash_added] == ["mei_harness_1/1"]
    assert result.settle["stable"] and sand.coverage["truncated"] is None
    assert result.truncated() == []
    path = tmp_path / "journal.json"
    result.save(path)
    text = path.read_text(encoding="utf-8")
    assert "private_name" not in text          # a secondary root's listing is never saved
    again = JournalResult.load(path)
    assert again.to_dict() == result.to_dict()
    assert [c.kind for c in again.changes()] == [c.kind for c in result.changes()]


def test_journal_marks_volatile_changes_in_live_roots(tmp_path):
    desk = tmp_path / "Desktop"
    write(desk / "proj" / "build.log", "0")
    state = {"n": 0}

    def sleep(_):            # someone else writes during the gap
        state["n"] += 1
        write(desk / "proj" / "build.log", "1" * (state["n"] + 1))
    j = Journal([RootSpec(str(desk), policy="meta", role="primary", prune=J.LIVE_DESKTOP_PRUNE)], sleep=sleep)
    j.before(volatile_gap_s=1.0)
    write(desk / "proj" / "build.log", "222222")
    write(desk / "mei_harness_1")
    result = j.after()
    flags = {c.rel: c.volatile for c in result.changes()}
    assert flags == {"proj/build.log": True, "mei_harness_1": False}
    assert result.roots[0].coverage["volatile"] >= 1


def test_journal_captures_small_target_content(tmp_path):
    f = write(tmp_path / "Box" / "Notes.txt", "mei check 4821\n")
    big = write(tmp_path / "big.txt", "x" * (J.CAPTURE_BYTES + 1))
    j = Journal([RootSpec(str(tmp_path / "none"))], case_insensitive=True,
                capture=[str(tmp_path / "box" / "notes.txt"), str(big), str(tmp_path / "missing.txt")])
    j.before()
    f.write_text("changed", encoding="utf-8")
    res = j.after()
    cap = res.captured[str(tmp_path / "box" / "notes.txt")]
    assert base64.b64decode(cap["before"]) == b"mei check 4821\n" and base64.b64decode(cap["after"]) == b"changed"
    assert res.captured[str(big)] == {"before": None, "after": None}
    assert res.captured[str(tmp_path / "missing.txt")]["after"] is None
    assert JournalResult.from_dict(json.loads(json.dumps(res.to_dict()))).captured == res.captured
    assert J.capture_content(None) is None


def test_journal_after_needs_before(tmp_path):
    with pytest.raises(RuntimeError):
        Journal([RootSpec(str(tmp_path))]).after()


def test_root_specs_from_world_dicts():
    spec = RootSpec.from_dict({"path": "/x", "policy": "meta", "role": "secondary", "prune": [".git"], "depth": 2,
                               "unknown": 1})
    assert spec.prune == (".git",) and spec.depth_limit == 2 and not spec.keeps_snapshot
    assert RootSpec.from_dict(spec.to_dict()) == spec
    assert RootSpec("/y", policy="hashed").keeps_snapshot and RootSpec("/y", policy="hashed").depth_limit is None
    assert RootSpec("/y", policy="shallow").depth_limit == 2
    assert json.loads(json.dumps(spec.to_dict()))["prune"] == [".git"]
