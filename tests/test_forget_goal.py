"""1a.6c: Mei/tools/forget_goal.py removes one remembered goal safely.

- A dry run (the default) plans on a temporary copy: the database is never opened.
- --yes copies the database and its .wal into kuzu_backup_<time>/ BEFORE opening
  it, then deletes the goal, its actions and observations in one transaction.
- Ambiguous commands, stray or shared steps, a missing database or one in use:
  nothing is deleted.

The fake graph below answers the script's own query constants, so these run on
any OS. test_on_a_scratch_kuzu_database runs the real Cypher on a temporary
Kùzu database where kuzu is installed (Mei's Windows venv), never on Mei's memory.
"""
import ast
import copy
import importlib.util
from pathlib import Path

import pytest

from Mei.tools import forget_goal as fg

REPO = Path(__file__).resolve().parent.parent
CMD = "Create a folder named offline_check on the Desktop"


class FakeGraph:
    def __init__(self):
        self.goals, self.actions, self.obs = {}, set(), set()
        self.achieved_by, self.next, self.resulted_in = set(), set(), set()
        self.index = True
        self.stale, self.index_keeps_deleted, self.rebuild_fixes_index = set(), False, True
        self.goal_delete_is_lost = False
        self.log, self.fail, self._snapshot = [], {}, None

    def add_goal(self, gid, command, steps, embedding=None):
        exec_id = gid[len("goal_"):]
        self.goals[gid] = {"id": gid, "raw_command": command, "created_at": "2026-11-28T14:37",
                           "stability_score": 0.6, "verified_total_count": 1, "verified_success_count": 1,
                           "verified_reliability": 0.5, "embedding": embedding or [0.1] * 4}
        prev = None
        for k in range(steps):
            a, o = f"action_{exec_id}_{k}", f"obs_{exec_id}_{k}"
            self.actions.add(a); self.obs.add(o); self.resulted_in.add((a, o))
            if prev is None:
                self.achieved_by.add((gid, a))
            else:
                self.next.add((prev, a))
            prev = a

    def state(self):
        return (dict(self.goals), set(self.actions), set(self.obs),
                set(self.achieved_by), set(self.next), set(self.resulted_in))

    def _chain(self, gid):
        found = [a for g, a in self.achieved_by if g == gid]
        frontier = list(found)
        for _ in range(30):   # *0..30
            frontier = [y for x, y in self.next if x in frontier and y not in found]
            found += frontier
        return found

    def execute(self, q, p=None):
        p = p or {}
        self.log.append(q)
        if q in self.fail:   # a str fails every time, a list fails once per item
            msg = self.fail[q]
            if isinstance(msg, list):
                msg = msg.pop(0)
                if not self.fail[q]:
                    del self.fail[q]
            raise RuntimeError(msg)
        row = lambda g: {k: v for k, v in g.items() if k != "embedding"}
        n = lambda count: [{"n": count}]
        aids, oids = set(p.get("aids", [])), set(p.get("oids", []))
        if q == fg.Q_GOAL_BY_ID:
            return [row(self.goals[p["gid"]])] if p["gid"] in self.goals else []
        if q == fg.Q_ALL_GOALS:
            return [row(g) for g in self.goals.values()]
        if q == fg.Q_EMBEDDING:
            return [{"embedding": self.goals[p["gid"]]["embedding"]}] if p["gid"] in self.goals else []
        if q == fg.Q_ACTIONS:
            return [{"id": a} for a in self._chain(p["gid"])]
        if q == fg.Q_OBSERVATIONS:
            return [{"id": o} for a, o in self.resulted_in if a in aids]
        if q == fg.Q_OTHER_GOALS:
            return n(sum(1 for g, a in self.achieved_by if a in aids and g != p["gid"]))
        if q == fg.Q_LEADS_IN:
            return n(sum(1 for x, a in self.next if a in aids and x not in aids))
        if q == fg.Q_LEADS_OUT:
            return n(sum(1 for a, y in self.next if a in aids and y not in aids))
        if q == fg.Q_SHARED_OBS:
            return n(sum(1 for x, o in self.resulted_in if o in oids and x not in aids))
        if q == "BEGIN TRANSACTION":
            self._snapshot = copy.deepcopy(self.state()); return []
        if q == "COMMIT":
            self._snapshot = None; return []
        if q == "ROLLBACK":
            (self.goals, self.actions, self.obs, self.achieved_by, self.next,
             self.resulted_in) = self._snapshot
            self._snapshot = None; return []
        if q == fg.Q_DELETE_OBS:
            self.obs -= oids; self.resulted_in = {(a, o) for a, o in self.resulted_in if o not in oids}; return []
        if q == fg.Q_DELETE_ACTIONS:
            self.actions -= aids
            self.achieved_by = {(g, a) for g, a in self.achieved_by if a not in aids}
            self.next = {(x, y) for x, y in self.next if x not in aids and y not in aids}
            self.resulted_in = {(a, o) for a, o in self.resulted_in if a not in aids}
            return []
        if q == fg.Q_DELETE_GOAL:
            if self.goal_delete_is_lost:
                return []
            if self.index_keeps_deleted:
                self.stale.add(p["gid"])
            self.goals.pop(p["gid"], None)
            self.achieved_by = {(g, a) for g, a in self.achieved_by if g != p["gid"]}
            return []
        if q == fg.Q_COUNT_GOAL:
            return n(int(p["gid"] in self.goals))
        if q == fg.Q_COUNT_ACTIONS:
            return n(len(self.actions & aids))
        if q == fg.Q_COUNT_OBS:
            return n(len(self.obs & oids))
        if q == fg.Q_DROP_INDEX:
            self.index = False; return []
        if q == fg.Q_CREATE_INDEX:
            self.index = True
            if self.rebuild_fixes_index:
                self.stale.clear()
            return []
        if q == fg.Q_QUERY_INDEX:
            return [{"id": g} for g in (sorted(self.stale) + list(self.goals))[:3]]
        raise AssertionError(f"unexpected query: {q}")


