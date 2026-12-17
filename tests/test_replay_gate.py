"""1a.6: when a remembered goal may be replayed.

- Tier 1 (stored calls run with no LLM) is off unless kuzu.enable_tier1_replay
  is true; a goal that would qualify runs as Tier 2.
- Until Phase 5, memory is used only for a repeat of the stored command
  (kuzu.replay_exact_command_only, on by default): Tier 2 prompts never show
  the new command, so a similar one would redo the old one. Only extra
  whitespace is ignored: case and punctuation count ("type Hello World" is not
  "type hello world").
- Tier 1 replays record per-step evidence too, and every failure counts.
- 1a-f5: case variants of a command tie in the vector search; an exact repeat
  among the matches above the threshold is used, not only the newest (F9).

Runs on any OS: pipeline.py, evaluator.py and procedural.py are the real code,
loaded from their files with stand-ins for the Windows-only modules (as in
tests/test_create_split.py). One test runs the real Cypher on a scratch Kùzu
database where kuzu is installed (Mei's Windows venv).
"""
import importlib.util
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from Mei.core.config import ActionResult, Config, KuzuMemoryConfig
from Mei.core.task import IntentSequence, IntentStep

REPO = Path(__file__).resolve().parent.parent
STORED_COMMAND = "Create a folder named reports on the Desktop"


def _pkg(name):
    m = types.ModuleType(name); m.__path__ = []
    return m


def _mod(name, **attrs):
    m = types.ModuleType(name)
    m.__dict__.update(attrs)
    return m


def _load(monkeypatch, name, relpath, stubs=None):
    for key, value in (stubs or {}).items():
        monkeypatch.setitem(sys.modules, key, value)
    spec = importlib.util.spec_from_file_location(name, REPO / relpath)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, mod)
    spec.loader.exec_module(mod)
    return mod


class Ctx:
    """Stand-in for ExecutionContext (the real one imports win32)."""
    def __init__(self, **variables):
        self.vars = dict(variables)
        self.current_window = None

    def get_variable(self, key, default=None):
        return self.vars.get(key, default)

    def set_variable(self, key, value):
        self.vars[key] = value

    def mark_command_start(self):
        pass

    def reset_command_state(self):
        pass

    def elapsed_time_ms(self):
        return 0.0


# ── config and the tier matrix ───────────────────────────────────────────────

def test_tier1_off_and_exact_command_only_by_default():
    cfg = KuzuMemoryConfig()
    assert cfg.enable_tier1_replay is False
    assert cfg.replay_exact_command_only is True


