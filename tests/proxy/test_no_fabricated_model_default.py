# SPDX-License-Identifier: Apache-2.0
"""A missing model id must never be replaced with a real model name.

Logging, forecast, streaming, and spend-guard estimation paths used to
default a missing model to a specific real model id. That fabricated an
execution fact: receipt/log rows and cost attribution ended up keyed to a
model that was never actually requested. These tests pin the corrected
behavior — a missing model is recorded as empty ("unknown"), cost is
estimated against default-class *rates* without naming a model.
"""

import io
import json

import pytest

# ---------------------------------------------------------------------------
# Spend-guard estimation with an unresolved model
# ---------------------------------------------------------------------------


class TestSpendGuardEmptyModel:
    def test_estimator_prices_with_default_rates_without_model_id(self):
        from tokenpak.proxy.spend_guard.estimator import estimate

        body = json.dumps(
            {
                "messages": [{"role": "user", "content": "hello there"}],
                "max_tokens": 100,
            }
        ).encode()
        est = estimate(body, "")
        # Cost is still projected (fail-safe: never unpriced) ...
        assert est.projected_cost_usd > 0
        # ... but the estimate carries no fabricated model id.
        assert est.model == ""

    def test_default_rates_match_rate_registry_default(self):
        from tokenpak.models import get_rates

        assert get_rates("") == get_rates(None)
        assert get_rates(None)["input"] > 0
