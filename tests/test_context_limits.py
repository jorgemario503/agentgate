"""CLM M1 regression: context-limit resolution (invariant: never silently off).

Origin: the DeepInfra runner read its context window from a setting that
defaulted to ``None``, and every guard was gated on that value. A blank
configuration therefore disabled trimming and compaction with no error and no
log line, and the transcript grew without bound until the provider rejected a
request at 1,048,584 tokens against a 1,048,576 cap.

These tests pin the replacement: the limit either resolves, or the caller gets
an error that names the fix. There is no third outcome.
"""
from __future__ import annotations

import pytest

from core.context import limits
from core.context.limits import (
    ContextLimitUnresolved,
    LimitSource,
    resolve_context_limit,
)


class TestResolutionHierarchy:
    """Layers are tried in order; explicit configuration always wins."""

    def test_explicit_provider_config_wins_over_everything(self):
        limit = resolve_context_limit(
            "deepseek-ai/DeepSeek-V4.1-Flash-1017",
            provider_config=65_536,
            global_config=32_768,
        )
        assert limit.tokens == 65_536
        assert limit.source is LimitSource.PROVIDER_CONFIG

    def test_global_config_wins_over_catalog(self):
        limit = resolve_context_limit(
            "deepseek-ai/DeepSeek-V4.1-Flash-1017",
            global_config=32_768,
        )
        assert limit.tokens == 32_768
        assert limit.source is LimitSource.GLOBAL_CONFIG

    def test_catalog_answers_when_nothing_is_configured(self):
        limit = resolve_context_limit("deepseek-ai/DeepSeek-V4.1-Flash-1017")
        assert limit.source is LimitSource.CATALOG
        assert limit.tokens == 1_048_576

    def test_maintained_override_answers_for_a_model_the_catalog_lacks(self):
        limit = resolve_context_limit(
            "vendor/unlisted",
            catalog={},
            manual={"vendor/unlisted": 8_192},
        )
        assert limit.tokens == 8_192
        assert limit.source is LimitSource.MANUAL_OVERRIDE

    def test_zero_and_negative_configuration_are_not_limits(self):
        # A zero in configuration must not look like "no limit"; it falls
        # through to the next layer, exactly like an unset value.
        limit = resolve_context_limit(
            "deepseek-ai/DeepSeek-V4.1-Flash-1017",
            provider_config=0,
            global_config=-1,
        )
        assert limit.source is LimitSource.CATALOG


class TestRefusalIsLoud:
    """The failure path is the whole point of the module."""

    def test_unknown_model_raises_rather_than_inventing_a_window(self):
        with pytest.raises(ContextLimitUnresolved):
            resolve_context_limit("vendor/not-in-catalog", catalog={})

    def test_the_error_names_the_model_and_the_fix(self):
        with pytest.raises(ContextLimitUnresolved) as excinfo:
            resolve_context_limit(
                "vendor/not-in-catalog", catalog={}, provider="deepinfra"
            )
        message = str(excinfo.value)
        assert "vendor/not-in-catalog" in message
        assert "DEEPINFRA_CONTEXT_WINDOW" in message
        # The message must be actionable, not just descriptive.
        assert "131072" in message

    def test_no_provider_wide_default_exists(self):
        """There must be no constant that silently answers for every model."""
        assert not hasattr(limits, "DEFAULT_CONTEXT_WINDOW")
        for name in dir(limits):
            if name.isupper() and "DEFAULT" in name:
                pytest.fail(f"unexpected provider-wide default: {name}")

    def test_a_different_provider_gets_its_own_variable_name(self):
        with pytest.raises(ContextLimitUnresolved) as excinfo:
            resolve_context_limit("x/y", catalog={}, provider="fireworks")
        assert "FIREWORKS_CONTEXT_WINDOW" in str(excinfo.value)


class TestCatalogProvenance:
    def test_catalog_max_tokens_is_recorded_but_never_used_as_output(self):
        """The catalog's max_tokens duplicates the window; it is not an output cap."""
        limit = resolve_context_limit("deepseek-ai/DeepSeek-V4.1-Flash-1017")
        assert limit.tokens == limit.catalog_max_tokens or limit.catalog_max_tokens is None

    def test_resolved_limit_rejects_a_non_positive_window(self):
        from core.context.limits import ContextLimit

        with pytest.raises(ValueError):
            ContextLimit("m", 0, LimitSource.CATALOG)

    def test_describe_reports_value_and_source(self):
        limit = resolve_context_limit("deepseek-ai/DeepSeek-V4.1-Flash-1017")
        assert "1,048,576" in limit.describe
        assert "catalog" in limit.describe


class TestSettingsBridge:
    """``resolve_from_settings`` must read the four-layer settings correctly."""

    def test_provider_variable_takes_precedence_over_global(self):
        class FakeSettings:
            context_window = 65_536
            context_window_source = "provider"

        limit = limits.resolve_from_settings("any/model", settings=FakeSettings())
        assert limit.tokens == 65_536
        assert limit.source is LimitSource.PROVIDER_CONFIG

    def test_global_is_used_when_the_provider_variable_is_absent(self):
        class FakeSettings:
            context_window = 32_768
            context_window_source = "global"

        limit = limits.resolve_from_settings("any/model", settings=FakeSettings())
        assert limit.tokens == 32_768
        assert limit.source is LimitSource.GLOBAL_CONFIG

    def test_a_cli_override_is_not_reported_as_a_provider_setting(self):
        class FakeSettings:
            context_window = 16_384
            context_window_source = "cli"

        limit = limits.resolve_from_settings("any/model", settings=FakeSettings())
        assert limit.tokens == 16_384
        assert limit.source is LimitSource.GLOBAL_CONFIG
