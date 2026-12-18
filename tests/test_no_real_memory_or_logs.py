"""Phase 1a-f6 (F2): no test opens Mei's real memory database or writes to the
real logs/ folder. tests/conftest.py points both into each test's tmp_path;
these check that the code paths that reached them on Windows honour that.

On Windows the real execution logger was already imported (test_step_prompt.py
imports Mei.action), so the microplanner tests wrote logs/execution_*.json, and
build_step_prompt opened data/kuzu_memory to read the preferences. Here the
real modules are loaded from their files; kuzu is a recording stand-in. Each
test runs from a working directory of its own in tmp_path, so code that
ignored the redirect would write there, not into the repo.
"""
import importlib.util
import json
import os
import re
import sys
import types
from pathlib import Path

import pytest

from Mei.core import config as config_mod
from Mei.core import run_logger
from Mei.core.config import get_config, kuzu_database_path

REPO = Path(__file__).resolve().parent.parent


def _load(monkeypatch, name, relpath):
    spec = importlib.util.spec_from_file_location(name, REPO / relpath)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, mod)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def elsewhere(monkeypatch, tmp_path):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    return cwd


def test_each_test_gets_its_own_log_folder_and_database(tmp_path):
    assert os.environ["MEI_LOG_DIR"] == str(tmp_path / "logs")
    assert os.environ["MEI_KUZU_DIR"] == str(tmp_path / "data" / "kuzu_memory")
    assert get_config().kuzu.database_path == str(tmp_path / "data" / "kuzu_memory")
    assert kuzu_database_path() == str(tmp_path / "data" / "kuzu_memory")
    assert run_logger.logs_dir() == tmp_path / "logs"


def test_mei_kuzu_dir_comes_before_the_config_and_is_never_saved(monkeypatch, tmp_path):
    cfg = config_mod.Config()
    cfg.kuzu.database_path = "data/kuzu_memory"
    monkeypatch.delenv("MEI_KUZU_DIR")
    assert kuzu_database_path(cfg) == "data/kuzu_memory"
    monkeypatch.setenv("MEI_KUZU_DIR", "")
    assert kuzu_database_path(cfg) == "data/kuzu_memory"
    monkeypatch.setenv("MEI_KUZU_DIR", str(tmp_path / "elsewhere"))
    assert kuzu_database_path(cfg) == str(tmp_path / "elsewhere")
    # Mei saves its live config (web/session.py, when it finds a browser): the
    # override must not end up in config.yaml.
    path = tmp_path / "config.yaml"
    cfg.save(str(path))
    assert "elsewhere" not in path.read_text(encoding="utf-8")
    assert config_mod.Config.load(str(path)).kuzu.database_path == "data/kuzu_memory"


def test_logs_dir_defaults_to_logs(monkeypatch):
    monkeypatch.delenv("MEI_LOG_DIR")
    assert run_logger.logs_dir() == Path("logs")
    monkeypatch.setenv("MEI_LOG_DIR", "")
    assert run_logger.logs_dir() == Path("logs")


def test_the_run_log_goes_to_mei_log_dir(monkeypatch, tmp_path, elsewhere):
    for name in ("_log_file", "_log_path"):
        monkeypatch.setattr(run_logger, name, None)
    f = run_logger._open_log_file()
    try:
        assert run_logger.get_log_path().parent == tmp_path / "logs"
        assert not (elsewhere / "logs").exists()
    finally:
        f.close()


def test_the_execution_log_goes_to_mei_log_dir(monkeypatch, tmp_path, elsewhere):
    logger = _load(monkeypatch, "Mei.action.debug.logger", "Mei/action/debug/logger.py")
    logger.get_execution_logger().log_execution(raw_command="Create a folder named x on the Desktop",
                                                success=True, duration_ms=1.0, step_results=[])
    (written,) = (tmp_path / "logs").glob("execution_*.json")
    data = json.loads(written.read_text(encoding="utf-8"))
    assert [e["raw_command"] for e in data["executions"]] == ["Create a folder named x on the Desktop"]
    assert not (elsewhere / "logs").exists()


class FakeKuzu(types.ModuleType):
    """Records the paths Database() is given; every query returns no rows."""

    def __init__(self):
        super().__init__("kuzu")
        self.opened = []
        fake = self

        class Database:
            def __init__(self, path, *args, **kwargs):
                fake.opened.append(path)

        class Result:
            def get_column_names(self):
                return []

            def has_next(self):
                return False

        class Connection:
            def __init__(self, db):
                pass

            def execute(self, query, params=None):
                return Result()

            def close(self):
                pass

        self.Database, self.Connection = Database, Connection


