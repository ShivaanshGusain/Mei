"""1a-g3 (N6): /wipe really wipes Mei's memory database.

Since Kùzu 0.11 the database is one file (data/kuzu_memory) with its
write-ahead log beside it (kuzu_memory.wal). /wipe ran
shutil.rmtree(db_path, ignore_errors=True), which does nothing to a file,
and still printed "Wiped ..." and "Kùzu re-initialized." on the old data.

- connection.close_kuzu_connection closes the shared connection AND its
  Database (which holds the lock on the files), and forgets it.
- connection.delete_kuzu_database deletes the database (file, or folder for
  older Kùzu) and <name>.wal / .shadow / .tmp, nothing else, and returns what
  is still there.
- MeiTUI._do_wipe says "Wiped" only when everything is gone; otherwise it says
  what is left and does not re-initialise.

1a-g review: the /wipe dialog gives Cancel the focus and Esc cancels, so an
extra Enter right after /wipe cancels instead of wiping (Textual focused the
first button, "Yes, wipe"); only a deliberate move to "Yes, wipe" wipes.

Everything runs in tmp_path (tests/conftest.py points MEI_KUZU_DIR there);
connection.py is the real code, loaded from its file with a stand-in for kuzu
(not installed on Linux). The _do_wipe tests need Textual.
"""
import importlib.util
import os
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent


class FakeKuzu:
    """kuzu.Database / kuzu.Connection: opening a database that is not there
    creates the single file and its .wal (as Kùzu 0.11 does), an existing one
    is kept; close() is recorded."""

    def __init__(self):
        self.closed = []
        kz = self

        class Database:
            def __init__(self, path):
                self.path = path
                for name, data in ((path, b"kuzu"), (path + ".wal", b"wal")):
                    if not os.path.exists(name):
                        Path(name).write_bytes(data)

            def close(self):
                kz.closed.append(("db", self.path))

        class Connection:
            def __init__(self, db):
                self.db = db

            def close(self):
                kz.closed.append(("conn", self.db.path))

        self.module = types.ModuleType("kuzu")
        self.module.Database = Database
        self.module.Connection = Connection


def _pkg(name):
    m = types.ModuleType(name); m.__path__ = []
    return m


@pytest.fixture
def kuzu():
    return FakeKuzu()


