"""CLM M1 regression: auxiliary inference must obey the same budget invariant.

The invariant established for CLM is that **every** inference request passes
through context-budget enforcement. The primary request path had a gate; the
tool-result summariser did not, and reserved output using the obsolete
``TOKEN_CHAR_RATIO = 3.5`` arithmetic without ever consulting the summary
model's own window.

Reported failure case (reproduced below as `Qwen/Qwen2.5-72B-Instruct`):
a 20,000-char chunk requested 9,486 prompt units plus a 28,571 output
reservation against a 32,768 window — 38,057 total, sent anyway, rejected by the
provider.
"""
from __future__ import annotations

from dataclasses import dataclass

import pytest

import runners.deepinfra as di
from core.context.budget import ContextBudget
from core.context.limits import ContextLimit, LimitSource
from core.prompts import build_summary_prompt


SMALL_WINDOW_MODEL = "Qwen/Qwen2.5-72B-Instruct"   # catalog: 32,768


class _Completion:
    def __init__(self, text: str) -> None:
        self._text = text

    def model_dump(self, exclude_none: bool = True) -> dict:
        return {"choices": [{"message": {"role": "assistant", "content": self._text}}]}


class RecordingProvider:
    """Records every outgoing request so a bypass is visible, not inferred."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.chat = self
        self.completions = self

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return _Completion("summarized")

    async def close(self) -> None:
        pass


@dataclass
class _Patched:
    provider: RecordingProvider

    def __init__(self, provider):
        self._p = provider

    @property
    def chat(self):
        return self._p

    async def close(self):
        pass


@pytest.fixture
def aux_client(monkeypatch, tmp_path):
    provider = RecordingProvider()

    def build(*, summary_model: str, summary_max_tokens: int | None = None,
              chunk_chars: int = 20_000):
        monkeypatch.setattr(di, "AsyncOpenAI", lambda *a, **kw: _Patched(provider))
        monkeypatch.setattr(di, "SUMMARY_MODEL_ID", summary_model, raising=False)
        monkeypatch.setattr(di, "SUMMARY_MAX_TOKENS", summary_max_tokens, raising=False)
        monkeypatch.setattr(di, "SUMMARY_CHUNK_CHARS", chunk_chars, raising=False)
        client = di.DeepInfraAgentClient(
            model="test-model",
            api_key="k",
            tools={},
            system_prompt="S",
            session_id="s1",
            session_store=di.JsonFileSessionStore(directory=str(tmp_path / "h")),
            context_window=131_072,
            max_tool_iterations=1,
        )
        client._budget = ContextBudget(
            limit=ContextLimit("test-model", 131_072, LimitSource.CATALOG),
            reserved_output=4_096,
        )
        client._workspace_id = "ws"
        client.provider = provider
        provider.calls.clear()
        return client

    build.provider = provider
    return build


class TestAuxiliaryRequestIsMeasured:
    def test_every_auxiliary_request_fits_its_models_window(self, aux_client):
        """The reported case: it must be trimmed, not sent whole."""
        client = aux_client(summary_model=SMALL_WINDOW_MODEL, chunk_chars=20_000)
        budget = client._auxiliary_budget()
        assert budget.limit.tokens == 32_768

        import asyncio
        asyncio.run(client._summarize_tool_result("x" * 20_000, "Bash"))

        assert client.provider.calls, "expected at least one summarisation call"
        for call in client.provider.calls:
            measured = budget.measure(call["messages"])
            assert measured.permitted, (
                f"auxiliary request exceeded its model's budget: "
                f"{measured.estimated_input:,} > {measured.usable:,}"
            )

    def test_the_obsolete_ratio_is_not_used_for_the_auxiliary_budget(self, aux_client):
        """28,571 reserved units came from chars/3.5; that must be gone."""
        client = aux_client(summary_model=SMALL_WINDOW_MODEL, chunk_chars=20_000)
        budget = client._auxiliary_budget()
        # usable = window - reserve - margin; with the old arithmetic the
        # reservation alone would exceed the window.
        assert budget.reserved_output < budget.limit.tokens

        import asyncio
        asyncio.run(client._summarize_tool_result("x" * 20_000, "Bash"))
        for call in client.provider.calls:
            assert call.get("max_tokens", 0) < budget.limit.tokens

    def test_output_reservation_is_against_the_summary_model(self, aux_client):
        client = aux_client(summary_model=SMALL_WINDOW_MODEL, summary_max_tokens=512)
        budget = client._auxiliary_budget()
        assert budget.reserved_output == 512

    def test_an_unresolvable_summary_model_raises(self, aux_client, monkeypatch):
        """An unknown auxiliary model is as unacceptable as an unknown primary."""
        from core.context.limits import ContextLimitUnresolved

        client = aux_client(summary_model="vendor/unlisted-summary-model")
        with pytest.raises(ContextLimitUnresolved):
            client._auxiliary_budget()


class TestFallbackIsHonest:
    def test_no_summary_model_states_truncation_explicitly(self, aux_client):
        client = aux_client(summary_model="")
        import asyncio
        out = asyncio.run(client._summarize_tool_result("x" * 50_000, "Bash"))
        assert "source was" in out.lower(), "the notice must state the source size"
        # With no store attached, the notice must NOT claim archival preservation.
        assert "NOT archived" in out
        assert client.provider.calls == [], "no request should be made without a model"

    def test_the_archival_claim_requires_a_real_artifact(self, aux_client, tmp_path):
        """The notice may claim preservation only when a reference exists."""
        from core.context.artifacts import ArtifactStore

        client = aux_client(summary_model="")
        client._artifact_store = ArtifactStore(tmp_path / "art")
        client._workspace_id = "ws"

        import asyncio
        out = asyncio.run(
            client._summarize_tool_result("y" * 50_000, "Bash", archive_ref_id="abc123")
        )
        assert "abc123" in out
        assert "tool_result_read" in out
        assert "NOT archived" not in out

    def test_an_unfittable_chunk_is_refused_not_sent(self, aux_client, monkeypatch):
        """If even a minimal request cannot fit, nothing is sent."""
        client = aux_client(summary_model=SMALL_WINDOW_MODEL)
        # A budget so small that no prompt fits.
        client._aux_budget = ContextBudget(
            limit=ContextLimit(SMALL_WINDOW_MODEL, 200, LimitSource.CATALOG),
            reserved_output=100,
        )
        import asyncio
        out = asyncio.run(client._summarize_tool_result("x" * 20_000, "Bash"))
        assert client.provider.calls == [], "an unfittable auxiliary request was sent"
        # The result is a labelled truncation, not a claim of preservation.
        assert "source was" in out.lower()
        assert "NOT archived" in out


class TestLegacyCompactionCannotBecomeReachable:
    """The other auxiliary path, which M1 leaves in place but inert."""

    def test_it_returns_immediately_when_a_budget_is_resolved(self, aux_client):
        client = aux_client(summary_model=SMALL_WINDOW_MODEL)
        client.messages = [{"role": "system", "content": "S"}] + [
            {"role": "user", "content": "x" * 1_000} for _ in range(50)
        ]
        before = list(client.messages)

        import asyncio
        asyncio.run(client._maybe_compact_history())

        assert client.messages == before, "legacy compaction rewrote the archive"

    def test_the_production_path_always_assigns_a_budget(self):
        """Guard on _context_budget() is what makes the legacy path inert.

        If client construction ever stopped assigning ``_budget``, the
        destructive path would silently become reachable again. This test pins
        the assignment rather than trusting the comment at the call site.
        """
        import inspect

        source = inspect.getsource(di.DeepInfraRunner._get_or_create_client)
        assert "client._budget = " in source


class TestOverridesDoNotLeakToTheSummaryModel:
    """An override aimed at the primary window must not inflate the summariser."""

    def test_a_large_primary_override_does_not_enlarge_the_summary_model(
        self, aux_client, monkeypatch
    ):
        # An operator sets a 1M window for the primary model.
        monkeypatch.setenv("DEEPINFRA_CONTEXT_WINDOW", "1000000")
        client = aux_client(summary_model=SMALL_WINDOW_MODEL)
        budget = client._auxiliary_budget()
        assert budget.limit.tokens == 32_768, (
            "the primary's override leaked onto the summary model: "
            f"{budget.limit.describe}"
        )
        assert budget.limit.source.value == "catalog"

    def test_the_auxiliary_request_still_fits_under_a_primary_override(
        self, aux_client, monkeypatch
    ):
        monkeypatch.setenv("DEEPINFRA_CONTEXT_WINDOW", "1000000")
        client = aux_client(summary_model=SMALL_WINDOW_MODEL)
        import asyncio
        asyncio.run(client._summarize_tool_result("z" * 40_000, "Bash"))

        budget = client._auxiliary_budget()
        for call in client.provider.calls:
            measured = budget.measure(call["messages"])
            assert measured.permitted, (
                f"aux request exceeded the summary model under a primary override: "
                f"{measured.estimated_input:,} > {measured.usable:,}"
            )

    def test_the_primary_still_honours_its_own_override(self, monkeypatch):
        """The override must still work where it was aimed: the primary model.

        Resolved through the provider settings object, which is where an
        operator's variable actually lands; ``resolve_context_limit`` called
        bare would only consult the catalog.
        """
        from core.context.limits import resolve_from_settings
        from core.providers import settings_for

        monkeypatch.setenv("DEEPINFRA_CONTEXT_WINDOW", "1000000")
        primary = resolve_from_settings(
            "deepseek-ai/DeepSeek-V4.1-Flash-1017",
            settings=settings_for("deepinfra"),
        )
        assert primary.tokens == 1_000_000
        assert primary.source.value == "provider_config"
