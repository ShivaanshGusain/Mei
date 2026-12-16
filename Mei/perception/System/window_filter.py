"""Which top-level windows are an app's real window, and which owned windows
are a dialog the user must answer.

Pure rules, no win32 imports, so they can be tested on any OS. windows.py
gathers the facts (win32gui, DwmGetWindowAttribute) and asks these functions.

Why (Phase 1a.9): a Win11 Notepad process owns many visible windows titled
"PopupHost" (class Microsoft.UI.Content.PopupWindowSiteBridge; 15 of them next
to one Notepad 11.2609 window in the T5 run, 2026-11-28). The old filter
(visible + titled + non-zero size) accepted them, so get_window_by_pid could
return one, and GetWindow(GW_ENABLEDPOPUP) made close_window_verify report
"showing a dialog" for an open Notepad. Their size, extended style and cloak
state have not been measured yet; the class/title rule alone catches them.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

# Win32 values, as in pywin32 311 win32con.py.
WS_MINIMIZE = 0x20000000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
WS_EX_NOACTIVATE = 0x08000000

# XAML popup hosts (flyouts, tooltips, menus): never an app's window or a
# dialog, whatever their size.
POPUP_CLASSES = frozenset({"Microsoft.UI.Content.PopupWindowSiteBridge"})
POPUP_TITLES = frozenset({"popuphost"})

# Unchanged from the old _is_real_window.
SKIP_TITLES = frozenset({"program manager", "windows input experience", "msctfime ui", "default ime"})

# An owned window smaller than this on either side is a popup/flyout host, not
# a dialog (message boxes are well over 100 px each way). A backstop for popup
# host classes not listed above.
MIN_OWNED_SIDE = 64


@dataclass(frozen=True)
class WindowFacts:
    title: str
    class_name: str
    style: int          # GetWindowLong(GWL_STYLE)
    exstyle: int        # GetWindowLong(GWL_EXSTYLE)
    width: int
    height: int
    owner: int          # GetWindow(GW_OWNER); 0 = not owned
    cloaked: int = 0    # DwmGetWindowAttribute(DWMWA_CLOAKED); 0 = not cloaked or unknown
    visible: bool = True


def _shared_reject_reason(f: WindowFacts) -> Optional[str]:
    if not f.visible:
        return "hidden"
    if f.class_name in POPUP_CLASSES or f.title.strip().lower() in POPUP_TITLES:
        return "popup_host"
    if f.cloaked:                           # other virtual desktop, UWP ghost frame, Start/Search host
        return "cloaked"
    ex = f.exstyle & 0xFFFFFFFF             # pywin32 returns signed values
    if not ex & WS_EX_APPWINDOW:            # APPWINDOW forces a taskbar button
        if ex & WS_EX_TOOLWINDOW:           # not on the taskbar or in Alt-Tab
            return "tool_window"
        if ex & WS_EX_NOACTIVATE:
            return "no_activate"
    if f.width <= 0 or f.height <= 0:
        return "no_size"
    minimized = bool(f.style & WS_MINIMIZE)  # a minimized window is ~160x28
    if f.owner and not minimized and (f.width < MIN_OWNED_SIDE or f.height < MIN_OWNED_SIDE):
        return "tiny_owned"
    return None


def app_window_reject_reason(f: WindowFacts) -> Optional[str]:
    """None if f is a window the user would call an open window (find_window,
    get_window_by_pid, get_all_windows); otherwise a short reason."""
    if not f.title or not f.title.strip():
        return "no_title"
    if f.title.lower() in SKIP_TITLES:
        return "system_title"
    return _shared_reject_reason(f)


def dialog_reject_reason(f: WindowFacts) -> Optional[str]:
    """None if f, a window owned by an app window, is a dialog (Save As, a
    "save changes?" box); otherwise a short reason. Dialogs need no title."""
    if not f.owner:
        return "not_owned"
    return _shared_reject_reason(f)