@pytest.fixture
def conn_mod(monkeypatch, kuzu):
    for key, value in {"kuzu": kuzu.module, "Mei.memory": _pkg("Mei.memory"),
                       "Mei.memory.graph": _pkg("Mei.memory.graph")}.items():
        monkeypatch.setitem(sys.modules, key, value)
    spec = importlib.util.spec_from_file_location("Mei.memory.graph.connection",
                                                  REPO / "Mei" / "memory" / "graph" / "connection.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "Mei.memory.graph.connection", mod)
    spec.loader.exec_module(mod)
    return mod


def db_in(tmp_path):
    folder = tmp_path / "data"; folder.mkdir(exist_ok=True)
    return folder / "kuzu_memory"


def test_rmtree_ignore_errors_never_deleted_the_single_file_database(tmp_path):
    # What /wipe did (tui.py, before 1a-g3): no error, nothing deleted.
    import shutil
    db = db_in(tmp_path); db.write_bytes(b"kuzu")
    shutil.rmtree(db, ignore_errors=True)
    assert db.exists()


def test_the_database_file_and_the_files_beside_it_are_deleted(conn_mod, tmp_path):
    db = db_in(tmp_path)
    for name in ("kuzu_memory", "kuzu_memory.wal", "kuzu_memory.shadow", "kuzu_memory.tmp"):
        (db.parent / name).write_bytes(b"x")
    assert conn_mod.delete_kuzu_database(str(db)) == []
    assert sorted(p.name for p in db.parent.iterdir()) == []


def test_nothing_else_is_touched(conn_mod, tmp_path):
    db = db_in(tmp_path); db.write_bytes(b"x")
    keep = ["kuzu_memory.bak", "kuzu_memory_old", "kuzu_memory.wal.bak", "memory.db"]
    for name in keep:
        (db.parent / name).write_bytes(b"keep")
    backup = db.parent / "kuzu_backup_20261217"; backup.mkdir()
    (backup / "kuzu_memory").write_bytes(b"keep")
    assert conn_mod.delete_kuzu_database(db) == []
    assert sorted(p.name for p in db.parent.iterdir()) == sorted(keep + ["kuzu_backup_20261217"])
    assert (backup / "kuzu_memory").exists()


def test_an_older_folder_database_is_deleted(conn_mod, tmp_path):
    db = db_in(tmp_path); (db / "sub").mkdir(parents=True)
    (db / "catalog.kz").write_bytes(b"x"); (db / "sub" / "n.bin").write_bytes(b"x")
    assert conn_mod.delete_kuzu_database(str(db)) == []
    assert not db.exists()


def test_no_database_is_nothing_to_delete(conn_mod, tmp_path):
    assert conn_mod.delete_kuzu_database(str(db_in(tmp_path))) == []


def test_what_could_not_be_deleted_is_reported(conn_mod, tmp_path, monkeypatch):
    # On Windows a file another process holds open (e.g. /graph) cannot be deleted.
    db = db_in(tmp_path); db.write_bytes(b"x"); Path(str(db) + ".wal").write_bytes(b"x")
    real_remove = os.remove

    def locked(path, *a, **kw):
        if Path(path) == db:
            raise PermissionError(32, "The process cannot access the file", str(path))
        return real_remove(path, *a, **kw)

    monkeypatch.setattr(conn_mod.os, "remove", locked)
    assert conn_mod.delete_kuzu_database(str(db)) == [str(db)]
    assert db.exists() and not Path(str(db) + ".wal").exists()


def test_closing_closes_the_database_too(conn_mod, kuzu, tmp_path, monkeypatch):
    db = str(db_in(tmp_path))
    monkeypatch.setenv("MEI_KUZU_DIR", db)
    conn = conn_mod.get_kuzu_connection()
    assert conn_mod.get_kuzu_connection() is conn
    conn_mod.close_kuzu_connection()
    assert kuzu.closed == [("conn", db), ("db", db)], "the Database holds the file lock"
    assert conn_mod._instance is None
    conn_mod.close_kuzu_connection()                  # nothing open: nothing to do
    assert kuzu.closed == [("conn", db), ("db", db)]
    assert conn_mod.get_kuzu_connection() is not conn, "the next use opens a new one"


# ── MeiTUI._do_wipe ──────────────────────────────────────────────────────────

class Trace:
    def __init__(self):
        self.lines = []

    def write(self, text):
        self.lines.append(text)


@pytest.fixture
def wipe(monkeypatch, conn_mod, kuzu, tmp_path):
    """Runs MeiTUI._do_wipe on a stand-in for the app (no worker running),
    with the real connection.py on the fake kuzu and a stand-in for
    Mei.memory.graph's init_graph that opens a new database."""
    pytest.importorskip("textual")
    import Mei.cli.tui as tui
    db = str(db_in(tmp_path))
    monkeypatch.setenv("MEI_KUZU_DIR", db)
    rec = SimpleNamespace(trace=Trace(), started=0, inits=0, db=Path(db))

    def init_graph():
        rec.inits += 1
        conn_mod.get_kuzu_connection()
        graph._bootstrapped = True

    graph = types.ModuleType("Mei.memory.graph")
    graph.__path__ = []
    graph._bootstrapped = True
    graph.init_graph = init_graph
    graph.connection = conn_mod
    monkeypatch.setitem(sys.modules, "Mei.memory.graph", graph)
    monkeypatch.setattr(tui, "get_cancellation_token", lambda: SimpleNamespace(cancel=lambda: None))
    app = SimpleNamespace(query_one=lambda widget: rec.trace, _worker=None, _cmd_queue=None,
                          _start_worker=lambda: setattr(rec, "started", rec.started + 1))
    rec.run = lambda: tui.MeiTUI._do_wipe(app)
    return rec


def test_wipe_deletes_the_database_and_starts_a_new_one(wipe, conn_mod, kuzu):
    conn_mod.get_kuzu_connection()                     # the memory in use: kuzu_memory + .wal
    wal = Path(str(wipe.db) + ".wal")
    wipe.db.write_bytes(b"old goals"); wal.write_bytes(b"old wal")
    wipe.run()
    assert ("db", str(wipe.db)) in kuzu.closed, "closed before deleting"
    assert wipe.trace.lines == [f"[green]Wiped {wipe.db}[/green]", "[green]Kùzu re-initialized.[/green]"]
    assert wipe.inits == 1 and wipe.started == 1
    assert wipe.db.read_bytes() == b"kuzu" and wal.read_bytes() == b"wal", "a new, empty database"


def test_an_incomplete_wipe_says_what_is_left_and_does_not_reinitialise(wipe, conn_mod, monkeypatch):
    wipe.db.write_bytes(b"old goals")
    monkeypatch.setattr(conn_mod, "delete_kuzu_database", lambda path: [str(path)])
    wipe.run()
    (line,) = wipe.trace.lines
    assert line.startswith(f"[red]Wipe incomplete, still there: {wipe.db}[/red]") and "Wiped" not in line
    assert wipe.inits == 0 and wipe.started == 0
    assert wipe.db.read_bytes() == b"old goals"


# ── the /wipe dialog (MeiTUI._confirm_wipe) ──────────────────────────────────

def wipe_dialog(*keys):
    """Opens MeiTUI's /wipe dialog in a small host App, presses `keys`, and
    returns (the focused button's id right after it opened, wipes run,
    screens left)."""
    pytest.importorskip("textual")
    import asyncio
    from textual.app import App
    from Mei.cli.tui import MeiTUI
    wiped = []
    seen = {}

    class Host(App):
        _confirm_wipe = MeiTUI._confirm_wipe

        def _do_wipe(self):
            wiped.append(True)

    async def run():
        app = Host()
        async with app.run_test(size=(100, 40)) as pilot:
            app._confirm_wipe()
            await pilot.pause()
            seen["focused"] = app.focused.id if app.focused else None
            for key in keys:
                await pilot.press(key)
            await pilot.pause()
            seen["screens"] = len(app.screen_stack)

    asyncio.run(run())
    return seen["focused"], wiped, seen["screens"]


def test_cancel_has_the_focus_when_the_wipe_dialog_opens():
    assert wipe_dialog()[0] == "no"


@pytest.mark.parametrize("keys", [("enter",), ("enter", "enter"), ("escape",)])
def test_an_extra_enter_or_esc_after_wipe_cancels(keys):
    _, wiped, screens = wipe_dialog(*keys)
    assert wiped == [] and screens == 1, "the dialog closed, nothing wiped, the main screen kept"


def test_wiping_needs_a_deliberate_move_to_yes():
    assert wipe_dialog("shift+tab", "enter")[1:] == ([True], 1)
