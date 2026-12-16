"""1a.6c: only episodes whose every step was verified become training data.

- episodic.write_episode keeps each step's evidence in Observation.result_data_json
  ("_evidence"), and an unserializable result no longer aborts the write halfway.
- The exporter reads it back: legacy episodes (no evidence) and episodes with an
  unconfirmed step are skipped unless --include-unverified.

Runs on any OS: episodic.py and export_training_data.py are the real code; the
Kùzu connection is a recorder.
"""
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def _pkg(name):
    m = types.ModuleType(name); m.__path__ = []
    return m


def _mod(name, **attrs):
    m = types.ModuleType(name)
    m.__dict__.update(attrs)
    return m


def _ev(level):
    return json.dumps({"path": "C:/x", "_evidence": {"level": level}})


@pytest.fixture
def exporter(monkeypatch):
    from Mei.tools import export_training_data
    return export_training_data


def test_episode_is_verified(exporter):
    verified = exporter._episode_is_verified
    assert verified([{"result_data_json": _ev("verified")}, {"result_data_json": _ev("verified")}]) is True
    assert verified([{"result_data_json": _ev("verified")}, {"result_data_json": _ev("none")}]) is False
    assert verified([{"result_data_json": _ev("verified")}, {"result_data_json": _ev("weak")}]) is False
    assert verified([{"result_data_json": json.dumps({"path": "C:/x"})}]) is False, "legacy: no evidence"
    assert verified([{"result_data_json": None}]) is False and verified([{}]) is False
    assert verified([{"result_data_json": "{not json"}]) is False
    assert verified([{"result_data_json": "[1, 2]"}]) is False
    assert verified([{"result_data_json": json.dumps({"_evidence": "verified"})}]) is False
    assert verified([]) is False


def _row(aid, tool, desc, i, data_json):
    return {"action_id": aid, "tool_name": tool, "parameters_json": json.dumps({"path": f"C:/{aid}"}),
            "step_description": desc, "step_domain": "file", "step_expected_output": "",
            "obs_success": True, "result_data_json": data_json, "step_index": i}


CHAINS = {
    "g_verified": [_row("a1", "create_folder", "Create a folder named a", 0, _ev("verified")),
                   _row("a2", "list_files", "List the folder a", 1, _ev("verified"))],
    "g_partial": [_row("b1", "create_folder", "Create a folder named b", 0, _ev("verified")),
                  _row("b2", "type_text", "Type hello", 1, _ev("none"))],
    "g_legacy": [_row("c1", "create_folder", "Create a folder named c", 0, json.dumps({"path": "C:/c"})),
                 _row("c2", "list_files", "List the folder c", 1, json.dumps({}))],
}


def _export(monkeypatch, tmp_path, exporter, **kw):
    queries = []

    class Conn:
        def execute(self, query, params=None):
            queries.append(query)
            if params is None:
                return [{"goal_id": g, "raw_command": f"command {g}"} for g in CHAINS]
            return CHAINS[params["gid"]]

    monkeypatch.setitem(sys.modules, "Mei.memory.graph", _pkg("Mei.memory.graph"))
    monkeypatch.setitem(sys.modules, "Mei.memory.graph.connection",
                        _mod("Mei.memory.graph.connection", get_kuzu_connection=lambda: Conn()))
    monkeypatch.setattr(exporter, "_build_prompt_from_stored", lambda **k: ("PROMPT", []))
    out = tmp_path / "dataset.jsonl"
    exporter.export_dataset(min_steps=2, output_path=str(out), **kw)
    goals = [json.loads(line)["metadata"]["goal_id"] for line in out.read_text(encoding="utf-8").splitlines()]
    return goals, queries


