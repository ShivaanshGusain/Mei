"""1a-g4 (N3): run_and_watch.ps1 no longer installs py-spy.

It ran `pip install py-spy` on every launch where py-spy was not on PATH (and
.venv\\Scripts is not on PATH, so that was every launch), and it always
created <log dir>\\hang_dumps. Now: without py-spy it prints one line (hang
dumps rely on Mei's in-process stack dumps, how to add py-spy) and goes on;
hang_dumps is created only right before a dump is written there.

PowerShell is not available on Linux, so these read the script's text. The
launcher must stay ASCII with LF line endings (Windows PowerShell 5.1 misread
non-ASCII text in it before Phase 1a-f).
"""
import re
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "run_and_watch.ps1"


def text():
    return SCRIPT.read_bytes().decode("ascii")


def code_lines():
    """The script's lines outside its <# ... #> help block and # comments."""
    body = re.sub(r"<#.*?#>", "", text(), flags=re.S)
    return [line for line in body.split("\n") if line.strip() and not line.lstrip().startswith("#")]


def test_ascii_and_lf():
    raw = SCRIPT.read_bytes()
    assert all(b < 128 for b in raw)
    assert b"\r\n" not in raw


def test_nothing_is_installed():
    assert not [line for line in code_lines() if re.search(r"\bpip\b.*\binstall\b", line)
                and "Write-Host" not in line]


def test_without_py_spy_one_line_says_what_to_rely_on():
    lines = [line for line in code_lines() if "py-spy not found" in line]
    assert len(lines) == 1
    assert "MEI_STACK_DUMPS" in lines[0] and "install" in lines[0]


def test_hang_dumps_is_created_only_before_a_dump_is_written():
    lines = code_lines()
    creates = [i for i, line in enumerate(lines) if "New-Item" in line and "$hangDir" in line]
    loop = next(i for i, line in enumerate(lines) if "while (-not $meiProc.HasExited)" in line)
    assert creates and all(i > loop for i in creates), "not at start-up"
    writes = [i for i, line in enumerate(lines) if re.search(r"\$(dump|dmp)Path = Join-Path \$hangDir", line)]
    assert len(writes) == len(creates) == 2
    assert all(c < w for c, w in zip(creates, writes)), "each right before its dump"


def test_the_py_spy_dump_runs_only_when_py_spy_was_found():
    lines = code_lines()
    (call,) = [i for i, line in enumerate(lines) if "py-spy dump" in line and "&" in line]
    guard = next(line for line in reversed(lines[:call]) if line.strip().startswith("if ("))
    assert guard.strip() == "if ($havePySpy) {"
