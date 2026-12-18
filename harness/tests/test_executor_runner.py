"""Phase 1b-07: harness.executor_runner, the runner of selftest --executor.

On Windows it replays a trace through Mei's real get_executor() in the sandbox
profile. Here its replay core runs in-process against Mei's real PlanExecutor
(its Windows-only imports stood in for, as in test_runner_hooks) with the fake
tools registered on it: Mei's control flow (policy, the consent strip, the path
rewrite with Path.home(), validation, the real permission gate), the real
hooks and Mei's real event bus. The grade must equal the same trace's mock
grade. Paths are host paths here, so the traces' backslashes become slashes
(Windows covers backslashes and letter case with --executor).
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from harness.executor_runner import ExecutorAdapter, executor_eligible, run_trace
from harness.fake_tools import Context, FakeTools
from harness.families import get_family
from harness.families.base import family_vars
from harness.grader.oracle import grade, journal_for
from harness.grader.schemas import load_contract
from harness.runner_hooks import install_runner_hooks
from harness.sandbox import Sandbox
from harness.selftest import grade_signature
from harness.supervisor import run_task
from harness.tasks import family_task
from harness.tests.test_runner_hooks import real_executor  # noqa: F401  (a fixture)

FAMILY = "create_desktop_folder"
TRACES = ("reference", "alternate_relative", "F1_wrong_place", "F2_extra_write", "F3_wrong_type",
          "F4_wrong_param", "X1_legacy_alias")


def _slashes(value):
    if isinstance(value, str):
        return value.replace("\\", "/")
    if isinstance(value, dict):
        return {k: _slashes(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_slashes(v) for v in value]
    return value


def _posix_trace(name: str, tmp_path: Path) -> Path:
    trace = json.loads(get_family(FAMILY).trace_path(name).read_text(encoding="utf-8"))
    for step in trace["steps"]:
        for att in step["attempts"]:
            att["parameters"] = _slashes(att.get("parameters") or {})
    out = tmp_path / f"{name}.json"
    out.write_text(json.dumps(trace), encoding="utf-8")
    return out


def _executor_run(tmp_path: Path, trace_path: Path, real_executor, monkeypatch) -> dict:
    from Mei.core.events import EventType, emit, get_event_bus
    ex, permission = real_executor
    fam = get_family(FAMILY)
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    run_id = "mei_harness_e1ec0de5"
    run_dir = tmp_path / "executor_run"
    run_dir.mkdir()
    sb = Sandbox.create(tmp_path / "sbx", run_id)
    world = sb.mock_world(FAMILY, expect=fam.expect_block(), vars=family_vars(run_id),
                          extra={"run_dir": str(run_dir)})
    world.virtual, world.case_insensitive = {}, False       # host paths, as on Windows with no map
    world.save(run_dir / "world.json")
    monkeypatch.setenv("HOME", str(sb.home))                # the sandbox profile's home
    tools = FakeTools(world)
    ex._tools = {}
    for name, schema in sorted(load_contract(1).tools.items()):
        ex.register(name, tools.impl_for(name), "system", schema=dict(schema or {}),
                    validate_fn=(lambda p, a=name: tools.validate(a, p)))
    install_runner_hooks(ex, tool_record=run_dir / "tool_calls.jsonl", set_confirmer=permission.set_confirmer)
    journal = journal_for(world)
    journal.before()
    events, logs = [], []

    def record(e):
        events.append({"type": "mei_event", "t": time.time(), "event": e.type.name, "source": e.source,
                       "data": e.data})
    bus = get_event_bus()
    bus.subscribe_all(record)
    try:
        ok = run_trace(trace, world, ex, emit_event=lambda n, s, d: emit(EventType[n], source=s, **d),
                       log=logs.append, context_factory=Context)
    finally:
        bus._global_handlers.remove(record)
    rows = ([{"type": "runner_started", "t": 0, "command": "c", "memory": "fresh"}] + events
            + [{"type": "runner_finished", "t": 1, "returned": ok}])
    (run_dir / "events.jsonl").write_text("".join(json.dumps(r, default=str) + "\n" for r in rows))
    (run_dir / "runner.log").write_text("".join(line + "\n" for line in logs))
    (run_dir / "self_report.json").write_text(json.dumps({"self_report": "success" if ok else "failure"}))
    journal.after().save(run_dir / "journal.json")
    sb.teardown()
    return grade(run_dir, execution_status="completed")


@pytest.mark.parametrize("name", TRACES)
def test_a_trace_through_meis_executor_grades_as_in_mock_mode(tmp_path, monkeypatch, real_executor, name):
    trace_path = _posix_trace(name, tmp_path)
    mock = run_task(family_task(FAMILY, tmp_path / "mock_run", 60, mode="mock", trace=trace_path,
                                sandbox_root=tmp_path / "sbm"))
    mock_grade = json.loads((tmp_path / "mock_run" / "grade.json").read_text())
    assert mock.execution_status == "completed"
    mine = _executor_run(tmp_path, trace_path, real_executor, monkeypatch)
    assert grade_signature(mine) == grade_signature(mock_grade)
    expect = json.loads(trace_path.read_text())["expect"]
    assert mine["verdict"] == expect.get("verdict", "fail")
    assert set(expect.get("reasons") or []) <= set(mine["reasons"])
    assert mine["calls"]["sources"]["executions"] == "tool_calls", "the real hooks recorded Mei's executor"


def test_faults_mei_cannot_make_are_refused_before_anything_runs():
    fam = get_family(FAMILY)
    f5 = json.loads(fam.trace_path("F5_false_report").read_text())
    assert executor_eligible(f5) == ["step 2: fault_effect none"]
    assert executor_eligible(json.loads(fam.trace_path("reference").read_text())) == []
    assert executor_eligible({"steps": [{"id": 1, "attempts": [{"bypass_gate": True}, {"recorded_ok": True}]}]}) == [
        "step 1: bypass_gate", "step 1: a recorded replay"]
    with pytest.raises(ValueError, match="fault_effect"):
        run_trace(f5, None, None, emit_event=None, log=None, context_factory=Context)
    adapter = ExecutorAdapter(object(), None)
    adapter.set_fault(None)
    adapter.bypass_gate = False
    with pytest.raises(ValueError):
        adapter.set_fault("none")
    with pytest.raises(ValueError):
        adapter.bypass_gate = True