class FakeConn:
    def __init__(self, graph):
        self.graph = graph

    def execute(self, q, p=None):
        return self.graph.execute(q, p)

    def close(self):
        pass


@pytest.fixture
def world(tmp_path, monkeypatch):
    db = tmp_path / "data" / "kuzu_memory"
    db.parent.mkdir()
    db.write_bytes(b"main file")
    (tmp_path / "data" / "kuzu_memory.wal").write_bytes(b"wal")
    (tmp_path / "data" / "memory.db").write_bytes(b"unrelated")
    graph = FakeGraph()
    graph.add_goal("goal_exec_1", CMD, 2)
    graph.add_goal("goal_exec_2", "Open Notepad", 1)
    opened = []

    def open_db(path):
        path = Path(path)
        opened.append((path, sorted(p.name for p in db.parent.glob("kuzu_backup_*"))))
        if getattr(open_db, "refuse", None) and (path == db or getattr(open_db, "refuse_copy", False)):
            raise RuntimeError(open_db.refuse)
        return FakeConn(graph)

    monkeypatch.setattr(fg, "open_db", open_db)
    return type("World", (), dict(db=db, graph=graph, opened=opened, open_db=open_db))


def backups(world):
    return sorted(world.db.parent.glob("kuzu_backup_*"))


def test_dry_run_changes_nothing_and_never_opens_the_database(world, capsys):
    before = world.graph.state()
    assert fg.main(["--db", str(world.db), "--command", "create a folder named OFFLINE_CHECK on the desktop."]) == 0
    out = capsys.readouterr().out
    assert "goal_exec_1" in out and "Dry run: nothing was changed" in out
    assert "action_exec_1_0" in out and "obs_exec_1_1" in out
    assert world.graph.state() == before and backups(world) == []
    (path, _), = world.opened
    assert path != world.db and path.name == world.db.name, "only a temporary copy is opened"
    assert not any(q.startswith(("BEGIN", "MATCH (o:Observation) WHERE o.id IN $oids DETACH"))
                   for q in world.graph.log)


