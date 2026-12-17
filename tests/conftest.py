"""Every test keeps away from Mei's real memory database and logs (Phase 1a-f6, F2).

The Windows suite run of 2026-12-16 opened data/kuzu_memory (test_step_prompt.py:
build_step_prompt reads the preferences) and wrote logs/execution_*.json (the
tests that drive the real MicroPlanner reached the real execution logger). For
every test, this points both into the test's own tmp_path, laid out like the
repo (tmp_path/data/kuzu_memory, tmp_path/logs):

- the memory database: MEI_KUZU_DIR, which Mei/core/config.py's
  kuzu_database_path() puts before kuzu.database_path wherever the database
  is opened (Mei/memory/graph/connection.py, the /graph viewer) or wiped
  (/wipe). It is read on every call, so a config that init_config() loads
  again (MeiTUI._bootstrap_agent, harness/mei_runner.py) still points here.
  The live config's kuzu.database_path is set too, for code that reads it;
- the log folder: MEI_LOG_DIR, which Mei/core/run_logger.py (run_*.log) and
  the execution logger (execution_*.json) read.

A database connection or execution logger that an earlier test made keeps its
own path, so each is set aside for the test (monkeypatch puts it back after).
"""
import sys

import pytest


@pytest.fixture(autouse=True)
def _mei_state_in_tmp_path(monkeypatch, tmp_path):
    monkeypatch.setenv("MEI_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("MEI_KUZU_DIR", str(tmp_path / "data" / "kuzu_memory"))
    from Mei.core.config import get_config
    monkeypatch.setattr(get_config().kuzu, "database_path", str(tmp_path / "data" / "kuzu_memory"))
    for module, singleton in (("Mei.memory.graph.connection", "_instance"),
                              ("Mei.action.debug.logger", "_logger_instance")):
        loaded = sys.modules.get(module)
        if loaded is not None and hasattr(loaded, singleton):
            monkeypatch.setattr(loaded, singleton, None)
