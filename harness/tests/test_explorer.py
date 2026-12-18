"""Phase 1b: the File Explorer windows a run's open_folder calls leave open
(harness/explorer.py). os.startfile shows the folder in the shell's
explorer.exe, outside the runner's job, so the kill never closes it; the live
teardown closes the run's own windows and lists what it couldn't close. The
Shell COM object is Windows-only: here it is replaced by fakes."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from harness import explorer
from harness.explorer import folder_key, opened_folders, select, sweep, url_to_path

D = "C:\\Users\\Asus\\Desktop"


def win(hwnd, path):
    return {"hwnd": hwnd, "url": "", "path": path}


def test_location_urls_become_folders():
    assert url_to_path("file:///C:/Users/Asus/Desktop") == D
    assert url_to_path("file:///C:/Users/Asus/My%20Folder/") == "C:\\Users\\Asus\\My Folder"
    assert url_to_path("file://server/share/x") == "\\\\server\\share\\x"
    for not_a_folder in ("", None, "::{20D04FE0-3AEA-1069-A2D8-08002B30309D}", "https://example.com/"):
        assert url_to_path(not_a_folder) is None
    assert folder_key("c:/users/ASUS/desktop/") == folder_key(D)


def test_only_new_windows_on_folders_the_run_opened_are_the_runs():
    before = [win(1, D)]                                   # the user's own Desktop window
    now = [win(1, D), win(2, D), win(3, "C:\\Users\\Asus\\Documents"), win(4, D + "\\sub"), win(5, None)]
    assert [w["hwnd"] for w in select(before, now, [D.lower()])] == [2]
    # A sandbox run: any new window inside the sandbox is the harness's.
    sb = "C:\\Users\\Asus\\Projects\\mei_sandbox"
    now2 = now + [win(6, sb + "\\home\\Desktop"), win(7, sb + "_other")]
    assert [w["hwnd"] for w in select(before, now2, [], inside=[sb])] == [6]


def test_sweep_closes_the_runs_windows_and_lists_what_stays_open():
    before = [win(1, D)]
    lists = iter([[win(1, D), win(2, D), win(3, D + "\\box")],     # after the run
                  [win(1, D), win(3, D + "\\box")]])                # after the close: 3 is still open
    closed, pauses = [], []
    out = sweep(before, [D, D + "\\box", "C:\\Users\\Asus\\Downloads"], list_fn=lambda: next(lists),
                close_fn=lambda hwnds: closed.extend(hwnds) or list(hwnds), sleep=pauses.append)
    assert closed == [2, 3] and pauses == [explorer.CLOSE_SETTLE_S]
    assert out == {"explorer_closed": [D], "explorer_left": [D + "\\box"],
                   "explorer_unmatched": ["C:\\Users\\Asus\\Downloads"]}


def test_sweep_touches_nothing_it_cannot_attribute():
    never = lambda *a: (_ for _ in ()).throw(AssertionError("not called"))
    # No open_folder in the run: the windows aren't even read.
    assert sweep([win(1, D)], [], list_fn=never, close_fn=never) == {}
    # Unreadable at setup (or off Windows): nothing closed, the run's folders listed.
    assert sweep(None, [D], list_fn=never, close_fn=never) == {"explorer_unchecked": [D]}
    assert sweep([], [D], list_fn=lambda: None, close_fn=never) == {"explorer_unchecked": [D]}
    # Unreadable after the close: the windows count as left open.
    lists = iter([[win(2, D)], None])
    out = sweep([], [D], list_fn=lambda: next(lists), close_fn=lambda h: list(h), sleep=lambda s: None)
    assert out == {"explorer_closed": [], "explorer_left": [D]}


def test_off_windows_nothing_is_read():
    if sys.platform != "win32":
        assert explorer.list_windows() is None and explorer.close_windows([1]) == []


def test_the_runs_opened_folders_come_from_its_records(tmp_path):
    rows = [{"level": "execute", "tool": "open_folder", "ok": True, "data": {"opened_in_explorer": True, "path": "X"}},
            {"level": "impl", "tool": "open_folder", "ok": True, "data": {"opened_in_explorer": True, "path": D}},
            {"level": "impl", "tool": "open_folder", "ok": False, "data": {}},
            {"level": "impl", "tool": "change_directory", "ok": True, "data": {"new_cwd": "C:\\cd"}}]
    (tmp_path / "tool_calls.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows) + "not json\n")
    events = [{"type": "mei_event", "event": "PLAN_STEP_COMPLETED",
               "data": {"action": "open_folder", "parameters": {"path": "Downloads"},
                        "data": {"opened_in_explorer": True, "path": "C:\\Users\\Asus\\Downloads"}}},
              {"type": "mei_event", "event": "PLAN_STEP_COMPLETED",
               "data": {"action": "open_folder", "data": {"opened_in_explorer": True, "path": D}}}]
    (tmp_path / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    assert opened_folders(tmp_path) == [D, "C:\\Users\\Asus\\Downloads"]
    assert opened_folders(tmp_path / "missing") == []


OPENER = r'''
import json, sys, time
events, report, folder = sys.argv[1:4]
with open(events, "a", encoding="utf-8") as f:
    f.write(json.dumps({"type": "runner_started", "t": time.time(), "command": "c", "memory": "fresh"}) + "\n")
    f.write(json.dumps({"type": "mei_event", "t": time.time(), "event": "PLAN_STEP_COMPLETED", "source": "MicroPlanner",
                        "data": {"action": "open_folder", "parameters": {"path": folder},
                                 "data": {"opened_in_explorer": True, "path": folder, "new_cwd": folder}}}) + "\n")
json.dump({"self_report": "failure"}, open(report, "w"))
'''


def test_a_live_run_closes_the_window_its_open_folder_left(tmp_path, monkeypatch):
    from harness.supervisor import run_task
    from harness.tasks import create_desktop_folder
    home = tmp_path / "home"
    desktop = home / "Desktop"
    desktop.mkdir(parents=True)
    users = [win(10, str(desktop))]                                       # the user's window, open before
    shown = iter([users, users + [win(11, str(desktop))], users])         # setup, after the run, after the close
    closed = []
    monkeypatch.setattr(explorer, "list_windows", lambda: next(shown))
    monkeypatch.setattr(explorer, "close_windows", lambda hwnds: closed.extend(hwnds) or list(hwnds))
    monkeypatch.setattr(explorer, "CLOSE_SETTLE_S", 0.0)
    live = {"roots": [{"path": str(desktop), "policy": "meta", "role": "primary", "label": "desktop"}],
            "pinned": [], "home": home, "recycle_bin": None}
    spec = create_desktop_folder(tmp_path / "run", timeout_s=20, desktop=desktop, live=live)
    spec.volatile_gap_s = 0.0
    spec.runner_cmd = [sys.executable, "-c", OPENER, str(spec.events_path), str(spec.self_report_path), str(desktop)]
    result = run_task(spec)
    assert closed == [11], "only the window the run opened"
    assert result.cleanup["explorer_closed"] == [str(desktop)] and result.cleanup["explorer_left"] == []
    assert result.cleanup["strays_kept"] == [] and result.cleanup["ok"] is True