def test_yes_backs_up_first_then_deletes_only_that_goal(world, capsys):
    assert fg.main(["--db", str(world.db), "--goal-id", "goal_exec_1", "--yes"]) == 0
    (backup,) = backups(world)
    assert (backup / "kuzu_memory").read_bytes() == b"main file"
    assert (backup / "kuzu_memory.wal").read_bytes() == b"wal"
    assert not (backup / "memory.db").exists(), "only the Kùzu files are copied"
    (path, backups_at_open), = world.opened
    assert path == world.db and backups_at_open == [backup.name], "the backup is taken before the open"
    g = world.graph
    assert set(g.goals) == {"goal_exec_2"}
    assert g.actions == {"action_exec_2_0"} and g.obs == {"obs_exec_2_0"}
    assert g.achieved_by == {("goal_exec_2", "action_exec_2_0")} and g.next == set()
    writes = [q for q in g.log if q in ("BEGIN TRANSACTION", "COMMIT", fg.Q_DELETE_OBS,
                                        fg.Q_DELETE_ACTIONS, fg.Q_DELETE_GOAL)]
    assert writes == ["BEGIN TRANSACTION", fg.Q_DELETE_OBS, fg.Q_DELETE_ACTIONS, fg.Q_DELETE_GOAL, "COMMIT"]
    assert "Deleted goal_exec_1 with 2 action(s) and 2 observation(s)" in capsys.readouterr().out


@pytest.mark.parametrize("yes", [False, True])
def test_an_ambiguous_command_deletes_nothing(world, capsys, yes):
    world.graph.add_goal("goal_exec_3", CMD + ".", 1)
    before = world.graph.state()
    assert fg.main(["--db", str(world.db), "--command", CMD] + (["--yes"] if yes else [])) == 1
    out = capsys.readouterr().out
    assert "2 goals match; pick one with --goal-id" in out and "goal_exec_1" in out and "goal_exec_3" in out
    assert world.graph.state() == before


def test_no_match_deletes_nothing(world, capsys):
    before = world.graph.state()
    assert fg.main(["--db", str(world.db), "--command", "open calculator", "--yes"]) == 1
    assert "no goal matches" in capsys.readouterr().out and world.graph.state() == before


@pytest.mark.parametrize("yes", [False, True])
@pytest.mark.parametrize("selector", [["--goal-id", ""], ["--goal-id", "  "],
                                      ["--command", ""], ["--command", " . "], ["--command", "?!"]])
def test_a_blank_selector_is_refused(world, capsys, selector, yes):
    # A blank --goal-id used to fall through to command matching, where
    # normalize(None) == "" matched every goal stored without a command.
    world.graph.add_goal("goal_exec_5", None, 1)
    world.graph.add_goal("goal_exec_6", "  ", 1)
    before = world.graph.state()
    assert fg.main(["--db", str(world.db), *selector] + (["--yes"] if yes else [])) == 2
    assert "is blank" in capsys.readouterr().out
    assert world.graph.state() == before and world.opened == [] and backups(world) == []


def test_find_goals_never_matches_on_a_blank_selector(world):
    world.graph.add_goal("goal_exec_5", None, 1)
    conn = FakeConn(world.graph)
    assert fg.find_goals(conn, goal_id="") == [], "a blank id is looked up as an id"
    assert fg.find_goals(conn, command="") == [] and fg.find_goals(conn, command=None) == []
    assert [g["id"] for g in fg.find_goals(conn, command=CMD.upper() + "!")] == ["goal_exec_1"]


def test_a_goal_id_without_the_goal_prefix_is_refused(world, capsys):
    # Its steps can't be told apart by id (action_<exec>_N), so nothing is deleted.
    world.graph.goals["exec_7"] = dict(world.graph.goals["goal_exec_2"], id="exec_7")
    before = world.graph.state()
    assert fg.main(["--db", str(world.db), "--goal-id", "exec_7", "--yes"]) == 1
    out = capsys.readouterr().out
    assert "goal id 'exec_7' does not start with 'goal_'" in out and "Nothing deleted" in out
    assert world.graph.state() == before


def _stray_action(g):
    g.actions.add("action_exec_9_0"); g.next.add(("action_exec_1_1", "action_exec_9_0"))


def _shared_start(g):
    g.achieved_by.add(("goal_exec_2", "action_exec_1_0"))


def _leads_in(g):
    g.next.add(("action_exec_2_0", "action_exec_1_1"))


def _too_long(g):
    g.add_goal("goal_exec_4", "long", 33)


def _shared_obs(g):
    g.resulted_in.add(("action_exec_2_0", "obs_exec_1_0"))


