"""
  Forget one remembered goal, and the steps stored with it, in Mei's Kùzu memory.

  For a bad memory such as a false success that Tier 2 would replay. Close Mei,
  the TUI and any harness run that uses this database first.

  Usage:
      py -m Mei.tools.forget_goal --db data\\kuzu_memory --command "create a folder named offline_check on the Desktop"
      py -m Mei.tools.forget_goal --db data\\kuzu_memory --goal-id goal_exec_1764312345678
      Add --yes to delete. Without it this is a dry run that changes nothing.

  Dry run: the plan is made on a temporary copy, so the database itself is
  never opened. With --yes: the database and the files Kùzu keeps next to it
  (<name>.wal) are copied to <its folder>/kuzu_backup_<YYYYmmdd_HHMMSS>/ first;
  then the goal, its actions and their observations are deleted in one
  transaction and the result is checked. The shared Session node is kept.
  Undo: with Mei closed, copy the backup files back over the database.

  Refuses (and deletes nothing) when the goal is ambiguous, or when its steps
  are not exactly the ones written with it (ids action_<exec>_N / obs_<exec>_N,
  no other goal or action pointing into them).

  Imports only kuzu and the standard library: Mei.memory.graph would load the
  embedder, and Mei's own connection opens whatever config.yaml names.
"""

import argparse
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

GOAL_FIELDS = ("g.id AS id, g.raw_command AS raw_command, g.created_at AS created_at, "
               "g.stability_score AS stability_score, g.verified_total_count AS verified_total_count, "
               "g.verified_success_count AS verified_success_count, "
               "g.verified_reliability AS verified_reliability")
Q_GOAL_BY_ID = f"MATCH (g:Goal) WHERE g.id = $gid RETURN {GOAL_FIELDS}"
Q_ALL_GOALS = f"MATCH (g:Goal) RETURN {GOAL_FIELDS}"
Q_EMBEDDING = "MATCH (g:Goal) WHERE g.id = $gid RETURN g.embedding AS embedding"
# 30: Kùzu's default limit for a variable-length hop. A longer chain is caught
# by Q_LEADS_OUT below, so nothing is half-deleted.
Q_ACTIONS = ("MATCH (g:Goal)-[:ACHIEVED_BY]->(f:Action) WHERE g.id = $gid "
             "MATCH p = (f)-[:NEXT_ACTION*0..30]->(a:Action) RETURN DISTINCT a.id AS id")
Q_OBSERVATIONS = ("MATCH (a:Action)-[:RESULTED_IN]->(o:Observation) WHERE a.id IN $aids "
                  "RETURN DISTINCT o.id AS id")
Q_OTHER_GOALS = ("MATCH (g:Goal)-[:ACHIEVED_BY]->(a:Action) WHERE a.id IN $aids AND g.id <> $gid "
                 "RETURN count(*) AS n")
Q_LEADS_IN = ("MATCH (x:Action)-[:NEXT_ACTION]->(a:Action) WHERE a.id IN $aids AND NOT x.id IN $aids "
              "RETURN count(*) AS n")
Q_LEADS_OUT = ("MATCH (a:Action)-[:NEXT_ACTION]->(y:Action) WHERE a.id IN $aids AND NOT y.id IN $aids "
               "RETURN count(*) AS n")
Q_SHARED_OBS = ("MATCH (x:Action)-[:RESULTED_IN]->(o:Observation) WHERE o.id IN $oids AND NOT x.id IN $aids "
                "RETURN count(*) AS n")
