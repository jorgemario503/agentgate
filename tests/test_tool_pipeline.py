"""Tests for core.context.tool_pipeline — the shared runner adapter (T01, T08, T12, T18)."""
import tempfile
import unittest

from core.context.tool_pipeline import ToolResultPipeline


def test_pipeline_writes_into_explicit_artifact_directory(tmp_path, monkeypatch):
    from core import config

    ambient = tmp_path / "ambient"
    explicit = tmp_path / "explicit"
    monkeypatch.setattr(config, "TOOL_ARTIFACT_DIR", str(ambient))
    pipeline = ToolResultPipeline(
        tmp_path, session_id="s", workspace_id="w", enabled=True,
        min_chars=1000, dedup_enabled=False, artifact_dir=explicit,
    )

    assert pipeline.process(_log(), tool_name="Bash") != _log()
    assert any(path.is_file() for path in explicit.rglob("*"))
    assert not ambient.exists()


def _log(n=2000):
    lines = [f"INFO step {i} ok latency={i % 7}ms" for i in range(n)]
    lines.insert(n // 2, "FATAL disk full at /var/data")
    return "\n".join(lines)


class TestPipelineDisabled(unittest.TestCase):
    """`enabled=False` disables *compression*.

    Dedup is a separate, independently-flagged stage (``CROSS_TURN_DEDUP_ENABLED``), so these
    tests set ``dedup_enabled=False`` explicitly. Without that they inherit whatever the host
    environment has exported, which is how this test came to pass on a clean machine and fail
    on one with the flag set — the ambient-config hazard conftest.py's docstring warns about.
    """

    def _pipeline(self, d):
        return ToolResultPipeline(d, session_id="s", workspace_id="w", enabled=False,
                                  min_chars=1000, dedup_enabled=False)

    def test_disabled_is_byte_identical(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._pipeline(d)
            text = _log()
            self.assertEqual(p.process(text, tool_name="Bash"), text)

    def test_disabled_no_artifact_written(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._pipeline(d)
            p.process(_log(), tool_name="Bash")
            # no artifacts directory populated
            arts = list((__import__("pathlib").Path(d) / "_artifacts").glob("**/*"))
            self.assertEqual([x for x in arts if x.is_file()], [])

    def test_disabled_leaves_dedup_independent(self):
        """Compression off does not silently disable dedup — they are separate stages."""
        with tempfile.TemporaryDirectory() as d:
            p = ToolResultPipeline(d, session_id="s", workspace_id="w",
                                   enabled=False, dedup_enabled=True)
            assert p.enabled is False
            assert p.dedup_enabled is True


class TestPipelineEnabled(unittest.TestCase):
    def test_enabled_compresses_and_is_retrievable(self):
        with tempfile.TemporaryDirectory() as d:
            p = ToolResultPipeline(d, session_id="s", workspace_id="w", enabled=True,
                                   min_chars=1000)
            text = _log()
            out = p.process(text, tool_name="Bash")
            self.assertNotEqual(out, text)
            self.assertLess(len(out), len(text))
            self.assertIn("FATAL disk full at /var/data", out)
            # extract the id from the handle and read the original back
            import re
            m = re.search(r"original=([0-9a-f]{64})", out)
            self.assertIsNotNone(m)
            back = p.read_original(m.group(1), 0, 10**7)
            self.assertEqual(back, text)

    def test_small_result_untouched_even_when_enabled(self):
        with tempfile.TemporaryDirectory() as d:
            p = ToolResultPipeline(d, session_id="s", workspace_id="w", enabled=True,
                                   min_chars=1000)
            small = "just a short result"
            self.assertEqual(p.process(small, tool_name="Bash"), small)

    def test_never_raises_on_bad_input(self):
        with tempfile.TemporaryDirectory() as d:
            p = ToolResultPipeline(d, session_id="s", workspace_id="w", enabled=True,
                                   min_chars=1000)
            self.assertIsNone(p.process(None, tool_name="Bash"))


class TestPipelineScopeIsolation(unittest.TestCase):
    def test_other_session_cannot_read(self):
        with tempfile.TemporaryDirectory() as d:
            p = ToolResultPipeline(d, session_id="A", workspace_id="w", enabled=True,
                                   min_chars=1000)
            import re
            out = p.process(_log(), tool_name="Bash")
            aid = re.search(r"original=([0-9a-f]{64})", out).group(1)
            q = ToolResultPipeline(d, session_id="B", workspace_id="w", enabled=True,
                                   min_chars=1000)
            with self.assertRaises(PermissionError):
                q.read_original(aid)


class TestPipelineDedup(unittest.TestCase):
    def test_repeat_emits_reference(self):
        with tempfile.TemporaryDirectory() as d:
            p = ToolResultPipeline(d, session_id="s", workspace_id="w",
                                   enabled=False, dedup_enabled=True, min_chars=100)
            text = "same file bytes\n" * 200
            first = p.process(text, tool_name="Bash")
            second = p.process(text, tool_name="Bash")
            self.assertEqual(first, text)          # first kept whole
            self.assertLess(len(second), len(text))  # second is a reference
            self.assertIn("duplicate", second.lower())
            self.assertIn("original=", second)

    def test_different_not_deduped(self):
        with tempfile.TemporaryDirectory() as d:
            p = ToolResultPipeline(d, session_id="s", workspace_id="w",
                                   enabled=False, dedup_enabled=True, min_chars=100)
            a = "alpha\n" * 200
            b = "beta\n" * 200
            pa = p.process(a, tool_name="Bash")
            pb = p.process(b, tool_name="Bash")
            self.assertEqual(pa, a)
            self.assertEqual(pb, b)

    def test_dedup_and_compression_compose(self):
        # dedup off-but-compress on, then exact repeat compresses both times
        with tempfile.TemporaryDirectory() as d:
            p = ToolResultPipeline(d, session_id="s", workspace_id="w",
                                   enabled=True, dedup_enabled=True, min_chars=1000)
            text = _log()
            first = p.process(text, tool_name="Bash")
            second = p.process(text, tool_name="Bash")
            # first compressed; second is a duplicate reference (shorter still)
            self.assertIn("original=", first)
            self.assertIn("duplicate", second.lower())
            self.assertLess(len(second), len(first))


if __name__ == "__main__":
    unittest.main()
