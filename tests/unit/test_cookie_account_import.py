"""Nhập account bằng cookie dán tay + lưu hạn phiên (cookie_expires_at)."""

import base64
import json

import pytest

from chat2api import profiles, store


def _jwt(exp: int) -> str:
    def seg(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")
    return f"{seg({'alg': 'none'})}.{seg({'exp': exp})}.sig"


@pytest.fixture
def db(tmp_path):
    s = store.connect(tmp_path / "chat2api.db")
    s.migrate()
    try:
        yield s
    finally:
        store.shutdown()


def test_import_cookie_writes_state_and_expiry(db, tmp_path):
    profile = profiles.ensure_profile("main", tmp_path / "profiles")
    recipes = tmp_path / "recipes"
    token = _jwt(1900000000)
    item = profiles.import_cookie_account(
        profile.id, "chatgpt.com", "work",
        f"Cookie: __Secure-next-auth.session-token={token}; oai-did=x", recipes)
    assert item["host"] == "chatgpt.com" and item["cookies"] == 2
    assert item["cookie_expires_at"] == 1900000000 * 1000

    rows = profiles.accounts_of(profile.id)
    assert rows[0]["cookie_expires_at"] == 1900000000 * 1000
    seeds = profiles.pending_seeds(profile.id)
    assert len(seeds) == 1
    state = json.loads(seeds[0][1].read_text(encoding="utf-8"))
    assert {c["domain"] for c in state["cookies"]} == {".chatgpt.com"}


def test_reimport_with_opaque_cookie_clears_expiry(db, tmp_path):
    profile = profiles.ensure_profile("main", tmp_path / "profiles")
    recipes = tmp_path / "recipes"
    profiles.import_cookie_account(profile.id, "x.com", "main", f"auth={_jwt(1900000000)}", recipes)
    profiles.import_cookie_account(profile.id, "x.com", "main", "auth=opaque", recipes)
    assert profiles.accounts_of(profile.id)[0]["cookie_expires_at"] is None


def test_local_storage_token_expiry_and_bare_value(db, tmp_path):
    profile = profiles.ensure_profile("main", tmp_path / "profiles")
    recipes = tmp_path / "recipes"
    item = profiles.import_cookie_account(
        profile.id, "kimi.ai", "main", "", recipes,
        local_storage={"access_token": _jwt(1800000000)})
    assert item["cookie_expires_at"] == 1800000000 * 1000
    item = profiles.import_cookie_account(profile.id, "claude.ai", "main", "sk-opaque",
                                          recipes, cookie_name="sessionKey")
    assert item["cookies"] == 1


def test_bad_cookie_is_rejected(db, tmp_path):
    profile = profiles.ensure_profile("main", tmp_path / "profiles")
    with pytest.raises(ValueError):
        profiles.import_cookie_account(profile.id, "x.com", "main", "  ", tmp_path / "r")
    with pytest.raises(ValueError, match="cookie_name"):
        profiles.import_cookie_account(profile.id, "x.com", "main", "bare", tmp_path / "r")
    with pytest.raises(ValueError, match="name"):
        profiles.import_cookie_account(profile.id, "x.com", "main", '[{"value":"1"}]',
                                       tmp_path / "r")