def test_the_memory_database_is_the_test_one(monkeypatch, tmp_path, elsewhere):
    kuzu = FakeKuzu()
    monkeypatch.setitem(sys.modules, "kuzu", kuzu)
    _load(monkeypatch, "Mei.memory.graph.connection", "Mei/memory/graph/connection.py")
    preference = _load(monkeypatch, "Mei.memory.graph.preference", "Mei/memory/graph/preference.py")
    # The route test_step_prompt.py took: build_step_prompt -> the preferences.
    assert preference.get_preferences_for_prompt() == ""
    assert kuzu.opened == [str(tmp_path / "data" / "kuzu_memory")]


def test_a_config_loaded_again_still_opens_the_test_database(monkeypatch, tmp_path, elsewhere):
    # MeiTUI._bootstrap_agent and harness/mei_runner.py call init_config(),
    # which replaces the config object conftest.py patched (1a-f6 review): a
    # full-TUI test would have opened the config.yaml's database.
    monkeypatch.setattr(config_mod, "_config", config_mod._config)   # put back after the test
    real = elsewhere / "data" / "kuzu_memory"
    (elsewhere / "config.yaml").write_text(f"kuzu:\n  database_path: {real.as_posix()}\n", encoding="utf-8")
    loaded = config_mod.init_config()
    assert get_config() is loaded and loaded.kuzu.database_path == real.as_posix()
    assert kuzu_database_path() == str(tmp_path / "data" / "kuzu_memory")
    kuzu = FakeKuzu()
    monkeypatch.setitem(sys.modules, "kuzu", kuzu)
    connection = _load(monkeypatch, "Mei.memory.graph.connection", "Mei/memory/graph/connection.py")
    assert connection.get_kuzu_connection() is connection.get_kuzu_connection()
    assert kuzu.opened == [str(tmp_path / "data" / "kuzu_memory")]
    assert not real.parent.exists()


def test_the_runners_kuzu_dir_wins_over_an_inherited_one(monkeypatch, tmp_path):
    from harness import mei_runner
    monkeypatch.setenv("MEI_KUZU_DIR", str(tmp_path / "inherited"))   # put back after the test
    run_db = str(tmp_path / "run" / "kuzu_memory")
    cfg = config_mod.Config()
    mei_runner.use_memory(cfg, "fresh", run_db)
    assert cfg.kuzu.database_path == run_db and kuzu_database_path(cfg) == run_db
    real = config_mod.Config()
    mei_runner.use_memory(real, "real", None)
    assert real.kuzu.database_path == "data/kuzu_memory" and kuzu_database_path(real) == run_db
    with pytest.raises(SystemExit):
        mei_runner.use_memory(config_mod.Config(), "fresh", None)


# Last in this file: the stand-in modules stay in sys.modules until it ends.
@pytest.fixture(scope="module")
def made_by_an_earlier_test():
    """Loaded modules whose singletons an earlier test made. Module scope: in
    place before conftest.py's per-test fixture runs."""
    names = {"Mei.memory.graph.connection": "_instance", "Mei.action.debug.logger": "_logger_instance"}
    saved = {name: sys.modules.get(name) for name in names}
    for name, attr in names.items():
        stale = types.ModuleType(name)
        setattr(stale, attr, "made by an earlier test")
        sys.modules[name] = stale
    yield names
    for name, module in saved.items():
        if module is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = module


def test_singletons_an_earlier_test_made_are_set_aside(made_by_an_earlier_test):
    for name, attr in made_by_an_earlier_test.items():
        assert getattr(sys.modules[name], attr) is None, name


# ── 1a-g5: Mei/memory/graph/_test_connection.py is gone ──────────────────────
# It deleted data/kuzu_memory relative to the working directory (shutil.rmtree
# or os.remove): Mei's real memory whenever pytest ran from the repo root.

def test_no_module_deletes_the_memory_database_by_a_relative_path():
    assert not (REPO / "Mei" / "memory" / "graph" / "_test_connection.py").exists()
    offenders = []
    for path in (REPO / "Mei").rglob("*.py"):
        source = path.read_text(encoding="utf-8", errors="replace")
        if (re.search(r"""["']data[\\/]+kuzu_memory""", source)
                and re.search(r"\b(rmtree|os\.remove|unlink)\(", source)):
            offenders.append(str(path.relative_to(REPO)))
    assert offenders == []