Q_DELETE_OBS = "MATCH (o:Observation) WHERE o.id IN $oids DETACH DELETE o"
Q_DELETE_ACTIONS = "MATCH (a:Action) WHERE a.id IN $aids DETACH DELETE a"
Q_DELETE_GOAL = "MATCH (g:Goal) WHERE g.id = $gid DETACH DELETE g"
Q_COUNT_GOAL = "MATCH (g:Goal) WHERE g.id = $gid RETURN count(*) AS n"
Q_COUNT_ACTIONS = "MATCH (a:Action) WHERE a.id IN $aids RETURN count(*) AS n"
Q_COUNT_OBS = "MATCH (o:Observation) WHERE o.id IN $oids RETURN count(*) AS n"
Q_DROP_INDEX = "CALL DROP_VECTOR_INDEX('Goal', 'goal_hnsw')"
Q_CREATE_INDEX = "CALL CREATE_VECTOR_INDEX('Goal', 'goal_hnsw', 'embedding')"
Q_QUERY_INDEX = "CALL QUERY_VECTOR_INDEX('Goal', 'goal_hnsw', $emb, 3) RETURN node.id AS id"


class KuzuDB:
    """A kuzu Database + Connection whose execute() returns a list of dicts."""

    def __init__(self, path):
        import kuzu
        self._db = kuzu.Database(str(path))
        self._conn = kuzu.Connection(self._db)

    def execute(self, query, params=None):
        result = self._conn.execute(query, params or {})
        try:
            cols = result.get_column_names()
            rows = []
            while result.has_next():
                rows.append(dict(zip(cols, result.get_next())))
            return rows
        finally:
            result.close()   # kuzu: close results before the database

    def close(self):
        for obj in (self._conn, self._db):
            try:
                obj.close()
            except Exception:
                pass


open_db = KuzuDB   # tests replace this


def normalize(text) -> str:
    """Case, runs of spaces and a final .!? ignored. Looser than the pipeline's
    exact-repeat match (pipeline._normalize_command keeps case and punctuation),
    so the goal can be found by how the command reads; more than one match is
    refused, and the dry run shows the stored command."""
    return " ".join(str(text or "").lower().split()).rstrip(".!? ")


def db_files(db: Path) -> list:
    """The database and the files Kùzu keeps beside it (<name>.wal, ...)."""
    if db.is_dir():
        return [db]
    return [db] + sorted(p for p in db.parent.iterdir() if p.name.startswith(db.name + "."))


def copy_db(db: Path, dest_dir: Path) -> Path:
    """Copy the database files into a new folder; returns the copy of the database."""
    dest_dir.mkdir(parents=True, exist_ok=False)
    for f in db_files(db):
        if f.is_dir():
            shutil.copytree(f, dest_dir / f.name)
        else:
            shutil.copy2(f, dest_dir / f.name)
    return dest_dir / db.name


def _count(conn, query, params) -> int:
    rows = conn.execute(query, params)
    return int(rows[0]["n"]) if rows else 0


def find_goals(conn, goal_id=None, command=None) -> list:
    # "is not None": a blank --goal-id must not fall through to command
    # matching, where normalize(None) == "" matches goals with no command.
    if goal_id is not None:
        return conn.execute(Q_GOAL_BY_ID, {"gid": goal_id})
    want = normalize(command)
    if not want:
        return []
    return [g for g in conn.execute(Q_ALL_GOALS) if normalize(g.get("raw_command")) == want]


def make_plan(conn, goal) -> dict:
    gid = goal["id"]
    aids = sorted({r["id"] for r in conn.execute(Q_ACTIONS, {"gid": gid})})
    oids = sorted({r["id"] for r in conn.execute(Q_OBSERVATIONS, {"aids": aids})}) if aids else []
    emb = conn.execute(Q_EMBEDDING, {"gid": gid})
    return {"goal": goal, "actions": aids, "observations": oids,
            "embedding": emb[0].get("embedding") if emb else None}


