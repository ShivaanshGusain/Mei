import kuzu
import os
import shutil
import threading
from pathlib import Path
from typing import Any, Optional
from ...core.config import kuzu_database_path

class KuzuConnection:
    def __init__(self, db_path : str):
        self._db= kuzu.Database(db_path)
        self._conn = kuzu.Connection(self._db)
        self._lock = threading.RLock()

    def execute(self, query: str, params: dict = None) -> list[dict]:
        with self._lock:
            result = self._conn.execute(query, params or {})
            rows = []
            col_names = result.get_column_names()
            while result.has_next():
                row_values = result.get_next()
                rows.append(dict(zip(col_names, row_values)))
            return rows

    def close(self):
        # 1a-g3: the Database too: it holds the lock on the database files.
        for obj in (self._conn, self._db):
            try:
                obj.close()
            except Exception:
                pass

_instance : Optional[KuzuConnection] = None
_init_lock = threading.Lock()

def get_kuzu_connection() -> KuzuConnection:
    global _instance
    if _instance is None:
        with _init_lock:
            if _instance is None:
                # MEI_KUZU_DIR when set, else kuzu.database_path (1a-f6)
                path = kuzu_database_path()
                _instance = KuzuConnection(path)
    return _instance


def close_kuzu_connection() -> None:
    """Close the shared connection and its Database (1a-g3, /wipe): the
    Database holds the lock on the files, which Windows will not delete while
    they are open. The next get_kuzu_connection() opens a new one."""
    global _instance
    with _init_lock:
        instance, _instance = _instance, None
    if instance is not None:
        instance.close()


# Since Kùzu 0.11 a database is one file, <name>, with its write-ahead log
# <name>.wal beside it, and <name>.shadow / <name>.tmp while it checkpoints or
# spills (the suffixes in Kùzu 0.11.3's binary). Before 0.11 it was a folder.
KUZU_SIDE_FILE_SUFFIXES = (".wal", ".shadow", ".tmp")


def kuzu_database_files(db_path) -> list:
    """The database at db_path and the files Kùzu keeps beside it."""
    db = Path(db_path)
    return [db] + [db.with_name(db.name + suffix) for suffix in KUZU_SIDE_FILE_SUFFIXES]


def delete_kuzu_database(db_path) -> list:
    """Delete the database at db_path, a file or (older Kùzu) a folder, and
    the files Kùzu keeps beside it; nothing else. Returns the paths that are
    still there afterwards (empty: all gone). 1a-g3 (N6): /wipe's
    shutil.rmtree(ignore_errors=True) did nothing to the single-file
    database and still reported it wiped, and a WAL left behind could be
    replayed into the new database."""
    left = []
    for f in kuzu_database_files(db_path):
        try:
            if f.is_dir() and not f.is_symlink():
                shutil.rmtree(f)
            elif os.path.lexists(f):
                os.remove(f)
        except OSError:
            pass
        if os.path.lexists(f):
            left.append(str(f))
    return left
