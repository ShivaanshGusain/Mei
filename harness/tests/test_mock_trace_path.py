"""`harness.run --mode mock --trace <relative path>`: the trace runner works in
the sandbox, so a trace path relative to the caller's folder must be made
absolute before it is handed over (it used to crash the run)."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from harness.families import get_family
from harness.supervisor import run_task
from harness.tasks import family_task

FAMILY = "create_desktop_folder"


def test_a_relative_trace_path_is_found_from_the_callers_folder(tmp_path, monkeypatch):
    shutil.copy(get_family(FAMILY).trace_path("reference"), tmp_path / "ref.json")
    monkeypatch.chdir(tmp_path)
    run_dir = tmp_path / "run"
    result = run_task(family_task(FAMILY, run_dir, 60, mode="mock", trace=Path("ref.json"),
                                  sandbox_root=tmp_path / "sb"))
    assert result.execution_status == "completed"
    assert json.loads((run_dir / "grade.json").read_text())["verdict"] == "pass"