@pytest.mark.parametrize("damage, gid, reason", [
    (_stray_action, "goal_exec_1", "actions not written with this goal"),
    (_shared_start, "goal_exec_1", "another goal starts at one of these actions"),
    (_leads_in, "goal_exec_1", "an action outside this goal leads into its steps"),
    (_too_long, "goal_exec_4", "the step chain goes on past what was collected"),
    (_shared_obs, "goal_exec_1", "an observation is shared with an action outside this goal"),
])
def test_stray_or_shared_steps_are_refused(world, capsys, damage, gid, reason):
    damage(world.graph)
    before = world.graph.state()
    assert fg.main(["--db", str(world.db), "--goal-id", gid, "--yes"]) == 1
    out = capsys.readouterr().out
    assert reason in out and "Nothing deleted" in out
    assert world.graph.state() == before


def test_a_failed_delete_is_rolled_back(world, capsys):
    world.graph.fail[fg.Q_DELETE_ACTIONS] = "disk full"
    before = world.graph.state()
    assert fg.main(["--db", str(world.db), "--goal-id", "goal_exec_1", "--yes"]) == 1
    assert "Delete failed and was rolled back: disk full" in capsys.readouterr().out
    assert world.graph.state() == before and "ROLLBACK" in world.graph.log


def test_an_index_refusal_is_retried_with_the_index_dropped(world):
    world.graph.fail[fg.Q_DELETE_GOAL] = ["Cannot delete from a table with a vector index"]
    assert fg.main(["--db", str(world.db), "--goal-id", "goal_exec_1", "--yes"]) == 0
    log = world.graph.log
    assert log.count("ROLLBACK") == 1 and log.count("COMMIT") == 1
    assert log.index(fg.Q_DROP_INDEX) < log.index("COMMIT") < log.index(fg.Q_CREATE_INDEX)
    assert "goal_exec_1" not in world.graph.goals and world.graph.index is True


def test_a_goal_still_there_after_the_delete_is_reported(world, capsys):
    world.graph.goal_delete_is_lost = True
    assert fg.main(["--db", str(world.db), "--goal-id", "goal_exec_1", "--yes"]) == 1
    out = capsys.readouterr().out
    assert "After the delete, the goal is still there. Restore from" in out and "Deleted goal" not in out


@pytest.mark.parametrize("rebuild_fixes_it, rc", [(True, 0), (False, 1)])
def test_a_stale_vector_index_is_rebuilt_once(world, capsys, rebuild_fixes_it, rc):
    world.graph.index_keeps_deleted, world.graph.rebuild_fixes_index = True, rebuild_fixes_it
    assert fg.main(["--db", str(world.db), "--goal-id", "goal_exec_1", "--yes"]) == rc
    out = capsys.readouterr().out
    assert "rebuilding the index" in out
    assert world.graph.log.count(fg.Q_DROP_INDEX) == 1 and world.graph.log.count(fg.Q_CREATE_INDEX) == 1
    assert ("the vector index still returns the goal" in out) is (not rebuild_fixes_it)


def test_a_missing_database_is_not_created(world, tmp_path, capsys):
    missing = tmp_path / "nope" / "kuzu_memory"
    assert fg.main(["--db", str(missing), "--goal-id", "goal_exec_1", "--yes"]) == 2
    assert world.opened == [] and not missing.exists()
    assert "does not exist" in capsys.readouterr().out


def test_a_dry_run_on_an_unreadable_copy_stops(world, capsys):
    world.open_db.refuse = "unreadable"
    world.open_db.refuse_copy = True
    assert fg.main(["--db", str(world.db), "--goal-id", "goal_exec_1"]) == 2
    assert "Close Mei first. Nothing done." in capsys.readouterr().out


def test_a_database_in_use_is_left_alone(world, capsys):
    world.open_db.refuse = "IO exception: Could not set lock on file"
    before = world.graph.state()
    assert fg.main(["--db", str(world.db), "--goal-id", "goal_exec_1", "--yes"]) == 2
    assert "Close Mei" in capsys.readouterr().out
    assert backups(world) == [], "a backup taken while the database was in use is removed"
    assert world.graph.state() == before


def test_the_database_must_be_named(world):
    with pytest.raises(SystemExit):
        fg.main(["--goal-id", "goal_exec_1", "--yes"])
    assert world.opened == []
    # Never Mei's configured memory: no Mei import (Mei.memory.graph's connection
    # opens whatever config.yaml names, and its package loads the embedder).
    tree = ast.parse((REPO / "Mei" / "tools" / "forget_goal.py").read_text(encoding="utf-8"))
    imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert imported and not any(name.split(".")[0] == "Mei" or not name for name in imported), imported


