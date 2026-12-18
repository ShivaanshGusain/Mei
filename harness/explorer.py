"""File Explorer windows a run leaves open.

Mei's open_folder calls os.startfile on the folder
(Mei/action/handlers/system/state.py), which shows it in the shell's
explorer.exe, outside the runner's job: the supervisor's kill never reaches
it. Left open, every run's window stays for the rest of a batch, shows up in
later prompts' "Open windows" and can hold a folder open. A run's teardown
therefore closes the windows the run opened (sweep) and lists any it could
not close, as a warning in the run's cleanup record.

Which windows: only one that was not open at setup and that shows a folder
one of the run's own open_folder calls opened (tool_calls.jsonl, else the
PLAN_STEP_COMPLETED events). A window the user had open, or opens meanwhile
on another folder, is never touched. With inside (a sandbox run, whose
folders are all the harness's), a new window on any folder inside those
roots counts too.

Cleanup keys (only when the run opened a folder, or inside is given):
  explorer_closed     folders of the windows closed
  explorer_left       folders of the run's windows still open after the close
  explorer_unmatched  folders the run opened with no new window found (Explorer
                      reused a window that was already open, or it appeared
                      after teardown)
  explorer_unchecked  folders the run opened while the windows couldn't be read
Windows are read and closed through the Shell.Application COM object (pywin32,
Windows only); elsewhere nothing is read (the grade's os_effects still shows
each opened_in_explorer call). Imports nothing from Mei.
"""
from __future__ import annotations

import json
import ntpath
import os
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

Window = Dict[str, Any]   # {"hwnd": int, "url": str, "path": str or None}

CLOSE_SETTLE_S = 0.5


def url_to_path(url: Any) -> Optional[str]:
    """The folder of an Explorer window's LocationURL ('file:///C:/Users/x%20y'
    -> 'C:\\Users\\x y'); None for anything that isn't a file URL (This PC,
    a search, a web page)."""
    if not isinstance(url, str) or not url.lower().startswith("file:"):
        return None
    parsed = urllib.parse.urlparse(url)
    path = urllib.parse.unquote(parsed.path)
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        return ntpath.normpath("\\\\" + parsed.netloc + path.replace("/", "\\"))
    if re.match(r"^/[A-Za-z]:", path):
        path = path[1:]
    return ntpath.normpath(path.replace("/", "\\")) if path else None


def folder_key(path: Any) -> Optional[str]:
    """Windows paths compared as Windows compares them (case and separators ignored)."""
    if not isinstance(path, str) or not path:
        return None
    return ntpath.normcase(ntpath.normpath(path)).rstrip("\\")


def _shell():
    import win32com.client  # pywin32, in Mei's venv (Windows only)
    return win32com.client.Dispatch("Shell.Application")


def list_windows() -> Optional[List[Window]]:
    """Every Shell.Application window, or None where they can't be read (not
    Windows, no COM)."""
    if os.name != "nt":
        return None
    try:
        out = []
        for w in _shell().Windows():
            try:
                url = str(w.LocationURL or "")
                out.append({"hwnd": int(w.HWND), "url": url, "path": url_to_path(url)})
            except Exception:
                continue
        return out
    except Exception:
        return None


def close_windows(hwnds: Iterable[int]) -> List[int]:
    """Close the Shell windows with these handles; the handles asked to close."""
    wanted = set(hwnds)
    if os.name != "nt" or not wanted:
        return []
    closed = []
    try:
        for w in _shell().Windows():
            try:
                hwnd = int(w.HWND)
                if hwnd in wanted:
                    w.Quit()
                    closed.append(hwnd)
            except Exception:
                continue
    except Exception:
        pass
    return closed


def _rows(path: Path) -> List[Dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def opened_folders(run_dir: Path) -> List[str]:
    """Folders the run's open_folder calls showed in Explorer: the tool records
    (tool_calls.jsonl, level impl) and the PLAN_STEP_COMPLETED events."""
    found: List[str] = []
    for row in _rows(Path(run_dir) / "tool_calls.jsonl"):
        data = row.get("data") if isinstance(row.get("data"), dict) else {}
        if row.get("level") == "impl" and row.get("tool") == "open_folder" and row.get("ok") \
                and data.get("opened_in_explorer"):
            found.append(data.get("path") or data.get("new_cwd"))
    for row in _rows(Path(run_dir) / "events.jsonl"):
        payload = row.get("data") if isinstance(row.get("data"), dict) else {}
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        if row.get("event") == "PLAN_STEP_COMPLETED" and payload.get("action") == "open_folder" \
                and data.get("opened_in_explorer"):
            found.append(data.get("path") or data.get("new_cwd"))
    return list(dict.fromkeys(p for p in found if isinstance(p, str) and p))


def select(before: Sequence[Window], now: Sequence[Window], opened: Sequence[str],
           inside: Sequence[str] = ()) -> List[Window]:
    """The run's windows: not open at setup, and showing a folder the run opened
    (or, with inside, any folder inside those roots)."""
    old = {w.get("hwnd") for w in before}
    keys = {folder_key(p) for p in opened} - {None}
    roots = [k for k in (folder_key(r) for r in inside) if k]
    out = []
    for w in now:
        k = folder_key(w.get("path"))
        if w.get("hwnd") in old or k is None:
            continue
        if k in keys or any(k == r or k.startswith(r + "\\") for r in roots):
            out.append(w)
    return out


def sweep(before: Optional[Sequence[Window]], opened: Sequence[str], inside: Sequence[str] = (),
          list_fn: Optional[Callable[[], Optional[List[Window]]]] = None,
          close_fn: Optional[Callable[[Iterable[int]], List[int]]] = None,
          sleep: Callable[[float], None] = time.sleep) -> Dict[str, Any]:
    """Close the run's Explorer windows (module docstring); the cleanup keys."""
    list_fn = list_fn or list_windows
    close_fn = close_fn or close_windows
    opened = list(dict.fromkeys(opened or []))
    if not opened and not inside:
        return {}
    now = list_fn() if before is not None else None
    if now is None:
        return {"explorer_unchecked": opened} if opened else {}
    mine = select(before, now, opened, inside)
    out: Dict[str, Any] = {"explorer_closed": [], "explorer_left": []}
    if mine:
        close_fn([w["hwnd"] for w in mine])
        sleep(CLOSE_SETTLE_S)
        after = list_fn()
        still = {w["hwnd"] for w in mine} if after is None else {w.get("hwnd") for w in after}
        out["explorer_closed"] = [w["path"] for w in mine if w["hwnd"] not in still]
        out["explorer_left"] = [w["path"] for w in mine if w["hwnd"] in still]
    seen = {folder_key(w["path"]) for w in mine}
    unmatched = [p for p in opened if folder_key(p) not in seen]
    if unmatched:
        out["explorer_unmatched"] = unmatched
    return out
