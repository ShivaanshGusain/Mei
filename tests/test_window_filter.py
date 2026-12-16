"""Phase 1a.9: WinUI "PopupHost" windows, tool windows and cloaked windows are
not app windows, and are not dialogs for close_window_verify.

Runs on any OS: the rules are pure (window_filter.py); windows.py and the
window handlers are loaded from their files with fake win32gui / win32con /
win32process / win32api / psutil, so get_window_by_pid, find_window,
find_owned_dialog and close_window_verify run against a fake desktop.
"""
import importlib.util
import sys
import time
import types
from dataclasses import replace
from pathlib import Path

import pytest

# window_filter.py has no Windows imports and the Mei / perception / System
# package __init__ files are empty, so a normal import works on any OS.
from Mei.perception.System import window_filter as wf
from Mei.core.config import ActionResult

REPO = Path(__file__).resolve().parent.parent
SYSTEM = REPO / "Mei" / "perception" / "System"

# Extended styles of an ordinary window (WS_EX_WINDOWEDGE) and of a #32770
# dialog (WS_EX_DLGMODALFRAME | WS_EX_WINDOWEDGE | WS_EX_CONTROLPARENT).
PLAIN_EX, DIALOG_EX = 0x00000100, 0x00010101
DIALOG_STYLE = 0x94C80000
NOTEPAD = 0x1000
# The 37x46 size is a test value: the real PopupHost size is not measured yet.
POPUPHOST = dict(title="PopupHost", cls="Microsoft.UI.Content.PopupWindowSiteBridge", w=37, h=46, owner=NOTEPAD)


def facts(title="Untitled - Notepad", cls="Notepad", style=0x14CF0000, ex=PLAIN_EX,
          w=1200, h=800, owner=0, cloaked=0, visible=True):
    return wf.WindowFacts(title=title, class_name=cls, style=style, exstyle=ex, width=w, height=h,
                          owner=owner, cloaked=cloaked, visible=visible)


# ── the pure rules ───────────────────────────────────────────────────────────

def test_popuphost_is_not_an_app_window():
    assert wf.app_window_reject_reason(facts(**POPUPHOST)) == "popup_host"


def test_popuphost_is_not_a_dialog():
    assert wf.dialog_reject_reason(facts(**POPUPHOST)) == "popup_host"


def test_popuphost_title_with_another_class_is_not_a_window():
    f = facts(title="PopupHost", cls="SomeOtherXamlPopupClass", w=320, h=400, owner=NOTEPAD)
    assert wf.app_window_reject_reason(f) == "popup_host" and wf.dialog_reject_reason(f) == "popup_host"


def test_unknown_tiny_owned_popup_is_caught_without_the_class_rule():
    f = facts(**{**POPUPHOST, "cls": "SomeFutureWinUIPopupClass", "title": "Flyout"})
    assert wf.app_window_reject_reason(f) == "tiny_owned"
    assert wf.dialog_reject_reason(f) == "tiny_owned"


@pytest.mark.parametrize("cls,title", [
    ("Notepad", "Untitled - Notepad"),                         # Win11 Notepad
    ("CabinetWClass", "Downloads - File Explorer"),
    ("Chrome_WidgetWin_1", "New Tab - Brave"),
    ("ApplicationFrameWindow", "Calculator"),                  # UWP app hosted in ApplicationFrameHost
    ("CASCADIA_HOSTING_WINDOW_CLASS", "Windows PowerShell"),
])
def test_normal_top_level_windows_are_real(cls, title):
    assert wf.app_window_reject_reason(facts(title=title, cls=cls)) is None


def test_minimized_window_is_still_real():
    # A minimized window's rect is ~160x28; restore_window must still find it.
    assert wf.app_window_reject_reason(facts(style=0x14CF0000 | wf.WS_MINIMIZE, w=160, h=28)) is None


def test_minimized_owned_window_is_still_real():
    # An owned window (e.g. a WinForms form with Owner set) minimized to its
    # 160x28 caption: only WS_MINIMIZE keeps it out of the tiny_owned rule.
    minimized = facts(style=0x14CF0000 | wf.WS_MINIMIZE, w=160, h=28, owner=NOTEPAD)
    assert wf.app_window_reject_reason(minimized) is None
    assert wf.app_window_reject_reason(replace(minimized, style=0x14CF0000)) == "tiny_owned"