def test_exporter_keeps_only_verified_episodes_by_default(monkeypatch, tmp_path, capsys, exporter):
    goals, queries = _export(monkeypatch, tmp_path, exporter)
    assert goals == ["g_verified", "g_verified"]
    assert "Goals skipped (not every step verified; --include-unverified keeps them): 2" in capsys.readouterr().out
    assert any("o.result_data_json AS result_data_json" in q for q in queries), "the chain query reads the evidence"


def test_exporter_can_include_unverified(monkeypatch, tmp_path, capsys, exporter):
    goals, _ = _export(monkeypatch, tmp_path, exporter, only_verified=False)
    assert goals == ["g_verified"] * 2 + ["g_partial"] * 2 + ["g_legacy"] * 2
    assert "Goals skipped (not every step verified; --include-unverified keeps them): 0" in capsys.readouterr().out


@pytest.mark.parametrize("argv, only_verified", [([], True), (["--include-unverified"], False)])
def test_cli_flag(monkeypatch, exporter, argv, only_verified):
    seen = {}
    monkeypatch.setattr(exporter, "export_dataset", lambda **kw: seen.update(kw))
    monkeypatch.setattr(sys, "argv", ["export_training_data", *argv])
    exporter.main()
    assert seen["only_verified"] is only_verified and seen["only_successful"] is True


# ── what episodic stores ─────────────────────────────────────────────────────

class RecordingConn:
    def __init__(self):
        self.calls = []

    def execute(self, query, params=None):
        self.calls.append((query, params or {}))
        return []


