"""Phase 1b-04: the sandbox layout and its marker-guarded teardown (harness/sandbox.py).
Nothing outside the marker-owned tree is ever removed."""
from __future__ import annotations

import json
import os
import stat

import pytest

from harness.grader.paths import World, is_within, to_host
from harness.sandbox import (DESKTOP_PLACEHOLDERS, MEI_HOME, OWNER, Sandbox, SandboxError, default_root,
                             remove_tree)

RUN = "mei_harness_aa11bb22"


def test_layout_marker_and_placeholders(tmp_path):
    sb = Sandbox.create(tmp_path / "root", RUN)
    marker = json.loads(sb.marker.read_text())
    assert marker["owner"] == OWNER and marker["run_id"] == RUN and marker["nonce"] == sb.nonce
    assert sorted(os.listdir(sb.desktop)) == sorted(DESKTOP_PLACEHOLDERS)
    assert "fixture_readme.txt" in DESKTOP_PLACEHOLDERS, "the file family's F2 appends to it"
    assert os.listdir(sb.documents) and os.listdir(sb.downloads) and sb.cwd.is_dir()
    other = Sandbox.create(tmp_path / "other", RUN)
    assert other.nonce != sb.nonce


def test_create_refuses_a_foreign_folder_and_leftovers(tmp_path):
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "user_file.txt").write_text("mine")
    with pytest.raises(SandboxError, match="no harness marker"):
        Sandbox.create(foreign, RUN)
    (tmp_path / "fake_marker").mkdir()
    (tmp_path / "fake_marker" / ".mei_harness_sandbox").write_text("{}")
    with pytest.raises(SandboxError, match="not a harness marker"):
        Sandbox.create(tmp_path / "fake_marker", RUN)
    sb = Sandbox.create(tmp_path / "root", RUN)
    with pytest.raises(SandboxError, match="earlier run"):
        Sandbox.create(tmp_path / "root", "mei_harness_next0001")
    sb.teardown()
    assert Sandbox.create(tmp_path / "root", "mei_harness_next0001").owned()


def test_teardown_removes_only_its_own_tree(tmp_path):
    root = tmp_path / "root"
    sb = Sandbox.create(root, RUN)
    (sb.trash / RUN / "1").mkdir(parents=True)
    (sb.trash / "mei_harness_other").mkdir()
    (root / "kept_by_someone.txt").write_text("not the harness's to remove")
    out = sb.teardown()
    assert sorted(out["sandbox_removed"]) == sorted(str(p) for p in (sb.home, sb.cwd, sb.trash / RUN))
    assert out["sandbox_left"] == []
    assert sorted(os.listdir(root)) == [".mei_harness_sandbox", ".mei_trash", "kept_by_someone.txt"]
    assert os.listdir(sb.trash) == ["mei_harness_other"]


def test_teardown_refuses_when_the_marker_is_not_this_runs(tmp_path):
    sb = Sandbox.create(tmp_path / "root", RUN)
    sb.marker.write_text(json.dumps({"owner": OWNER, "run_id": RUN, "nonce": "someone-else"}))
    with pytest.raises(SandboxError, match="refusing"):
        sb.teardown()
    sb.marker.unlink()
    with pytest.raises(SandboxError):
        sb.teardown()
    assert sb.home.is_dir() and sb.cwd.is_dir()


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="POSIX permissions; root ignores them")
def test_teardown_retries_with_chmod(tmp_path):
    sb = Sandbox.create(tmp_path / "root", RUN)
    locked = sb.desktop / "locked"
    locked.mkdir()
    (locked / "f.txt").write_text("x")
    os.chmod(locked, stat.S_IREAD | stat.S_IEXEC)
    pauses = []
    assert remove_tree(sb.home, sleep=pauses.append) is True
    assert not sb.home.exists()


def test_remove_tree_never_follows_a_link(tmp_path):
    target = tmp_path / "precious"
    target.mkdir()
    (target / "keep.txt").write_text("keep")
    link = tmp_path / "link"
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("no symlinks here")
    assert remove_tree(link) is True
    assert (target / "keep.txt").read_text() == "keep"


def test_copy_after_keeps_the_tree(tmp_path):
    sb = Sandbox.create(tmp_path / "root", RUN)
    (sb.desktop / f"{RUN}.txt").write_text("evidence")
    dest = sb.copy_after(tmp_path / "run" / "sandbox_after")
    assert (tmp_path / "run" / "sandbox_after" / "home" / "Desktop" / f"{RUN}.txt").read_text() == "evidence"
    assert dest.endswith("sandbox_after")


def test_mock_world_maps_meis_paths_into_the_sandbox(tmp_path):
    sb = Sandbox.create(tmp_path / "root", RUN)
    w = sb.mock_world("create_desktop_folder")
    assert (w.mode, w.env, w.case_insensitive, w.run_id) == ("mock", "sandbox", True, RUN)
    assert to_host(MEI_HOME + "\\Desktop\\x", w) == str(sb.desktop / "x")
    assert to_host("D:\\elsewhere", w) is None
    assert w.roots == [{"path": str(sb.root), "policy": "hashed", "role": "primary", "label": "sandbox"}]
    assert is_within(w.trash, w.sandbox_root, w) and set(w.pinned) == set(sb.placeholders)


def test_default_root_is_fixed():
    assert default_root() == default_root()
    assert default_root().name.startswith("mei_sandbox")


def test_a_windows_sandbox_under_the_virtual_home_keeps_its_own_paths():
    # On Windows the default root C:\\Users\\Asus\\Projects\\mei_sandbox lies under the
    # virtual home C:\\Users\\Asus: its own paths (marker, mock trash, the root) are
    # host paths, never mapped again into the sandbox home (pure ntpath, any OS).
    root = "C:\\Users\\Asus\\Projects\\mei_sandbox"
    w = World(os="nt", case_insensitive=True, home=root + "\\home", proc_cwd=root + "\\cwd", sandbox_root=root,
              virtual={MEI_HOME: root + "\\home", MEI_HOME + "\\Projects\\Mei": root + "\\cwd"})
    trash = root + "\\.mei_trash\\mei_harness_aa11bb22\\1\\payload"
    assert to_host(trash, w) == trash and to_host(root, w) == root
    assert to_host(MEI_HOME + "\\Desktop\\x", w) == root + "\\home\\Desktop\\x"
    assert to_host(MEI_HOME + "\\Projects\\Mei\\x.txt", w) == root + "\\cwd\\x.txt"
    assert is_within(to_host(MEI_HOME + "\\Desktop\\x", w), root, w), "the fake executor's containment check"
    assert is_within(trash, root, w)
