import base64
import json

import pytest

from chat2api.providers import web_cookie as wc


def _jwt(payload: dict) -> str:
    def seg(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")
    return f"{seg({'alg': 'none'})}.{seg(payload)}.sig"


def test_strip_prefix():
    assert wc.strip_cookie_prefix("  Bearer abc ") == "abc"
    assert wc.strip_cookie_prefix("Cookie: a=1; b=2") == "a=1; b=2"
    assert wc.strip_cookie_prefix(None) == ""


def test_json_cookies_to_header():
    raw = json.dumps([{"name": "sso", "value": "x", "domain": ".grok.com"},
                      {"name": "sso-rw", "value": "y"}])
    assert wc.json_cookies_to_header(raw) == "sso=x; sso-rw=y"
    assert wc.json_cookies_to_header("a=1") is None
    assert wc.json_cookies_to_header("[]") == ""
    with pytest.raises(ValueError, match="name"):
        wc.json_cookies_to_header('[{"value": "x"}]')


def test_normalize_session_cookie():
    assert wc.normalize_session_cookie("tok", "sessionKey") == "sessionKey=tok"
    assert wc.normalize_session_cookie("Cookie: a=1", "x") == "a=1"
    assert wc.normalize_session_cookie('[{"name":"a","value":"1"}]') == "a=1"


def test_extract_cookie_value():
    blob = "foo=1; sso=abc; bar=2"
    assert wc.extract_cookie_value(blob, "sso") == "abc"
    assert wc.extract_cookie_value(blob, "nope") == ""
    assert wc.extract_cookie_value("sso=abc", "sso") == "abc"
    assert wc.extract_cookie_value("abc", "sso") == "abc"


def test_header_storage_state_roundtrip():
    state = wc.header_to_storage_state("Cookie: sso=x; sso-rw=y", "www.grok.com",
                                       {"token": "t"})
    assert [c["name"] for c in state["cookies"]] == ["sso", "sso-rw"]
    assert all(c["domain"] == ".grok.com" for c in state["cookies"])
    assert state["origins"][0]["localStorage"] == [{"name": "token", "value": "t"}]
    assert wc.storage_state_cookie_header(state, "grok.com") == "sso=x; sso-rw=y"
    assert wc.storage_state_cookie_header(state, "other.com") == ""


def test_decode_jwt_exp():
    assert wc.decode_jwt_exp(_jwt({"exp": 1700000000})) == 1700000000
    assert wc.decode_jwt_exp(_jwt({"sub": "u"})) is None
    assert wc.decode_jwt_exp("opaque-value") is None
    assert wc.decode_jwt_exp("a.!!!.c") is None


def test_derive_cookie_expiry_from_header_pair():
    token = _jwt({"exp": 1800000000})
    assert wc.derive_cookie_expiry(f"foo=1; __Secure-next-auth.session-token={token}") == 1800000000
    assert wc.derive_cookie_expiry("sessionKey=opaque") is None


def test_storage_state_expiry_takes_earliest():
    state = {
        "cookies": [
            {"name": "session_id", "value": "opaque", "domain": ".x.com", "expires": 2000000000},
            {"name": "auth", "value": _jwt({"exp": 1900000000}), "domain": ".x.com", "expires": -1},
            {"name": "_ga", "value": "1", "domain": ".x.com", "expires": 1000},
            {"name": "session", "value": "v", "domain": ".other.com", "expires": 100},
        ],
        "origins": [{"origin": "https://x.com",
                     "localStorage": [{"name": "token", "value": _jwt({"exp": 1950000000})}]}],
    }
    assert wc.storage_state_expiry(state, "x.com") == 1900000000
    assert wc.storage_state_expiry({"cookies": []}) is None


def test_expiry_status():
    assert wc.expiry_status(None) == "unknown"
    assert wc.expiry_status(100, now=200) == "expired"
    assert wc.expiry_status(1000, now=900) == "expiring"
    assert wc.expiry_status(10**9, now=0) == "valid"
