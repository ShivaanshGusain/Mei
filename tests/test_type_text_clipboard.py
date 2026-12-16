"""1a.11b: type_text with use_clipboard pastes the requested text, not the old clipboard.

Runs on any OS. input.py imports pyautogui and Windows-only perception modules,
so it is loaded from its file with stand-ins; the code under test is the real one.
"""
import importlib.util
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def _stub(name, package=False, **attrs):
    m = types.ModuleType(name)
    if package:
        m.__path__ = []
    m.__dict__.update(attrs)
    return m


class Clipboard:
    """Stand-in for pyperclip, recording what each Ctrl+V would paste."""
    def __init__(self, content="what the user copied earlier"):
        self.content = content
        self.pasted = []
        self.fail_copy = False

    def copy(self, text):
        if self.fail_copy:
            raise RuntimeError("clipboard is locked by another process")
        self.content = text

    def paste(self):
        return self.content


class Ctx:
    """Stand-in for ExecutionContext (the real one imports win32)."""
    def __init__(self):
        self.vars = {}

    def get_variable(self, key, default=None):
        return self.vars.get(key, default)

    def set_variable(self, key, value):
        self.vars[key] = value

    def get_current_window_or_foreground(self):
        return object()


@pytest.fixture
def env(monkeypatch):
    clip = Clipboard()
    typed = []

    def hotkey(*keys, **kwargs):
        if keys == ("ctrl", "v"):
            clip.pasted.append(clip.content)

    pyautogui = _stub("pyautogui", hotkey=hotkey, press=lambda *a, **k: None,
                      write=lambda text, interval=None: typed.append(text))
    for name, mod in {
        "pyautogui": pyautogui,
        "pyperclip": _stub("pyperclip", copy=clip.copy, paste=clip.paste),
        "Mei.action": _stub("Mei.action", package=True),
        "Mei.action.handlers": _stub("Mei.action.handlers", package=True),
        "Mei.action.context": _stub("Mei.action.context", ExecutionContext=object),
        "Mei.perception": _stub("Mei.perception", package=True),
        "Mei.perception.System": _stub("Mei.perception.System", package=True),
        "Mei.perception.System.windows": _stub("Mei.perception.System.windows",
                                               get_window_manager=lambda: None),
        "Mei.perception.System.accessibility": _stub("Mei.perception.System.accessibility",
                                                     UIAutomationManager=object),
        "Mei.perception.Visual": _stub("Mei.perception.Visual", package=True),
        "Mei.perception.Visual.screen": _stub("Mei.perception.Visual.screen", ScreenCapture=object),
        "Mei.memory": _stub("Mei.memory", package=True),
        "Mei.memory.graph": _stub("Mei.memory.graph", get_cached_element=lambda *a, **k: None,
                                  record_element_hit=lambda *a, **k: None,
                                  record_element_miss=lambda *a, **k: None),
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)
    spec = importlib.util.spec_from_file_location(
        "Mei.action.handlers.input", REPO / "Mei" / "action" / "handlers" / "input.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module, clip, typed


def test_clipboard_paste_uses_the_requested_text_and_restores_the_old_clipboard(env):
    input_mod, clip, _ = env
    input_mod._type_via_clipboard("hello world")
    assert clip.pasted == ["hello world"], "Ctrl+V must paste the requested text"
    assert clip.content == "what the user copied earlier", "the user's clipboard is restored"


def test_type_text_with_use_clipboard_types_the_text(env):
    input_mod, clip, typed = env
    result = input_mod.type_text_execute({"text": "C:/Users/Asus/notes.txt", "use_clipboard": True}, Ctx())
    assert result.success is True and result.method_used == "clipboard"
    assert clip.pasted == ["C:/Users/Asus/notes.txt"] and typed == []


def test_clipboard_failure_is_an_honest_error(env):
    input_mod, clip, _ = env
    clip.fail_copy = True
    result = input_mod.type_text_execute({"text": "hello", "use_clipboard": True}, Ctx())
    assert result.success is False and "clipboard is locked" in result.error
    assert clip.pasted == [], "nothing is pasted when the text could not be put on the clipboard"
