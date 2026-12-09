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

import os
import shutil
import tempfile

# audit 2026-11-26 T-08: keep the suite out of the REAL data/ state files.
#
# The singletons resolve their paths at IMPORT time (``state_machine``
# loads/writes ``data/models_state.json``, the deployment task store
# persists ``data/deployment_tasks.json`` on construction, before any
# fixture runs) — so a fixture is too late. Instead: copy the current
# state files into a scratch dir (in-memory state at import time is
# identical to running against the real files) and point VDB_DATA_DIR
# at it. This MUST run before the backend imports below. The scratch dir
# is intentionally left behind (small; keeps atexit flushes valid).
_REAL_DATA_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
_TMP_DATA_DIR = tempfile.mkdtemp(prefix="vdb-pytest-data-")
# audit 2026-11-26 T-08 residual: auto_bench_pending.json /
# benchmark_results.json (model_benchmark.py, now VDB_DATA_DIR-aware too)
# were the last persisted files pytest still touched — copy + redirect.
for _name in ("models_state.json", "deployment_state.json",
              "deployment_tasks.json", "auto_bench_pending.json",
              "benchmark_results.json"):
    _src = os.path.join(_REAL_DATA_DIR, _name)
    if os.path.exists(_src):
        shutil.copy2(_src, os.path.join(_TMP_DATA_DIR, _name))
_logs_src = os.path.join(_REAL_DATA_DIR, "deployment_logs")
if os.path.isdir(_logs_src):
    shutil.copytree(_logs_src, os.path.join(_TMP_DATA_DIR, "deployment_logs"),
                    dirs_exist_ok=True)
os.environ["VDB_DATA_DIR"] = _TMP_DATA_DIR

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