def test_config_yaml_reaches_the_flags(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("kuzu:\n  enable_tier1_replay: true\n  replay_exact_command_only: false\n", encoding="utf-8")
    cfg = Config.load(str(path))
    assert cfg.kuzu.enable_tier1_replay is True and cfg.kuzu.replay_exact_command_only is False


@pytest.fixture
def evaluator(monkeypatch):
    return _load(monkeypatch, "Mei.cognition.planning.evaluator", "Mei/cognition/planning/evaluator.py", {
        "Mei.cognition.planning": _pkg("Mei.cognition.planning"),
        "Mei.action": _pkg("Mei.action"),
        "Mei.action.context": _mod("Mei.action.context", ExecutionContext=object),
    })


@pytest.fixture
def pl(monkeypatch, evaluator):
    rec = SimpleNamespace(events=[], ran=[], planned=[], decomposed=[], heals=[], commits=[], stats=[],
                          procedures=[], candidate=None, actions=[], kuzu=KuzuMemoryConfig(
                              bypass_confidence_threshold=0.8))
    mod = _load(monkeypatch, "Mei.core.pipeline", "Mei/core/pipeline.py", {
        "Mei.action.executor": _mod("Mei.action.executor", get_executor=lambda: None),
        "Mei.cognition.intent": _mod("Mei.cognition.intent", get_intent_extractor=lambda: None),
        "Mei.cognition.planning.microplanner": _mod("Mei.cognition.planning.microplanner",
                                                    get_microplanner=lambda: None),
        "Mei.perception": _pkg("Mei.perception"),
        "Mei.perception.System": _pkg("Mei.perception.System"),
        "Mei.perception.System.windows": _mod("Mei.perception.System.windows", WindowManager=object),
        "Mei.memory": _pkg("Mei.memory"),
        "Mei.memory.graph": _mod("Mei.memory.graph", __path__=[], find_matching_goal=lambda *a, **k: None,
                                 get_procedure=lambda gid: []),
        "Mei.memory.graph.procedural": _mod("Mei.memory.graph.procedural",
                                            update_goal_stats=lambda gid, **kw: rec.stats.append((gid, kw))),
    })

    class Executor:
        fail = None

        def execute_single_action(self, action, params, context=None):
            rec.ran.append((action, dict(params)))
            if self.fail:
                return ActionResult(success=False, error=self.fail)
            if action == "create_folder":
                Path(params["path"]).mkdir()
                return ActionResult(success=True, data={"path": params["path"]})
            return ActionResult(success=True, data={})

    def procedure(gid):
        rec.procedures.append(gid)
        return rec.actions

    rec.executor = Executor()
    planner = SimpleNamespace(
        execute_sequence=lambda seq, ctx: rec.planned.append(seq) or True,
        heal_from_failure=lambda **kw: rec.heals.append(kw) or True,
        _commit_to_graph=lambda seq, records, duration, ctx: rec.commits.append(records))
    extractor = SimpleNamespace(decompose=lambda text: rec.decomposed.append(text) or IntentSequence(
        raw_command=text, steps=[IntentStep(step_id=1, description=text, expected_output="", domain="file")]))
    monkeypatch.setattr(mod, "get_config", lambda: SimpleNamespace(kuzu=rec.kuzu))
    # One goal in this graph: the lookup returns it whether or not it is the preferred one.
    monkeypatch.setattr(mod, "find_matching_goal", lambda text, threshold, prefer=None: rec.candidate)
    monkeypatch.setattr(mod, "get_procedure", procedure)
    monkeypatch.setattr(mod, "get_executor", lambda: rec.executor)
    monkeypatch.setattr(mod, "get_microplanner", lambda: planner)
    monkeypatch.setattr(mod, "get_intent_extractor", lambda: extractor)
    monkeypatch.setattr(mod, "emit", lambda event, **data: rec.events.append((event.name, data)))
    monkeypatch.setattr(mod, "get_state_machine", lambda: SimpleNamespace(set_state=lambda s: True))
    rec.mod = mod
    return rec


def test_get_tier_never_returns_1_unless_allowed(pl):
    tier = pl.mod._get_tier
    assert tier(0.99, 0.9, 5, 0.9) == 2, "the default is no blind replay"
    assert tier(0.99, 0.9, 5, 0.9, allow_tier1=False) == 2
    assert tier(0.99, 0.9, 5, 0.9, allow_tier1=True) == 1
    assert tier(0.99, 0.9, 1, 0.5, allow_tier1=True) == 2, "a legacy goal's counters don't reach Tier 1"
    assert tier(0.86, 0.1, 0, 0.5) == 2
    assert "Tier 3 is unreachable" in pl.mod._get_tier.__doc__


@pytest.mark.parametrize("a, b, same", [
    ("Create a folder  named X\ton the Desktop ", " Create a folder named X on the Desktop", True),
    ("Open Notepad", "  Open\n Notepad  ", True),
    ("type Hello World", "type hello world", False),   # the stored literal would be replayed
    ("Create a folder named X on the Desktop.", "Create a folder named X on the Desktop", False),
    ("open notepad!", "open notepad", False),
    ("delete report_2024.txt from the Desktop", "delete report_2025.txt from the Desktop", False),
    (None, "", True),
    (None, "open notepad", False),
])
def test_normalize_command(pl, a, b, same):
    assert (pl.mod._normalize_command(a) == pl.mod._normalize_command(b)) is same


# ── the pipeline (real _do_process_user_command) ─────────────────────────────

def arm(pl, tmp_path, raw_command=STORED_COMMAND, **flags):
    for key, value in flags.items():
        setattr(pl.kuzu, key, value)
    # Eligible for Tier 1 on every counter.
    pl.candidate = {"id": "g1", "raw_command": raw_command, "confidence": 0.99, "stability_score": 0.9,
                    "verified_total_count": 3, "verified_reliability": 1.0}
    pl.actions = [
        {"tool_name": "create_folder", "parameters_json": json.dumps({"path": str(tmp_path / "reports")}),
         "step_description": "Create a new folder named reports", "step_domain": "file",
         "step_expected_output": "reports exists"},
        {"tool_name": "type_text", "parameters_json": json.dumps({"text": "hi"}),
         "step_description": "Type hi", "step_domain": "input", "step_expected_output": ""},
    ]


def found(pl):
    return [d.get("tier") for name, d in pl.events if name == "MEMORY_PLAN_FOUND"]


def test_tier1_eligible_goal_runs_as_tier2_by_default(pl, tmp_path, capsys):
    arm(pl, tmp_path)
    ctx = Ctx()
    assert pl.mod._do_process_user_command(STORED_COMMAND, ctx) is True
    assert pl.ran == [], "no stored call runs without the planner"
    assert found(pl) == [2] and len(pl.planned) == 1
    assert [s.description for s in pl.planned[0].steps] == ["Create a new folder named reports", "Type hi"]
    assert ctx.vars["matched_goal_id"] == "g1"
    assert "Tier 1 replay is off" in capsys.readouterr().out


@pytest.mark.parametrize("value", ["true", 1, "yes"])
def test_only_a_real_true_turns_tier1_on(pl, tmp_path, value):
    arm(pl, tmp_path, enable_tier1_replay=value)
    assert pl.mod._do_process_user_command(STORED_COMMAND, Ctx()) is True
    assert pl.ran == [] and found(pl) == [2]


def test_tier1_runs_when_turned_on_and_records_evidence(pl, tmp_path):
    arm(pl, tmp_path, enable_tier1_replay=True)
    assert pl.mod._do_process_user_command(STORED_COMMAND, Ctx()) is True
    assert [tool for tool, _ in pl.ran] == ["create_folder", "type_text"] and found(pl) == [1]
    (records,) = pl.commits
    assert [r["evidence"]["level"] for r in records] == ["verified", "none"]
    assert records[0]["evidence"]["reason"].endswith("is a folder")


def test_tier1_failure_counts_whatever_the_step(pl, tmp_path):
    arm(pl, tmp_path, enable_tier1_replay=True)
    pl.actions = pl.actions[1:]   # only the 'input' step: it used to count as unverified
    pl.executor.fail = "no focused field"
    assert pl.mod._do_process_user_command(STORED_COMMAND, Ctx()) is True   # what heal returned
    assert len(pl.heals) == 1
    assert pl.stats == [("g1", {"success": False, "duration_ms": 0.0, "verified": True})]


@pytest.mark.parametrize("typed", [
    STORED_COMMAND,
    "  Create a folder   named reports on the Desktop ",
    "Create a folder named reports\ton the Desktop",
])
def test_an_exact_repeat_uses_memory(pl, tmp_path, typed):
    arm(pl, tmp_path)
    assert pl.mod._do_process_user_command(typed, Ctx()) is True
    assert found(pl) == [2] and pl.decomposed == []
    assert pl.planned[0].raw_command == typed


@pytest.mark.parametrize("typed", [
    "create a folder named reports on the desktop",
    "Create a folder named Reports on the Desktop",
    "Create a folder named reports on the Desktop.",
])
def test_case_and_punctuation_make_a_different_command(pl, tmp_path, typed):
    arm(pl, tmp_path)
    assert pl.mod._do_process_user_command(typed, Ctx()) is True
    assert pl.decomposed == [typed] and found(pl) == [] and pl.procedures == []


def test_a_different_command_is_decomposed_fresh(pl, tmp_path, capsys):
    arm(pl, tmp_path)
    typed = "Create a folder named invoices on the Desktop"
    ctx = Ctx(matched_goal_id="stale")
    assert pl.mod._do_process_user_command(typed, ctx) is True
    assert pl.decomposed == [typed] and pl.procedures == [] and pl.ran == []
    assert found(pl) == [] and any(name == "MEMORY_PLAN_NOT_FOUND" for name, _ in pl.events)
    assert ctx.vars["matched_goal_id"] is None, "the old goal must not get this command's outcome"
    assert pl.planned[0].steps[0].description == typed
    assert "different command" in capsys.readouterr().out


def test_a_goal_without_a_stored_command_is_not_replayed(pl, tmp_path):
    arm(pl, tmp_path, raw_command=None)
    assert pl.mod._do_process_user_command(STORED_COMMAND, Ctx()) is True
    assert pl.decomposed == [STORED_COMMAND] and found(pl) == []


@pytest.mark.parametrize("value, replayed", [(False, True), ("false", False), (0, False), (None, False)])
def test_only_a_real_false_allows_similar_commands(pl, tmp_path, value, replayed):
    arm(pl, tmp_path, replay_exact_command_only=value)
    pl.mod._do_process_user_command("Create a folder named invoices on the Desktop", Ctx())
    assert (found(pl) == [2]) is replayed
    assert (pl.decomposed == []) is replayed


# ── 1a-f4: a Tier 2 replay of the recorded navigate step (F10) ──────────────
# Step 1 of every Phase 1a Windows run was change_directory to the Desktop. A
# Tier 2 replay re-plans the stored step with its stored label, target None and
# the stored call's own parameters as its planned parameters.

def test_a_tier2_replay_of_the_recorded_navigate_step_is_verified(pl, evaluator, tmp_path):
    desktop = tmp_path / "Desktop"; desktop.mkdir()
    arm(pl, tmp_path)
    pl.actions = [
        {"tool_name": "change_directory", "parameters_json": json.dumps({"path": str(desktop)}),
         "step_description": "Navigate to the User Desktop", "step_domain": "system",
         "step_expected_output": "User Desktop directory is accessed"},
        pl.actions[0],
    ]
    assert pl.mod._do_process_user_command(STORED_COMMAND, Ctx()) is True
    assert found(pl) == [2]
    step = pl.planned[0].steps[0]
    assert (step.domain, step.target, step.parameters) == ("system", None, {"path": str(desktop)})
    result = ActionResult(success=True, method_used="context",
                          data={"old_cwd": "C:\\Users\\Asus\\Projects\\Mei", "new_cwd": str(desktop)})
    got = evaluator.check_step(step, result, Ctx(), action="change_directory")
    assert got == (True, f"'{desktop}' exists", True)
    assert evaluator.step_evidence(result, got[2], got[1])["level"] == "verified"
    # The planner went somewhere else: not the stored step's folder, no evidence.
    elsewhere = tmp_path / "Mei"; elsewhere.mkdir()
    moved_on = ActionResult(success=True, method_used="context", data={"old_cwd": "C:/", "new_cwd": str(elsewhere)})
    assert evaluator.check_step(step, moved_on, Ctx(), action="change_directory") == (True, "Success", False)


# ── 1a-f5: an exact repeat among tied matches (F9) ───────────────────────────
# The embedder lowercases, so case variants of a command get the same vector.
# find_matching_goal used to return only the best match (the newest of tied
# goals), and the exact-repeat rule then rejected it: the capitalised variant
# shadowed the original goal. These run the real procedural.find_matching_goal
# on a fake graph that answers the vector query as Kùzu does: the 10 nearest
# goals, ORDER BY confidence DESC, created_at DESC, LIMIT if the query has one.

ORIGINAL = "create a folder named mei_gate_test on the Desktop"
VARIANT = "Create a folder named mei_gate_test on the Desktop"


class FakeGraph:
    def __init__(self, goals):
        self.goals = goals          # dicts with a "confidence" for the command being looked up
        self.queries = []

    def execute(self, query, params=None):
        self.queries.append(query)
        assert "QUERY_VECTOR_INDEX('Goal', 'goal_hnsw', $emb, 10)" in query
        nearest = sorted(self.goals, key=lambda g: -g["confidence"])[:10]
        rows = sorted(nearest, key=lambda g: (g["confidence"], g["created_at"]), reverse=True)
        return [dict(g) for g in (rows[:1] if "LIMIT 1" in query else rows)]


def goal(gid, raw_command, created_at, confidence=1.0, **extra):
    return {"id": gid, "raw_command": raw_command, "created_at": created_at, "confidence": confidence,
            "stability_score": 0.8, "verified_total_count": 2, "verified_reliability": 0.7, **extra}


def load_procedural(monkeypatch, graph, embedding=None):
    vector = embedding or [0.1] * 384
    return _load(monkeypatch, "Mei.memory.graph.procedural_f5", "Mei/memory/graph/procedural.py", {
        "Mei.memory": _pkg("Mei.memory"),
        "Mei.memory.graph": _pkg("Mei.memory.graph"),
        "Mei.memory.graph.connection": _mod("Mei.memory.graph.connection", get_kuzu_connection=lambda: graph),
        "Mei.memory.graph.embedder": _mod("Mei.memory.graph.embedder", embed=lambda text: list(vector)),
    })


def exact(command):
    return lambda g: " ".join(str(g.get("raw_command") or "").split()) == " ".join(command.split())


def test_without_prefer_the_lookup_is_unchanged(monkeypatch):
    # Mei/memory/episodic.py and graph/working.py call find_matching_goal(text, threshold=...).
    graph = FakeGraph([goal("g_old", ORIGINAL, "2026-12-16T13:00"), goal("g_new", VARIANT, "2026-12-16T13:30")])
    procedural = load_procedural(monkeypatch, graph)
    assert procedural.find_matching_goal(ORIGINAL, threshold=0.85)["id"] == "g_new", "the newest of a tie"
    assert procedural.find_matching_goal(ORIGINAL, 0.85)["id"] == "g_new"
    assert all(q.rstrip().endswith("LIMIT 1") for q in graph.queries)


def test_prefer_finds_the_exact_repeat_among_tied_goals(monkeypatch, capsys):
    graph = FakeGraph([goal("g_old", ORIGINAL, "2026-12-16T13:00"), goal("g_new", VARIANT, "2026-12-16T13:30"),
                       goal("g_other", "Create a folder named invoices on the Desktop", "2026-12-16T14:00", 0.9)])
    procedural = load_procedural(monkeypatch, graph)
    found_goal = procedural.find_matching_goal(ORIGINAL, 0.85, prefer=exact(ORIGINAL))
    assert found_goal["id"] == "g_old" and found_goal["confidence"] == 1.0
    assert "LIMIT" not in graph.queries[-1]
    assert "Using goal g_old" in capsys.readouterr().out
    assert procedural.find_matching_goal(VARIANT, 0.85, prefer=exact(VARIANT))["id"] == "g_new"
    assert "Using goal" not in capsys.readouterr().out, "the best match was already the exact one"


def test_prefer_without_an_exact_goal_returns_the_best_match(monkeypatch):
    graph = FakeGraph([goal("g_old", ORIGINAL, "2026-12-16T13:00"), goal("g_new", VARIANT, "2026-12-16T13:30")])
    procedural = load_procedural(monkeypatch, graph)
    assert procedural.find_matching_goal(ORIGINAL + ".", 0.85, prefer=exact(ORIGINAL + "."))["id"] == "g_new"


def test_prefer_never_reaches_below_the_threshold(monkeypatch):
    graph = FakeGraph([goal("g_new", VARIANT, "2026-12-16T13:30", 0.9),
                       goal("g_old", ORIGINAL, "2026-12-16T13:00", 0.85)])
    procedural = load_procedural(monkeypatch, graph)
    assert procedural.find_matching_goal(ORIGINAL, 0.85, prefer=exact(ORIGINAL))["id"] == "g_new"
    assert procedural.find_matching_goal(ORIGINAL, 0.95, prefer=exact(ORIGINAL)) is None
    assert procedural.find_matching_goal(ORIGINAL, 0.95) is None


def test_no_embedding_means_no_lookup(monkeypatch):
    graph = FakeGraph([goal("g_old", ORIGINAL, "2026-12-16T13:00")])
    procedural = load_procedural(monkeypatch, graph, embedding=[0.0] * 384)
    assert procedural.find_matching_goal(ORIGINAL, 0.85, prefer=exact(ORIGINAL)) is None
    assert graph.queries == []


def tie(pl, monkeypatch, tmp_path, *goals):
    graph = FakeGraph(list(goals))
    procedural = load_procedural(monkeypatch, graph)
    monkeypatch.setattr(pl.mod, "find_matching_goal", procedural.find_matching_goal)
    arm(pl, tmp_path)
    pl.candidate = None
    return graph


def test_the_original_command_uses_its_own_goal_when_a_variant_is_newer(pl, monkeypatch, tmp_path, capsys):
    tie(pl, monkeypatch, tmp_path, goal("g_old", ORIGINAL, "2026-12-16T13:00"),
        goal("g_new", VARIANT, "2026-12-16T13:30"))
    ctx = Ctx()
    assert pl.mod._do_process_user_command(ORIGINAL, ctx) is True
    assert found(pl) == [2] and pl.decomposed == [] and pl.procedures == ["g_old"]
    assert ctx.vars["matched_goal_id"] == "g_old"
    assert "different command" not in capsys.readouterr().out


def test_the_variant_uses_its_own_goal(pl, monkeypatch, tmp_path):
    tie(pl, monkeypatch, tmp_path, goal("g_old", ORIGINAL, "2026-12-16T13:00"),
        goal("g_new", VARIANT, "2026-12-16T13:30"))
    ctx = Ctx()
    assert pl.mod._do_process_user_command("  " + VARIANT, ctx) is True
    assert pl.procedures == ["g_new"] and ctx.vars["matched_goal_id"] == "g_new"


@pytest.mark.parametrize("typed", [
    "create a folder named mei_gate_test on the desktop",    # case still counts
    ORIGINAL + ".",                                          # punctuation still counts
])
def test_without_an_exact_goal_among_the_tie_the_command_is_decomposed_fresh(pl, monkeypatch, tmp_path, capsys,
                                                                             typed):
    tie(pl, monkeypatch, tmp_path, goal("g_old", ORIGINAL, "2026-12-16T13:00"),
        goal("g_new", VARIANT, "2026-12-16T13:30"))
    ctx = Ctx(matched_goal_id="stale")
    assert pl.mod._do_process_user_command(typed, ctx) is True
    assert pl.decomposed == [typed] and found(pl) == [] and pl.procedures == []
    assert ctx.vars["matched_goal_id"] is None
    assert f"different command ({VARIANT!r})" in capsys.readouterr().out


def test_similar_commands_allowed_still_take_the_best_match(pl, monkeypatch, tmp_path):
    graph = tie(pl, monkeypatch, tmp_path, goal("g_old", ORIGINAL, "2026-12-16T13:00"),
                goal("g_new", VARIANT, "2026-12-16T13:30"))
    pl.kuzu.replay_exact_command_only = False
    assert pl.mod._do_process_user_command(ORIGINAL, Ctx()) is True
    assert pl.procedures == ["g_new"] and graph.queries[-1].rstrip().endswith("LIMIT 1")


def test_on_a_scratch_kuzu_database(monkeypatch, tmp_path):
    """The real Cypher on Kùzu (Windows venv; skipped where kuzu is missing):
    two goals with the same vector and a third one far away."""
    kuzu = pytest.importorskip("kuzu")
    schema = _load(monkeypatch, "mei_graph_schema_f5", "Mei/memory/graph/schema.py")
    connection = _load(monkeypatch, "Mei.memory.graph.connection_f5", "Mei/memory/graph/connection.py")

    def emb(i):
        v = [0.01] * 384
        v[i] = 1.0
        return v

    path = tmp_path / "data" / "kuzu_memory"
    path.parent.mkdir()
    db = kuzu.Database(str(path))
    conn = kuzu.Connection(db)
    try:
        for q in schema.KUZU_SCHEMA:
            conn.execute(q)
        for gid, command, created, i in (("g_old", ORIGINAL, "2026-12-16T13:00:00", 0),
                                         ("g_new", VARIANT, "2026-12-16T13:30:00", 0),
                                         ("g_far", "Open Notepad", "2026-12-16T14:00:00", 1)):
            conn.execute("CREATE (g:Goal {id: $id, raw_command: $cmd, created_at: $at, embedding: $emb, "
                         "stability_score: 0.6})", {"id": gid, "cmd": command, "at": created, "emb": emb(i)})
        conn.execute("CALL CREATE_VECTOR_INDEX('Goal', 'goal_hnsw', 'embedding')")
    finally:
        conn.close()
        db.close()

    graph = connection.KuzuConnection(str(path))
    try:
        procedural = load_procedural(monkeypatch, graph, embedding=emb(0))
        assert procedural.find_matching_goal(ORIGINAL, 0.85)["id"] == "g_new"
        best = procedural.find_matching_goal(ORIGINAL, 0.85, prefer=exact(ORIGINAL))
        assert best["id"] == "g_old" and best["confidence"] > 0.99
        assert procedural.find_matching_goal("Open Notepad", 0.85, prefer=exact("Open Notepad"))["id"] == "g_new", (
            "g_far is below the threshold for this vector")
    finally:
        graph.close()
        graph._db.close()