def problems(conn, plan) -> list:
    """Reasons not to delete: anything that suggests the steps are shared or incomplete."""
    gid, aids, oids = plan["goal"]["id"], plan["actions"], plan["observations"]
    if not str(gid).startswith("goal_"):
        return [f"goal id {gid!r} does not start with 'goal_'"]
    exec_id = gid[len("goal_"):]
    out = []
    stray = [a for a in aids if not a.startswith(f"action_{exec_id}_")]
    if stray:
        out.append(f"actions not written with this goal: {stray}")
    stray = [o for o in oids if not o.startswith(f"obs_{exec_id}_")]
    if stray:
        out.append(f"observations not written with this goal: {stray}")
    if aids:
        if _count(conn, Q_OTHER_GOALS, {"aids": aids, "gid": gid}):
            out.append("another goal starts at one of these actions")
        if _count(conn, Q_LEADS_IN, {"aids": aids}):
            out.append("an action outside this goal leads into its steps")
        if _count(conn, Q_LEADS_OUT, {"aids": aids}):
            out.append("the step chain goes on past what was collected (more than 31 steps?)")
    if oids and _count(conn, Q_SHARED_OBS, {"oids": oids, "aids": aids}):
        out.append("an observation is shared with an action outside this goal")
    return out


def plan_for(conn, goal_id, command):
    """(plan, reasons to stop). plan is None when there is no single goal to forget."""
    goals = find_goals(conn, goal_id, command)
    if not goals:
        return None, ["no goal matches"]
    if len(goals) > 1:
        return None, [f"{len(goals)} goals match; pick one with --goal-id:"] + [
            f"  {g['id']}  created {g.get('created_at')}  {g.get('raw_command')!r}" for g in goals]
    plan = make_plan(conn, goals[0])
    return plan, problems(conn, plan)


def describe(plan) -> str:
    g = plan["goal"]
    return "\n".join([
        f"Goal:         {g['id']}",
        f"Command:      {g.get('raw_command')!r}",
        f"Created:      {g.get('created_at')}",
        f"Stability:    {g.get('stability_score')}   verified: {g.get('verified_success_count')}"
        f"/{g.get('verified_total_count')}   reliability: {g.get('verified_reliability')}",
        f"Actions:      {len(plan['actions'])}  {plan['actions']}",
        f"Observations: {len(plan['observations'])}  {plan['observations']}",
    ])


def _delete_in_transaction(conn, plan) -> None:
    conn.execute("BEGIN TRANSACTION")
    try:
        if plan["observations"]:
            conn.execute(Q_DELETE_OBS, {"oids": plan["observations"]})
        if plan["actions"]:
            conn.execute(Q_DELETE_ACTIONS, {"aids": plan["actions"]})
        conn.execute(Q_DELETE_GOAL, {"gid": plan["goal"]["id"]})
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise


def delete(conn, plan) -> None:
    """All or nothing. If Kùzu refuses to delete a node of the vector-indexed Goal
    table, retry once with the index dropped, then recreate it (Mei also
    recreates it at start-up, schema.create_vector_index)."""
    try:
        _delete_in_transaction(conn, plan)
        return
    except Exception as e:
        if "index" not in str(e).lower():
            raise
        print(f"[forget_goal] Delete refused ({e}); retrying with the vector index dropped.")
    conn.execute(Q_DROP_INDEX)
    try:
        _delete_in_transaction(conn, plan)
    finally:
        try:
            conn.execute(Q_CREATE_INDEX)
        except Exception as e:
            print(f"[forget_goal] Could not recreate the vector index ({e}); Mei recreates it at its next start.")


