"""Dashboard token safety: startup output and rotation never expose the token.

Covers Phase 2 (no token / token-bearing URL in the startup banner, redaction
of fragment tokens) and Phase 3 (secure rotation invalidates the old token).
"""

import os
import stat

import pytest

from rflow import dashboard_auth as auth
from rflow.dashboard import startup_banner
from rflow.logsafety import redact

POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX file modes (Windows uses ACLs)")


def _make_token(path):
    return auth.load_or_create_token(path)


def test_startup_banner_never_contains_token(tmp_path):
    path = tmp_path / "dashboard-token"
    token = _make_token(path)
    for show in (True, False):
        banner = startup_banner("127.0.0.1", 5555, path, show_unlock_link=show)
        assert token not in banner
        assert "#token=" not in banner
        assert "token=" not in banner.replace("Unlock token:", "").replace("token rotated", "")
        if show:
            # The owner-only path is fine to show; the value is not.
            assert str(path) in banner


def test_startup_banner_shows_safe_base_url(tmp_path):
    path = tmp_path / "dashboard-token"
    _make_token(path)
    banner = startup_banner("127.0.0.1", 5555, path, show_unlock_link=True)
    assert "http://127.0.0.1:5555/" in banner
    assert "rFlow Dashboard running on port 5555" in banner


def test_redact_masks_fragment_and_query_tokens():
    secret = "A" * 43
    assert secret not in redact(f"http://127.0.0.1:5555/#token={secret}")
    assert secret not in redact(f"http://x/?token={secret}")
    assert secret not in redact(f"http://x/?api_key={secret}")
    assert "***" in redact(f"http://127.0.0.1:5555/#token={secret}")


def test_bearer_accepts_valid_rejects_invalid():
    token = "B" * 43
    assert auth.bearer_ok([f"Bearer {token}"], token)
    assert not auth.bearer_ok([f"Bearer {'C' * 43}"], token)
    assert not auth.bearer_ok([f"Basic {token}"], token)


@POSIX
def test_rotate_token_invalidates_old_and_keeps_secure_perms(tmp_path):
    path = tmp_path / "dashboard-token"
    old = _make_token(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    auth.rotate_token(path)
    new = _make_token(path)

    assert new != old
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # New token authenticates; the rotated-out token is rejected.
    assert auth.bearer_ok([f"Bearer {new}"], new)
    assert not auth.bearer_ok([f"Bearer {old}"], new)


@POSIX
def test_token_store_reload_picks_up_rotation(tmp_path):
    path = tmp_path / "dashboard-token"
    store = auth.TokenStore(path)
    old = store.get()

    auth.rotate_token(path)
    store.reload()
    new = store.get()

    assert new != old