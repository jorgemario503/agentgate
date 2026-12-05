"""Production resolution must contain no test-specific model exceptions.

Origin: the first M1 implementation reached its context limit through a
``TEST_ONLY_LIMITS`` table merged into production resolution, because 17
existing tests construct runners with placeholder model ids. That worked, but it
put test knowledge on the production path — an unknown model would silently
resolve if someone later added it to the table.

Resolution: the seam is gone. The catalog carries provider data only, and tests
that need a window for a placeholder id set the documented configuration
variable. These tests make that a rule rather than a convention.
"""
from __future__ import annotations

import pytest

from core.context import limits
from core.context.limits import (
    ContextLimitUnresolved,
    catalog_limits,
    resolve_context_limit,
)
from core.context.model_limits_generated import DEEPINFRA_LIMITS


class TestNoProductionTestSeam:
    def test_the_generated_catalog_module_has_no_fixture_table(self):
        import core.context.model_limits_generated as generated

        assert not hasattr(generated, "TEST_ONLY_LIMITS"), (
            "a test-only fixture table returned to the production catalog module"
        )

    def test_catalog_limits_returns_provider_data_only(self):
        from core.context.model_limits_generated import DEEPINFRA_LIMITS

        assert catalog_limits() == dict(DEEPINFRA_LIMITS)

    @pytest.mark.parametrize(
        "placeholder",
        ["test-model", "m", "main-model", "summary-model"],
    )
    def test_placeholder_ids_do_not_resolve(self, placeholder):
        with pytest.raises(ContextLimitUnresolved):
            resolve_context_limit(placeholder)

    def test_no_catalog_entry_looks_like_a_fixture(self):
        suspicious = [
            model_id
            for model_id in DEEPINFRA_LIMITS
            if "test" in model_id.lower()
            or model_id in ("m", "main-model", "summary-model")
        ]
        assert suspicious == []

    def test_the_resolver_has_no_hidden_fallback(self):
        """Every resolution must come from a named layer, never a default."""
        with pytest.raises(ContextLimitUnresolved):
            resolve_context_limit("vendor/definitely-not-in-catalog")

    def test_explicit_configuration_is_the_documented_test_escape(self):
        """The supported way to give a placeholder id a window."""
        limit = resolve_context_limit("test-model", provider_config=131_072)
        assert limit.tokens == 131_072
        assert limit.source.value == "provider_config"