# ── the real Cypher, on a temporary Kùzu database ────────────────────────────

def _query(path, q, params=None):
    kuzu = pytest.importorskip("kuzu")
    db = kuzu.Database(str(path))
    conn = kuzu.Connection(db)
    try:
        result = conn.execute(q, params or {})
        rows = []
        while result.has_next():
            rows.append(result.get_next())
        result.close()
        return rows
    finally:
        conn.close()
        db.close()


def test_on_a_scratch_kuzu_database(tmp_path, monkeypatch, capsys):
    kuzu = pytest.importorskip("kuzu")
    monkeypatch.setattr(fg, "open_db", fg.KuzuDB)
    spec = importlib.util.spec_from_file_location("mei_graph_schema", REPO / "Mei" / "memory" / "graph" / "schema.py")
    schema = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(schema)   # schema.py imports nothing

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
        conn.execute("CREATE (s:Session {id: 's1'})")
        for gid, command, steps, i in (("goal_exec_1", CMD, 2, 0), ("goal_exec_2", "Open Notepad", 1, 1)):
            exec_id = gid[len("goal_"):]
            conn.execute("CREATE (g:Goal {id: $id, raw_command: $cmd, embedding: $emb, stability_score: 0.6})",
                         {"id": gid, "cmd": command, "emb": emb(i)})
            conn.execute("MATCH (g:Goal {id: $id}), (s:Session {id: 's1'}) CREATE (g)-[:PART_OF_SESSION]->(s)",
                         {"id": gid})
            for k in range(steps):
                a, o = f"action_{exec_id}_{k}", f"obs_{exec_id}_{k}"
                conn.execute("CREATE (a:Action {id: $a, tool_name: 'create_folder', parameters_json: '{}'})", {"a": a})
                conn.execute("CREATE (o:Observation {id: $o, success: true, result_data_json: '{}'})", {"o": o})
                conn.execute("MATCH (a:Action {id: $a}), (o:Observation {id: $o}) CREATE (a)-[:RESULTED_IN]->(o)",
                             {"a": a, "o": o})
                if k == 0:
                    conn.execute("MATCH (g:Goal {id: $g}), (a:Action {id: $a}) "
                                 "CREATE (g)-[:ACHIEVED_BY {execution_id: $e}]->(a)", {"g": gid, "a": a, "e": exec_id})
                else:
                    conn.execute("MATCH (x:Action {id: $p}), (a:Action {id: $a}) "
                                 "CREATE (x)-[:NEXT_ACTION {wait_ms: 0.0, condition: ''}]->(a)",
                                 {"p": f"action_{exec_id}_{k - 1}", "a": a})
        conn.execute("CALL CREATE_VECTOR_INDEX('Goal', 'goal_hnsw', 'embedding')")
    finally:
        conn.close()
        db.close()

    count = lambda label, p=path: _query(p, f"MATCH (n:{label}) RETURN count(*)")[0][0]
    assert fg.main(["--db", str(path), "--command", CMD.lower() + "."]) == 0, capsys.readouterr().out
    assert (count("Goal"), count("Action"), count("Observation")) == (2, 3, 3), "a dry run changes nothing"

    assert fg.main(["--db", str(path), "--goal-id", "goal_exec_1", "--yes"]) == 0, capsys.readouterr().out
    assert _query(path, "MATCH (g:Goal) RETURN g.id") == [["goal_exec_2"]]
    assert _query(path, "MATCH (a:Action) RETURN a.id") == [["action_exec_2_0"]]
    assert _query(path, "MATCH (o:Observation) RETURN o.id") == [["obs_exec_2_0"]]
    assert count("Session") == 1, "the shared session stays"
    hits = _query(path, "CALL QUERY_VECTOR_INDEX('Goal', 'goal_hnsw', $emb, 3) RETURN node.id", {"emb": emb(0)})
    assert ["goal_exec_1"] not in hits and ["goal_exec_2"] in hits

    (backup,) = sorted(path.parent.glob("kuzu_backup_*"))
    assert count("Goal", backup / "kuzu_memory") == 2, "the backup still holds the forgotten goal"
