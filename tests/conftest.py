"""Shared pytest fixtures for the whole suite (audit 2026-11-04 D-29).

Root-cause background (F-QA-02): the api-layer module-level response cache
(``backend.api.deployment_cache._read_cache``) and the service-layer probe
caches (``deployment_version_probe._cuda_cache/_vllm_cache``) leaked probe
results across tests — one test's successful /cuda probe answered a later
test's "probe failure degrades to static list" assertion, and the resulting
red test stayed invisible for 2 days because local verification only ran
subsets.

This conftest resets the shared module-level caches before every test
function so test order and prior results can never mask a red one.
"""

import pytest

from backend.api import deployment_cache as _api_cache
from backend.service import deployment_version_probe as _version_probe


@pytest.fixture(autouse=True)
def _reset_shared_module_caches():
    """Reset module-level caches before each test function.

    Keeps the suite order-independent: neither the api-layer 10s TTL read
    cache nor the service-layer 15-minute probe cache can carry a value from
    one test into the next. A test that needs cache state within itself sets
    it up in its own body (the reset runs before the test body, not during).
    """
    _api_cache.reset_read_cache()
    _version_probe.reset_caches()