def test_tool_and_noactivate_windows_are_not_real_unless_appwindow():
    assert wf.app_window_reject_reason(facts(ex=wf.WS_EX_TOOLWINDOW)) == "tool_window"
    assert wf.app_window_reject_reason(facts(ex=wf.WS_EX_NOACTIVATE)) == "no_activate"
    assert wf.app_window_reject_reason(facts(ex=wf.WS_EX_TOOLWINDOW | wf.WS_EX_APPWINDOW)) is None
    assert wf.app_window_reject_reason(facts(ex=wf.WS_EX_NOACTIVATE | wf.WS_EX_APPWINDOW)) is None


def test_cloaked_window_is_not_real():
    # e.g. a leftover ApplicationFrameWindow of a closed UWP app, or SearchHost's "Search"
    assert wf.app_window_reject_reason(facts(cls="Windows.UI.Core.CoreWindow", title="Search", cloaked=2)) == "cloaked"


def test_old_rules_still_apply():
    assert wf.app_window_reject_reason(facts(visible=False)) == "hidden"
    assert wf.app_window_reject_reason(facts(title="   ")) == "no_title"
    assert wf.app_window_reject_reason(facts(title="Program Manager", cls="Progman")) == "system_title"
    assert wf.app_window_reject_reason(facts(w=0)) == "no_size"


@pytest.mark.parametrize("title,w,h", [("Save As", 900, 600), ("Notepad", 360, 180), ("", 400, 200)])
def test_real_dialogs_are_dialogs(title, w, h):
    f = facts(title=title, cls="#32770", style=DIALOG_STYLE, ex=DIALOG_EX, w=w, h=h, owner=NOTEPAD)
    assert wf.dialog_reject_reason(f) is None
    if title:  # and find_window("Save As") still finds it
        assert wf.app_window_reject_reason(f) is None


def test_an_unowned_window_is_not_a_dialog():
    assert wf.dialog_reject_reason(facts()) == "not_owned"


def test_constants_match_pywin32():
    win32con = pytest.importorskip("win32con")   # Windows only
    for name in ("WS_MINIMIZE", "WS_EX_TOOLWINDOW", "WS_EX_APPWINDOW", "WS_EX_NOACTIVATE"):
        assert getattr(wf, name) == getattr(win32con, name) & 0xFFFFFFFF, name


# ── windows.py against a fake desktop ────────────────────────────────────────

GW_OWNER, GW_ENABLEDPOPUP = 4, 6


class FakeDesktop:
    """Top-level windows in z-order: hwnd -> facts + pid."""
    def __init__(self):
        self.order, self.w = [], {}
        self.owner_raises = False   # pywin32 raising, instead of returning 0, for "no owner"

    def add(self, hwnd, pid, **kw):
        self.order.append(hwnd)
        self.w[hwnd] = dict(pid=pid, f=facts(**kw))
        return hwnd

    def get_window(self, h, cmd):
        f = self.w[h]["f"]
        if cmd == GW_OWNER:
            if not f.owner and self.owner_raises:
                raise OSError(0, "GetWindow", "No error message is available")
            return f.owner
        if cmd == GW_ENABLEDPOPUP:
            # Win32: the first visible popup owned by h in z-order, else h itself.
            # This is what returned a PopupHost for Notepad.
            return next((o for o in self.order if self.w[o]["f"].owner == h and self.w[o]["f"].visible), h)
        return 0


@pytest.fixture
def desk():
    return FakeDesktop()


