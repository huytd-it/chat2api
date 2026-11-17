"""Chuẩn hoá credential web-cookie và đoán hạn phiên.

Port từ OmniRoute (src/lib/providers/webCookieAuth.ts, src/shared/utils/
webCookieExpiry.ts), chỉnh cho mô hình của chat2api: credential gốc là
storage_state của Playwright, nên ngoài việc chuẩn hoá chuỗi Cookie người dùng
dán vào, module còn đổi qua lại giữa Cookie header và storage_state.

Module thuần: không DB, không mạng.
"""
from __future__ import annotations

import base64
import json
import re
import time

MAX_SCANNED_VALUE_CHARS = 4096


# ------------------------------------------------------------ chuẩn hoá input

def strip_cookie_prefix(raw: str | None) -> str:
    """Bỏ tiền tố `Bearer ` / `Cookie:` người dùng hay dán kèm."""
    text = (raw or "").strip()
    if not text:
        return ""
    text = re.sub(r"^bearer\s+", "", text, flags=re.I)
    return re.sub(r"^cookie:", "", text, flags=re.I).strip()


def json_cookies_to_header(raw: str | None) -> str | None:
    """JSON array kiểu cookie-editor/DevTools (`[{name, value, ...}]`) → header.

    Không phải JSON array thì trả None (để caller xử lý như chuỗi thường).
    Phần tử thiếu `name`/`value` thì ném ValueError.
    """
    text = (raw or "").strip()
    if not text.startswith("["):
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    if not isinstance(parsed, list):
        return None
    parts = []
    for i, entry in enumerate(parsed):
        if not isinstance(entry, dict):
            raise ValueError(f"cookie JSON phần tử {i}: phải là object")
        name, value = entry.get("name"), entry.get("value")
        if not isinstance(name, str) or not name:
            raise ValueError(f"cookie JSON phần tử {i}: thiếu 'name'")
        if not isinstance(value, str):
            raise ValueError(f"cookie JSON phần tử {i}: thiếu 'value'")
        parts.append(f"{name}={value}")
    return "; ".join(parts)


def normalize_session_cookie(raw: str | None, default_name: str = "") -> str:
    """Mọi kiểu dán (JSON, header, giá trị trần) → chuỗi Cookie header.

    Giá trị trần (không có `=`) được ghép thành `default_name=value`; không có
    `default_name` thì trả nguyên giá trị.
    """
    text = strip_cookie_prefix(raw)
    if not text:
        return ""
    as_json = json_cookies_to_header(text)
    if as_json is not None:
        return as_json
    if "=" in text or not default_name:
        return text
    return f"{default_name}={text}"


def parse_cookie_header(header: str | None) -> dict[str, str]:
    """`a=1; b=2` → {"a": "1", "b": "2"}; cặp hỏng bị bỏ qua."""
    out: dict[str, str] = {}
    for pair in strip_cookie_prefix(header).split(";"):
        name, sep, value = pair.strip().partition("=")
        if sep and name.strip():
            out[name.strip()] = value.strip()
    return out


def extract_cookie_value(raw: str | None, name: str) -> str:
    """Rút giá trị một cookie khỏi giá trị trần / `name=v` / cả blob header.

    Blob nhiều cookie mà không có `name` thì trả "".
    """
    text = strip_cookie_prefix(raw)
    if not text:
        return ""
    if ";" in text:
        return parse_cookie_header(text).get(name, "")
    prefix = f"{name}="
    if text.startswith(prefix):
        return text[len(prefix):]
    return text


# --------------------------------------------- header <-> storage_state

