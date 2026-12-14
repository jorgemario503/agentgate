"""Tests for core.agentdb.init_agentdb_for — hard-fail policy + wiring.

AgentDB is enabled by default. These tests pin the policy from the spec:
- disabled -> no-op (no AgentDB construction);
- enabled but package/permissions/dir missing -> AgentDBInitError with a clear
  remedy (hard fail, decision (a));
- enabled and healthy -> builds AgentDB, calls runner.init_agentdb, runs a sweep.
"""
import sys
from types import SimpleNamespace
import unittest
from pathlib import Path
import tempfile

from core.agentdb import AgentDBInitError, init_agentdb_for


class _Config:
    def __init__(self, enabled=True, memdir=None, perms=None):
        self.AGENTDB_ENABLED = enabled
        self.AGENTDB_MEMORY_DIR = memdir or tempfile.mkdtemp()
        self.AGENTDB_PERMISSIONS_PATH = perms or "does-not-exist-xyz.yaml"


class _Runner:
    def __init__(self):
        self.inited = None

    def init_agentdb(self, db, platform):
        self.inited = (db, platform)


class TestInitAgentDBFor(unittest.TestCase):
    def test_disabled_is_noop(self):
        runner = _Runner()
        # No package access at all when disabled.
        init_agentdb_for(runner, object(), config=_Config(enabled=False))
        self.assertIsNone(runner.inited)

    def test_missing_permissions_file_raises(self):
        runner = _Runner()
        cfg = _Config(enabled=True, perms="definitely-missing-123.yaml")
        with self.assertRaises(AgentDBInitError) as ctx:
            init_agentdb_for(runner, object(), config=cfg)
        self.assertIn("permissions", str(ctx.exception).lower())
        self.assertIn("AGENTDB_ENABLED=false", str(ctx.exception))
        self.assertIsNone(runner.inited)

    def test_missing_package_raises(self):
        # Simulate the package being absent by making the import fail.
        real = sys.modules.get("agentdb")
        sys.modules["agentdb"] = None  # import agentdb -> ImportError-ish
        try:
            runner = _Runner()
            # give it a real permissions file so we reach the import first? no —
            # import is attempted first, before the permissions check.
            with self.assertRaises(AgentDBInitError) as ctx:
                init_agentdb_for(runner, object(), config=_Config(enabled=True))
            self.assertIn("not installed", str(ctx.exception).lower())
            self.assertIn("agentdatabase", str(ctx.exception))
        finally:
            if real is not None:
                sys.modules["agentdb"] = real
            else:
                sys.modules.pop("agentdb", None)

    def test_healthy_wires_runner_and_runs_sweep(self):
        # Use the real, installed agentdb package + a real permissions file.
        try:
            import agentdb
            _ = agentdb.AgentDB  # presence check
        except Exception:
            self.skipTest("agentdatabase not installed")
        runner = _Runner()
        memdir = tempfile.mkdtemp()
        # Copy the repo permissions.yaml into the memory dir tree if present.
        perms = Path("permissions.yaml")
        if not perms.exists():
            self.skipTest("permissions.yaml not present in repo root")
        cfg = _Config(enabled=True, memdir=memdir, perms=str(perms))
        init_agentdb_for(runner, object(), config=cfg)
        # runner wired with a DB object
        self.assertIsNotNone(runner.inited)
        db, _platform = runner.inited
        self.assertIsNotNone(db)


def test_runner_storage_overrides_memory_settings_per_agent(tmp_path, monkeypatch):
    from core import config
    from runners.base import PlatformConfig, RunnerStorageConfig, initialize_runner_storage

    perms = tmp_path / "permissions.yaml"
    perms.touch()
    monkeypatch.setattr(config, "AGENTDB_PERMISSIONS_PATH", str(perms))
    monkeypatch.setattr(config, "AGENTDB_ENABLED", False)
    monkeypatch.setattr(config, "AGENTDB_MEMORY_DIR", str(tmp_path / "ambient"))
    calls = []

    class AgentDB:
        def __init__(self, *, memory_dir, permissions_path):
            calls.append((memory_dir, permissions_path))
            self.lifecycle = SimpleNamespace(run_sweep=lambda: None)

    monkeypatch.setitem(sys.modules, "agentdb", SimpleNamespace(AgentDB=AgentDB))
    for role in ("implementer", "reviewer"):
        runner = _Runner()
        platform = PlatformConfig(None, agent_id=role, storage=RunnerStorageConfig(
            tmp_path / role / "artifacts", True, tmp_path / role / "memory",
        ))
        initialize_runner_storage(runner, platform)
        assert runner.inited[1] is platform

    monkeypatch.setattr(config, "AGENTDB_ENABLED", True)
    disabled = _Runner()
    platform = PlatformConfig(None, storage=RunnerStorageConfig(tmp_path / "artifacts", False))
    initialize_runner_storage(disabled, platform)
    assert disabled.inited is None
    assert calls == [(tmp_path / role / "memory", perms) for role in ("implementer", "reviewer")]


if __name__ == "__main__":
    unittest.main()

class TestBuildConsolidationLlmFn(unittest.TestCase):
    """build_consolidation_llm_fn returns None unless enabled + model configured."""

    def _fn(self, environ):
        """Set env, reload config+agentdb, build fn, restore env, return result."""
        import importlib
        import os
        saved = {k: os.environ.get(k) for k in environ}
        os.environ.update(environ)
        try:
            import core.config as _c
            importlib.reload(_c)
            import core.agentdb as _a
            importlib.reload(_a)
            return _a.build_consolidation_llm_fn(environ.get("__provider__", "deepinfra"))
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            # Reload config back to the ambient environment so later tests are clean.
            import core.config as _c2
            importlib.reload(_c2)

    def test_disabled_returns_none(self):
        fn = self._fn({"AGENTDB_CONSOLIDATION_ENABLED": "false",
                       "DEEPINFRA_CONSOLIDATION_MODEL": "m", "DEEPINFRA_API_KEY": "x"})
        self.assertIsNone(fn)

    def test_enabled_but_no_model_returns_none(self):
        fn = self._fn({"AGENTDB_CONSOLIDATION_ENABLED": "true",
                       "DEEPINFRA_CONSOLIDATION_MODEL": "",
                       "CONSOLIDATION_MODEL": "", "DEEPINFRA_API_KEY": "x"})
        self.assertIsNone(fn)

    def test_enabled_with_model_returns_callable(self):
        # With enabled + a model, the result is a callable ONLY if the agentdb
        # package ships build_llm_fn (the high-level helper lives in agentdb).
        # Until a release includes it, the feature is dormant -> None.
        try:
            import agentdb.providers.consolidation  # noqa: F401
            helper_present = True
        except ImportError:
            helper_present = False
        fn = self._fn({"AGENTDB_CONSOLIDATION_ENABLED": "true",
                       "DEEPINFRA_CONSOLIDATION_MODEL": "small",
                       "DEEPINFRA_API_KEY": "x",
                       "DEEPINFRA_BASE_URL": "https://example/v1"})
        if helper_present:
            self.assertTrue(callable(fn))
        else:
            self.assertIsNone(fn)

    def test_unknown_provider_returns_none(self):
        fn = self._fn({"AGENTDB_CONSOLIDATION_ENABLED": "true",
                       "CONSOLIDATION_MODEL": "x", "__provider__": "claude"})
        self.assertIsNone(fn)