@pytest.fixture
def episodic(monkeypatch):
    conn = RecordingConn()
    stubs = {
        "Mei.memory": _pkg("Mei.memory"),
        "Mei.memory.graph": _pkg("Mei.memory.graph"),
        "Mei.memory.graph.connection": _mod("Mei.memory.graph.connection", get_kuzu_connection=lambda: conn),
        "Mei.memory.graph.embedder": _mod("Mei.memory.graph.embedder", embed=lambda text: [0.0] * 384),
    }
    for name, module in stubs.items():
        monkeypatch.setitem(sys.modules, name, module)
    spec = importlib.util.spec_from_file_location("Mei.memory.graph.episodic", REPO / "Mei/memory/graph/episodic.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    mod.conn = conn
    return mod


def _observations(conn):
    return [p["data_json"] for q, p in conn.calls if "MERGE (o:Observation" in q]


def test_episode_keeps_each_step_s_evidence(episodic, exporter):
    evidence = {"level": "verified", "confidence": None, "reason": "'C:/a' is a folder", "source": "step_check"}
    episodic.write_episode(execution_id="exec_1", session_id="s", intent={"raw_command": "make a"},
                           step_results=[
                               {"action": "create_folder", "parameters": {"path": "C:/a"}, "success": True,
                                "data": {"path": "C:/a"}, "evidence": evidence},
                               {"action": "type_text", "parameters": {"text": "hi"}, "success": True,
                                "data": None, "evidence": None},   # nothing checked / TUI-taught shape
                           ], success=True, duration_ms=0, verified=False)
    first, second = (json.loads(d) for d in _observations(episodic.conn))
    assert first == {"path": "C:/a", "_evidence": evidence}
    assert second == {}
    rows = [{"result_data_json": d} for d in _observations(episodic.conn)]
    assert exporter._episode_is_verified(rows[:1]) is True, "the exporter reads what episodic writes"
    assert exporter._episode_is_verified(rows) is False


def test_unserializable_result_does_not_abort_the_write(episodic, capsys):
    # A Tier-1 record carries the raw result data; json.dumps used to raise
    # after the Goal was created, leaving it without its steps.
    episodic.write_episode(execution_id="exec_2", session_id="s", intent={"raw_command": "x"},
                           step_results=[
                               {"action": "find_element", "parameters": {}, "success": True,
                                "data": {"element": object()}},
                               {"action": "click", "parameters": {}, "success": True, "data": {}},
                           ], success=True, duration_ms=0)
    assert "Error in write_episode" not in capsys.readouterr().out
    assert len(_observations(episodic.conn)) == 2
    assert sum("MERGE (a1)-[:NEXT_ACTION" in q for q, _ in episodic.conn.calls) == 1


# ── on a real Kùzu database ──────────────────────────────────────────────────

def test_exporter_on_a_scratch_kuzu_database(monkeypatch, tmp_path, capsys, exporter):
    """The exporter's own Cypher on a temporary Kùzu database (never Mei's memory),
    filled by the real episodic writer. Kùzu 0.11 rejected ORDER BY g.created_at
    after RETURN DISTINCT ('Variable g is not in scope') and NEXT_ACTION*0..50
    (the upper bound is 30), so the 1a.6c gate had never run."""
    pytest.importorskip("kuzu")
    for name in ("Mei.memory", "Mei.memory.graph"):
        monkeypatch.setitem(sys.modules, name, _pkg(name))

    def load(name, relpath):
        spec = importlib.util.spec_from_file_location(name, REPO / relpath)
        mod = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, mod)
        spec.loader.exec_module(mod)
        return mod

    connection = load("Mei.memory.graph.connection", "Mei/memory/graph/connection.py")
    schema = load("Mei.memory.graph.schema", "Mei/memory/graph/schema.py")
    monkeypatch.setitem(sys.modules, "Mei.memory.graph.embedder",
                        _mod("Mei.memory.graph.embedder", embed=lambda text: [0.01] * 383 + [float(len(text))]))
    episodic = load("Mei.memory.graph.episodic", "Mei/memory/graph/episodic.py")

    conn = connection.KuzuConnection(str(tmp_path / "kuzu_memory"))
    monkeypatch.setattr(connection, "_instance", conn)
    try:
        schema.apply_schema(conn)
        schema.create_vector_index(conn)   # as Mei's bootstrap does
        verified = {"level": "verified", "confidence": None, "reason": "seen", "source": "step_check"}

        def steps(name, evidence):
            return [{"action": tool, "parameters": {"path": f"C:/{name}"}, "success": True,
                     "data": {"path": f"C:/{name}"}, "step_description": f"{desc} {name}",
                     "step_domain": "file", "step_expected_output": "", "evidence": evidence}
                    for tool, desc in (("create_folder", "Create a folder named"), ("list_files", "List"))]

        episodic.write_episode(execution_id="exec_legacy", session_id="s", intent={"raw_command": "make old"},
                               step_results=steps("old", None), success=True, duration_ms=0)
        episodic.write_episode(execution_id="exec_new", session_id="s", intent={"raw_command": "make new"},
                               step_results=steps("new", verified), success=True, duration_ms=0, verified=True)
        assert "Error in write_episode" not in capsys.readouterr().out
        monkeypatch.setattr(exporter, "_build_prompt_from_stored", lambda **k: ("PROMPT", []))

        def export(**kw):
            out = tmp_path / "dataset.jsonl"
            exporter.export_dataset(min_steps=2, output_path=str(out), **kw)
            printed = capsys.readouterr().out
            rows = [json.loads(line)["metadata"] for line in out.read_text(encoding="utf-8").splitlines()]
            return [(r["goal_id"], r["step_index"], r["tool_name"]) for r in rows], printed

        rows, printed = export()
        assert "Found 2 multi-step goals" in printed, printed
        assert rows == [("goal_exec_new", 0, "create_folder"), ("goal_exec_new", 1, "list_files")], printed
        assert "Goals skipped (not every step verified; --include-unverified keeps them): 1" in printed

        rows, printed = export(only_verified=False)
        assert sorted(rows) == [("goal_exec_legacy", 0, "create_folder"), ("goal_exec_legacy", 1, "list_files"),
                                ("goal_exec_new", 0, "create_folder"), ("goal_exec_new", 1, "list_files")], printed
        assert "Goals skipped (not every step verified; --include-unverified keeps them): 0" in printed
    finally:
        conn.close()