def load_windows(monkeypatch, desk):
    con = types.ModuleType("win32con")
    con.GWL_STYLE, con.GWL_EXSTYLE, con.GW_OWNER, con.GW_ENABLEDPOPUP = -16, -20, GW_OWNER, GW_ENABLEDPOPUP
    con.SW_SHOWNORMAL, con.SW_SHOWMAXIMIZED = 1, 3
    gui = types.ModuleType("win32gui")
    f = lambda h: desk.w[h]["f"]

    def enum_windows(cb, extra):
        for h in list(desk.order):
            r = cb(h, extra)
            if isinstance(r, int) and not r:   # pywin32 stops on a false int; None continues
                break
    gui.EnumWindows = enum_windows
    gui.IsWindow = lambda h: h in desk.w
    gui.IsWindowVisible = lambda h: f(h).visible
    gui.GetWindowText = lambda h: f(h).title
    gui.GetClassName = lambda h: f(h).class_name
    # Only the two indices windows.py must use; any other raises, like a bad
    # index does in pywin32, and _read turns that into 0.
    gui.GetWindowLong = lambda h, i: {con.GWL_STYLE: f(h).style, con.GWL_EXSTYLE: f(h).exstyle}[i]
    gui.GetWindowRect = lambda h: (0, 0, f(h).width, f(h).height)
    gui.GetWindow = desk.get_window
    gui.IsIconic = lambda h: bool(f(h).style & wf.WS_MINIMIZE)
    gui.GetWindowPlacement = lambda h: (0, 1, (0, 0), (0, 0), (0, 0, 1, 1))
    proc = types.ModuleType("win32process")
    proc.GetWindowThreadProcessId = lambda h: (1, desk.w[h]["pid"])
    ps = types.ModuleType("psutil")
    names = {7704: "Notepad.exe", 100: "explorer.exe"}
    ps.Process = lambda pid: types.SimpleNamespace(name=lambda: names.get(pid, "unknown"))
    for name, mod in (("win32gui", gui), ("win32con", con), ("win32process", proc),
                      ("win32api", types.ModuleType("win32api")), ("psutil", ps)):
        monkeypatch.setitem(sys.modules, name, mod)
    spec = importlib.util.spec_from_file_location("Mei.perception.System.windows", SYSTEM / "windows.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def windows(monkeypatch, desk):
    mod = load_windows(monkeypatch, desk)
    # Never ask the real DWM about fake hwnds (on Windows they could be real windows).
    monkeypatch.setattr(mod, "_dwm_cloaked", lambda h: desk.w[h]["f"].cloaked if h in desk.w else 0)
    return mod


def notepad_with_popups(desk, popups=3):
    """The T5 state: Notepad's process owns PopupHost windows, enumerated before it."""
    for i in range(popups):
        desk.add(0x2000 + i, 7704, **POPUPHOST)
    desk.add(NOTEPAD, 7704)
    desk.add(0x3000, 100, title="Downloads - File Explorer", cls="CabinetWClass")


def save_as_dialog(desk, owner=NOTEPAD, pid=7704):
    return desk.add(0x4000, pid, title="Save As", cls="#32770", style=DIALOG_STYLE, ex=DIALOG_EX,
                    w=900, h=600, owner=owner)


def test_get_window_by_pid_skips_popuphost(windows, desk):
    notepad_with_popups(desk)
    win = windows.WindowManager().get_window_by_pid(7704)
    assert win is not None and win.hwnd == NOTEPAD and win.title == "Untitled - Notepad"


def test_find_window_by_process_name_returns_only_the_real_window(windows, desk):
    notepad_with_popups(desk)
    wm = windows.WindowManager()
    assert [w.hwnd for w in wm.find_windows("notepad")] == [NOTEPAD]
    assert wm.find_window("notepad").hwnd == NOTEPAD
    assert [w.hwnd for w in wm.get_all_windows()] == [NOTEPAD, 0x3000]


def test_cloaked_windows_are_dropped(windows, desk):
    notepad_with_popups(desk, popups=0)
    desk.add(0x5000, 100, title="Search", cls="Windows.UI.Core.CoreWindow", cloaked=2)
    assert [w.hwnd for w in windows.WindowManager().get_all_windows()] == [NOTEPAD, 0x3000]


def test_style_and_exstyle_reach_the_rules(windows, desk):
    """_window_facts reads GWL_EXSTYLE (tool / no-activate windows go, unless
    APPWINDOW) and GWL_STYLE (a minimized owned window stays)."""
    notepad_with_popups(desk, popups=0)
    desk.add(0x6000, 100, title="Tool palette", cls="ToolPalette", ex=wf.WS_EX_TOOLWINDOW)
    desk.add(0x6001, 100, title="Toast", cls="ToastHost", ex=wf.WS_EX_NOACTIVATE)
    desk.add(0x6002, 100, title="Pinned tool", cls="ToolPalette", ex=wf.WS_EX_TOOLWINDOW | wf.WS_EX_APPWINDOW)
    desk.add(0x6003, 7704, title="Options", cls="WindowsForms10.Window.8.app.0.1",
             style=0x14CF0000 | wf.WS_MINIMIZE, w=160, h=28, owner=NOTEPAD)
    assert [w.hwnd for w in windows.WindowManager().get_all_windows()] == [NOTEPAD, 0x3000, 0x6002, 0x6003]


def test_dwm_failure_never_hides_a_window(monkeypatch, desk):
    # Linux: no ctypes.windll; Windows: hwnd 0 is invalid. Both must read as "not cloaked".
    assert load_windows(monkeypatch, desk)._dwm_cloaked(0) == 0


def test_getwindow_raising_for_no_owner_keeps_normal_windows(windows, desk):
    """If pywin32 raises instead of returning 0 for an unowned window, owner
    reads as 0 (fail open): normal windows stay, PopupHosts still go."""
    desk.owner_raises = True
    notepad_with_popups(desk)
    wm = windows.WindowManager()
    assert [w.hwnd for w in wm.get_all_windows()] == [NOTEPAD, 0x3000]
    dlg = save_as_dialog(desk)
    assert wm.find_owned_dialog(NOTEPAD) == dlg


def test_no_dialog_when_notepad_only_owns_popuphosts(windows, desk):
    notepad_with_popups(desk)
    assert windows.WindowManager().find_owned_dialog(NOTEPAD) is None


def test_save_dialog_is_found_behind_popuphosts(windows, desk):
    notepad_with_popups(desk)
    dlg = save_as_dialog(desk)
    assert windows.WindowManager().find_owned_dialog(NOTEPAD) == dlg


def test_another_windows_dialog_is_not_ours(windows, desk):
    notepad_with_popups(desk)
    save_as_dialog(desk, owner=0x3000, pid=100)
    assert windows.WindowManager().find_owned_dialog(NOTEPAD) is None


# ── close_window_verify (Mei/action/handlers/window.py) ──────────────────────

def load_window_handlers(monkeypatch):
    """window.py with its Windows-only imports stubbed; get_window_manager is
    the fake-desktop windows.py already registered by the `windows` fixture."""
    def stub(name, package=False, **attrs):
        m = types.ModuleType(name)
        if package:
            m.__path__ = []
        m.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, m)
    stub("Mei.action", package=True)
    stub("Mei.action.handlers", package=True)
    stub("Mei.action.context", ExecutionContext=object)
    stub("Mei.perception.System.accessibility", UIAutomationManager=object, UIElement=object)
    stub("Mei.perception.Visual.screen", ScreenCapture=object)
    stub("pyautogui")
    spec = importlib.util.spec_from_file_location(
        "Mei.action.handlers.window", REPO / "Mei" / "action" / "handlers" / "window.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def close_verify(windows, monkeypatch):
    handlers = load_window_handlers(monkeypatch)
    clock = [1000.0]   # the verifier polls for 2.5 s: run that on a fake clock
    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    return lambda hwnd: handlers.close_window_verify(
        {}, None, ActionResult(success=True, data={"hwnd": hwnd, "was_visible": True}))


def test_close_verifier_does_not_call_popuphosts_a_dialog(close_verify, desk):
    # Notepad still open and owning PopupHosts: GW_ENABLEDPOPUP returned one,
    # so this used to say "showing a dialog".
    notepad_with_popups(desk)
    v = close_verify(NOTEPAD)
    assert (v.verified, v.confidence) == (False, 0.7) and "still open" in v.reason


def test_close_verifier_reports_a_real_dialog_behind_popuphosts(close_verify, desk):
    notepad_with_popups(desk)
    save_as_dialog(desk)
    v = close_verify(NOTEPAD)
    assert (v.verified, v.confidence) == (False, 0.6) and "dialog" in v.reason


def test_close_verifier_confirms_a_closed_window(close_verify, desk):
    notepad_with_popups(desk)
    v = close_verify(0x9999)   # gone: IsWindow is False
    assert (v.verified, v.confidence) == (True, 0.95)