def leftovers(conn, plan) -> list:
    gid, out = plan["goal"]["id"], []
    if _count(conn, Q_COUNT_GOAL, {"gid": gid}):
        out.append("the goal is still there")
    if plan["actions"] and _count(conn, Q_COUNT_ACTIONS, {"aids": plan["actions"]}):
        out.append("some of its actions are still there")
    if plan["observations"] and _count(conn, Q_COUNT_OBS, {"oids": plan["observations"]}):
        out.append("some of its observations are still there")
    if plan.get("embedding") is not None:
        def still_indexed():
            return gid in [r["id"] for r in conn.execute(Q_QUERY_INDEX, {"emb": list(plan["embedding"])})]
        try:
            if still_indexed():
                print("[forget_goal] The vector index still returns the goal; rebuilding the index.")
                conn.execute(Q_DROP_INDEX)
                conn.execute(Q_CREATE_INDEX)
                if still_indexed():
                    out.append("the vector index still returns the goal")
        except Exception as e:
            print(f"[forget_goal] Vector index check skipped: {e}")
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Forget one remembered goal in Mei's Kùzu memory (a dry run unless --yes).")
    parser.add_argument("--db", required=True,
                        help="the Kùzu database, e.g. data\\kuzu_memory (no default: name it)")
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--goal-id", help="the goal's id, e.g. goal_exec_1764312345678")
    which.add_argument("--command", help="the goal's command (case, spaces and a final .!? ignored)")
    parser.add_argument("--yes", action="store_true", help="really delete it (after a backup)")
    args = parser.parse_args(argv)

    if args.goal_id is not None and not args.goal_id.strip():
        print("[forget_goal] --goal-id is blank. Nothing done.")
        return 2
    if args.command is not None and not normalize(args.command):
        print("[forget_goal] --command is blank (nothing is left once case, spaces and a final .!? "
              "are ignored). Nothing done.")
        return 2

    db = Path(args.db)
    if not db.exists():
        print(f"[forget_goal] {db} does not exist (Kùzu would create an empty database there). Nothing done.")
        return 2

    if not args.yes:
        with tempfile.TemporaryDirectory(prefix="mei_forget_goal_", ignore_cleanup_errors=True) as tmp:
            try:
                copy = copy_db(db, Path(tmp) / "copy")
            except OSError as e:
                print(f"[forget_goal] Could not copy {db} ({e}). Close Mei first. Nothing done.")
                return 2
            try:
                conn = open_db(copy)
            except Exception as e:
                print(f"[forget_goal] Could not open a copy of {db} ({e}). Close Mei first. Nothing done.")
                return 2
            try:
                plan, stop = plan_for(conn, args.goal_id, args.command)
            finally:
                conn.close()
        if plan:
            print(describe(plan))
        for line in stop:
            print(f"[forget_goal] {line}")
        if plan and not stop:
            print("[forget_goal] Dry run: nothing was changed. Add --yes to delete (a backup is made first).")
            return 0
        print("[forget_goal] Nothing would be deleted.")
        return 1

    backup = db.parent / f"kuzu_backup_{datetime.now():%Y%m%d_%H%M%S}"
    try:
        copy_db(db, backup)
    except OSError as e:
        print(f"[forget_goal] Backup failed ({e}). Close Mei first. Nothing deleted.")
        return 2
    try:
        conn = open_db(db)   # fails while Mei (or the TUI) holds the database
    except Exception as e:
        shutil.rmtree(backup, ignore_errors=True)   # taken while the database was in use
        print(f"[forget_goal] Could not open {db} ({e}). Close Mei, the TUI and any harness run "
              f"that uses it, then retry. Nothing deleted.")
        return 2
    print(f"[forget_goal] Backup: {backup}")
    try:
        plan, stop = plan_for(conn, args.goal_id, args.command)
        if plan:
            print(describe(plan))
        if not plan or stop:
            for line in stop:
                print(f"[forget_goal] {line}")
            print("[forget_goal] Nothing deleted.")
            return 1
        try:
            delete(conn, plan)
        except Exception as e:
            print(f"[forget_goal] Delete failed and was rolled back: {e}")
            return 1
        left = leftovers(conn, plan)
        for line in left:
            print(f"[forget_goal] After the delete, {line}. Restore from {backup} with Mei closed.")
        if left:
            return 1
        print(f"[forget_goal] Deleted {plan['goal']['id']} with {len(plan['actions'])} action(s) and "
              f"{len(plan['observations'])} observation(s). Undo: copy {backup} back with Mei closed.")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
