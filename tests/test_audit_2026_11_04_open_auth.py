"""Open-auth explicit-confirmation unit tests (audit 2026-11-04: D-34).

D-34 (user ruling): running WITHOUT an API_KEY leaves the auth gate open on
0.0.0.0. The startup path (main() in backend/main.py) now refuses to start
(fail-fast sys.exit(1)) unless the operator EXPLICITLY confirms open auth by
setting DEPLOY_ALLOW_OPEN_AUTH to the exact string "1". Strict "1"
semantics: any other value (or unset) counts as unconfirmed. With an
API_KEY set, the check is a no-op — the normal startup path is untouched.

check_open_auth_policy() is only called from main() — never at import time —
so importing backend.main is safe and these are plain unit tests of the
startup-policy branch.

Settings are mutated the project-standard way (see the D-15 pattern in
tests/test_audit_2026_11_04_middleware.py): patch.object on the settings
singleton, which restores the original value when the with-block exits, so
no case can leak state into the rest of the suite. Both API_KEY and
DEPLOY_ALLOW_OPEN_AUTH are pinned in EVERY case (the "unset" state is pinned
to the field default "") so the outcome never depends on the ambient
environment or .env.

Assertions are behavioral invariants only (refuse = SystemExit code 1;
allow = clean return) — never log wording, which is fragile.
"""
from unittest.mock import patch

import pytest

from backend.config.settings import settings
from backend.main import check_open_auth_policy

_KEY = "d34-unit-key"


def test_d34_no_key_no_confirmation_refuses_to_start():
    """No API_KEY and DEPLOY_ALLOW_OPEN_AUTH unset -> fail-fast startup
    refusal (SystemExit code 1). This is exactly the misconfiguration the
    D-34 ruling forbids running silently."""
    with patch.object(settings, "API_KEY", ""), \
         patch.object(settings, "DEPLOY_ALLOW_OPEN_AUTH", ""), pytest.raises(SystemExit) as exc:
        check_open_auth_policy()
    assert exc.value.code == 1


def test_d34_no_key_with_explicit_confirmation_starts():
    """No API_KEY + DEPLOY_ALLOW_OPEN_AUTH="1" (explicit operator
    confirmation) -> the check passes and startup is allowed."""
    with patch.object(settings, "API_KEY", ""), \
         patch.object(settings, "DEPLOY_ALLOW_OPEN_AUTH", "1"):
        result = check_open_auth_policy()
    assert result is None  # returned cleanly — no SystemExit


def test_d34_with_key_check_is_noop():
    """API_KEY set -> the auth gate is enforced, so the confirmation check
    must not intervene: it returns regardless of DEPLOY_ALLOW_OPEN_AUTH."""
    with patch.object(settings, "API_KEY", _KEY), \
         patch.object(settings, "DEPLOY_ALLOW_OPEN_AUTH", ""):
        result = check_open_auth_policy()
    assert result is None  # returned cleanly — no SystemExit


@pytest.mark.parametrize(
    "value",
    ["0", "true", "yes", " 1", "10", ""],
    ids=["zero", "true", "yes", "leading-space-1", "10", "empty"],
)
def test_d34_strict_one_semantics(value):
    """Strict "1" semantics (no key set): ANY value other than the exact
    string "1" counts as unconfirmed -> SystemExit code 1. Truthy-looking
    values ("true"/"yes"), near-misses ("0", "10", " 1") and the unset
    default ("") must all refuse to start."""
    with patch.object(settings, "API_KEY", ""), \
         patch.object(settings, "DEPLOY_ALLOW_OPEN_AUTH", value), pytest.raises(SystemExit) as exc:
        check_open_auth_policy()
    assert exc.value.code == 1