def header_to_storage_state(header: str | None, domain: str,
                            local_storage: dict[str, str] | None = None) -> dict:
    """Cookie header người dùng dán → storage_state Playwright cho `domain`.

    Cho phép nhập account bằng cookie copy từ DevTools thay vì phải đăng nhập
    trong cửa sổ của chat2api. Cookie đặt trên `.domain` để áp cho mọi subdomain.
    """
    host = domain.strip().lower().lstrip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host:
        raise ValueError("thiếu domain")
    cookies = [{
        "name": name, "value": value, "domain": f".{host}", "path": "/",
        "expires": -1, "httpOnly": False, "secure": True, "sameSite": "Lax",
    } for name, value in parse_cookie_header(normalize_session_cookie(header)).items()]
    origins = []
    if local_storage:
        origins.append({"origin": f"https://{host}",
                        "localStorage": [{"name": k, "value": str(v)}
                                         for k, v in local_storage.items()]})
    return {"cookies": cookies, "origins": origins}


def storage_state_cookie_header(state: dict | None, host: str) -> str:
    """Cookie header áp cho `host` lấy từ storage_state (khớp domain/subdomain)."""
    host = host.strip().lower().lstrip(".")
    parts = []
    for cookie in (state or {}).get("cookies") or []:
        domain = str(cookie.get("domain") or "").lower().lstrip(".")
        if domain and (host == domain or host.endswith("." + domain)):
            parts.append(f"{cookie.get('name')}={cookie.get('value', '')}")
    return "; ".join(parts)


# --------------------------------------------------------------- hạn phiên

def decode_jwt_exp(value) -> float | None:
    """`exp` (epoch giây) trong JWT `header.payload.signature`, không thì None."""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or len(raw) > MAX_SCANNED_VALUE_CHARS:
        return None
    parts = raw.split(".")
    if len(parts) != 3 or not parts[0] or not parts[1]:
        return None
    seg = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(seg))
    except (ValueError, TypeError):
        return None
    exp = payload.get("exp") if isinstance(payload, dict) else None
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or exp <= 0:
        return None
    return float(exp)


def derive_cookie_expiry(credential: str | None) -> float | None:
    """Hạn đầu tiên đoán được: cả chuỗi là JWT, hoặc một giá trị cookie là JWT.

    Cookie opaque (Claude sessionKey, Grok sso…) cố ý trả None — không bịa ngày.
    """
    text = (credential or "").strip()
    if not text or len(text) > MAX_SCANNED_VALUE_CHARS * 8:
        return None
    candidates = [text] + [v for v in parse_cookie_header(text).values() if v]
    for value in candidates:
        exp = decode_jwt_exp(value)
        if exp is not None:
            return exp
    return None


def storage_state_expiry(state: dict | None, host: str = "") -> float | None:
    """Hạn sớm nhất của phiên trong storage_state (epoch giây), None nếu không rõ.

    Xét cả `expires` của cookie phiên lẫn `exp` của JWT nằm trong giá trị cookie
    hay localStorage (Kimi/Qwen/Z.ai giữ token ở localStorage). Cookie phiên
    trình duyệt (`expires` <= 0) không có hạn nên bỏ qua.
    """
    from ..accounts import _looks_like_session

    host = host.strip().lower().lstrip(".")
    found: list[float] = []
    for cookie in (state or {}).get("cookies") or []:
        domain = str(cookie.get("domain") or "").lower().lstrip(".")
        if host and not (host == domain or host.endswith("." + domain)):
            continue
        if not _looks_like_session(cookie):
            continue
        exp = decode_jwt_exp(cookie.get("value"))
        if exp is None:
            expires = cookie.get("expires")
            if isinstance(expires, (int, float)) and not isinstance(expires, bool) and expires > 0:
                exp = float(expires)
        if exp is not None:
            found.append(exp)
    for origin in (state or {}).get("origins") or []:
        if host and host not in str(origin.get("origin") or "").lower():
            continue
        for item in origin.get("localStorage") or []:
            exp = decode_jwt_exp(item.get("value"))
            if exp is not None:
                found.append(exp)
    return min(found) if found else None


def expiry_status(exp: float | None, now: float | None = None,
                  warn_seconds: int = 24 * 3600) -> str:
    """`unknown` | `expired` | `expiring` (trong `warn_seconds`) | `valid`."""
    if exp is None:
        return "unknown"
    left = exp - (time.time() if now is None else now)
    if left <= 0:
        return "expired"
    return "expiring" if left <= warn_seconds else "valid"
