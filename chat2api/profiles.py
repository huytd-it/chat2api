"""Profile Chromium dùng lại được (docs/design-v2.md §3).

Một profile = một thư mục `user_data_dir` = một danh tính trình duyệt đầy đủ:
cookie + localStorage + IndexedDB + service worker của **mọi** domain cùng lúc.
Khác hẳn `storage_state` (chỉ cookie + localStorage, một file một domain).

Module này chỉ giữ phần *trạng thái* của profile: hàng trong DB, thư mục trên
đĩa, khoá pid, và seed lần đầu từ storage_state cũ. Phần mở browser thật nằm ở
`browserpool.py`.

Toàn bộ hàm ở đây là blocking (SQLite + os.path) nên phải gọi qua
`asyncio.to_thread` khi ở trong handler async.
"""

from __future__ import annotations

import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from . import store
from .browserpool import MODES

NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
DEFAULT_PROFILE = "main"


class ProfileLocked(RuntimeError):
    """user_data_dir đang bị một tiến trình Chromium khác giữ."""


@dataclass
class Profile:
    id: int
    name: str
    user_data_dir: str
    headless: bool
    max_tabs: int
    scrapling_mode: str
    proxy: str | None
    user_agent: str | None
    locale: str
    timezone: str | None
    viewport: str

    @property
    def viewport_size(self) -> dict | None:
        """'1280x800' -> {'width': 1280, 'height': 800}; None nếu không đọc được."""
        try:
            width, height = self.viewport.lower().split("x", 1)
            return {"width": int(width), "height": int(height)}
        except (ValueError, AttributeError):
            return None


def valid_name(name: str) -> bool:
    return bool(name) and NAME_RE.fullmatch(name) is not None


def _row_to_profile(row: sqlite3.Row) -> Profile:
    return Profile(
        id=row["id"], name=row["name"], user_data_dir=row["user_data_dir"],
        headless=bool(row["headless"]), max_tabs=int(row["max_tabs"]),
        scrapling_mode=row["scrapling_mode"], proxy=row["proxy"], user_agent=row["user_agent"],
        locale=row["locale"], timezone=row["timezone"], viewport=row["viewport"],
    )


def _pid_alive(pid: int) -> bool:
    """True khi tiến trình còn chạy. Không kết luận được thì coi như còn sống.

    Thà từ chối mở nhầm (người dùng thấy lỗi rõ ràng) còn hơn mở đè lên một
    user_data_dir đang được dùng — Chromium sẽ hỏng profile.
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        SYNCHRONIZE = 0x00100000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE | 0x0400, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return True
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def ensure_profile(name: str, profiles_dir: Path, *, headless: bool = True,
                   max_tabs: int = 4, make_default: bool = False) -> Profile | None:
    """Lấy profile theo tên, tạo cùng thư mục nếu chưa có. None khi kho chưa mở."""
    if not valid_name(name):
        raise ValueError(f"tên profile không hợp lệ: {name!r} (chỉ [a-z0-9-])")
    db = store.default()
    if db is None:
        return None
    conn = db.connection()
    row = conn.execute("SELECT * FROM profile WHERE name = ?", (name,)).fetchone()
    user_data_dir = Path(profiles_dir) / name
    if row is not None and row["user_data_dir"]:
        user_data_dir = Path(row["user_data_dir"])
    user_data_dir.mkdir(parents=True, exist_ok=True)

    with conn:
        if row is None:
            conn.execute(
                "INSERT INTO profile(name, user_data_dir, headless, max_tabs, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (name, str(user_data_dir), int(headless), max_tabs, store.now_ms()),
            )
        elif not row["user_data_dir"]:
            # Hàng do importer tạo từ file .accounts: chưa từng mở nên chưa có
            # thư mục thật. Cấp thư mục ngay lần mở đầu tiên.
            conn.execute("UPDATE profile SET user_data_dir = ? WHERE id = ?",
                         (str(user_data_dir), row["id"]))
        if make_default:
            conn.execute("UPDATE profile SET is_default = 0 WHERE is_default = 1 AND name != ?",
                         (name,))
            conn.execute("UPDATE profile SET is_default = 1 WHERE name = ?", (name,))
    return get_profile(name)


def get_profile(name: str) -> Profile | None:
    db = store.default()
    if db is None:
        return None
    rows = db.query("SELECT * FROM profile WHERE name = ?", (name,))
    return _row_to_profile(rows[0]) if rows else None


def list_profiles() -> list[dict]:
    db = store.default()
    if db is None:
        return []
    rows = db.query(
        "SELECT p.*, "
        " (SELECT COUNT(*) FROM account a WHERE a.profile_id = p.id AND a.disabled = 0) AS domains "
        "FROM profile p ORDER BY p.is_default DESC, p.name")
    out = []
    for row in rows:
        item = dict(row)
        item["locked"] = bool(row["lock_pid"]) and _pid_alive(int(row["lock_pid"]))
        # Panel Profile hiện thẳng danh sách domain đã đăng nhập trong mỗi
        # profile — đó là thứ làm "một profile nhiều domain" nhìn thấy được.
        item["accounts"] = accounts_of(int(row["id"]))
        out.append(item)
    return out


def acquire_lock(profile: Profile) -> None:
    """Giành quyền mở user_data_dir. Ném ProfileLocked nếu tiến trình khác giữ.

    Một user_data_dir chỉ được MỘT tiến trình Chromium mở. Không kiểm thì
    Chromium fail với thông báo khó hiểu, hoặc tệ hơn là làm hỏng profile.
    """
    db = store.default()
    if db is None:
        return
    conn = db.connection()
    row = conn.execute("SELECT lock_pid FROM profile WHERE id = ?", (profile.id,)).fetchone()
    holder = row["lock_pid"] if row else None
    mine = os.getpid()
    if holder and int(holder) != mine and _pid_alive(int(holder)):
        raise ProfileLocked(
            f"profile '{profile.name}' đang được tiến trình {holder} mở. "
            "Tắt tiến trình đó rồi thử lại.")
    with conn:
        conn.execute("UPDATE profile SET lock_pid = ?, lock_at = ? WHERE id = ?",
                     (mine, store.now_ms(), profile.id))


def release_lock(profile_id: int) -> None:
    db = store.default()
    if db is None:
        return
    # Chỉ nhả khoá của chính mình: tránh xoá khoá tiến trình khác vừa giành được.
    db.submit("UPDATE profile SET lock_pid = NULL, lock_at = NULL "
              "WHERE id = ? AND lock_pid = ?", (profile_id, os.getpid()))


def touch(profile_id: int) -> None:
    db = store.default()
    if db is None:
        return
    db.submit("UPDATE profile SET last_used_at = ? WHERE id = ?",
              (store.now_ms(), profile_id))


def pending_seeds(profile_id: int) -> list[tuple[int, Path]]:
    """[(account_id, storage_state_path)] chưa seed vào profile này.

    Chỉ trả về file còn tồn tại thật; hàng trỏ vào file đã bị xoá được coi như
    đã seed xong để không thử lại mãi.
    """
    db = store.default()
    if db is None:
        return []
    rows = db.query(
        "SELECT id, storage_state_path FROM account "
        "WHERE profile_id = ? AND storage_state_path IS NOT NULL AND storage_state_path != ''",
        (profile_id,))
    out = []
    for row in rows:
        path = Path(row["storage_state_path"])
        if path.is_file():
            out.append((int(row["id"]), path))
        else:
            clear_seed(int(row["id"]))
    return out


def clear_seed(account_id: int) -> None:
    """Đánh dấu đã seed xong: từ đây profile tự đứng, file JSON chỉ còn là backup."""
    db = store.default()
    if db is None:
        return
    db.submit("UPDATE account SET storage_state_path = NULL WHERE id = ?", (account_id,))


def profile_for_recipe(slug: str, default_name: str = DEFAULT_PROFILE) -> str:
    """Tên profile mà một recipe nên chạy trong.

    Ưu tiên profile được ghim ở `recipe.profile_id`; kế đến profile của account
    đầu tiên trên domain của recipe (đó là nơi đã có đăng nhập); cuối cùng là
    profile mặc định.
    """
    db = store.default()
    if db is None:
        return default_name
    rows = db.query(
        "SELECT p.name FROM recipe r JOIN profile p ON p.id = r.profile_id WHERE r.slug = ?",
        (slug,))
    if rows:
        return rows[0]["name"]
    rows = db.query(
        "SELECT p.name FROM recipe r "
        " JOIN account a ON a.domain_id = r.domain_id AND a.disabled = 0 "
        " JOIN profile p ON p.id = a.profile_id "
        "WHERE r.slug = ? ORDER BY a.id LIMIT 1", (slug,))
    if rows:
        return rows[0]["name"]
    rows = db.query("SELECT name FROM profile WHERE is_default = 1 LIMIT 1")
    return rows[0]["name"] if rows else default_name


# ----------------------------------------------------- CRUD cho trang Profile

# Cột người dùng được sửa từ UI. `name` và `user_data_dir` không nằm ở đây: đổi
# tên profile là đổi thư mục Chromium đang giữ toàn bộ đăng nhập, không phải
# thao tác một dropdown nên làm.
EDITABLE = ("scrapling_mode", "headless", "max_tabs", "proxy", "user_agent",
            "locale", "timezone", "viewport", "notes")


class ProfileInUse(RuntimeError):
    """Còn recipe đang dựa vào profile này — xoá là mất đăng nhập đang chạy."""


def get_by_id(profile_id: int) -> dict | None:
    db = store.default()
    if db is None:
        return None
    rows = db.query("SELECT * FROM profile WHERE id = ?", (int(profile_id),))
    return dict(rows[0]) if rows else None


def find(ident: str) -> dict | None:
    """Tra profile theo id (chuỗi số) hoặc theo tên — UI dùng cả hai."""
    ident = str(ident).strip()
    if ident.isdigit():
        return get_by_id(int(ident))
    db = store.default()
    if db is None:
        return None
    rows = db.query("SELECT * FROM profile WHERE name = ?", (ident,))
    return dict(rows[0]) if rows else None


def accounts_of(profile_id: int) -> list[dict]:
    db = store.default()
    if db is None:
        return []
    rows = db.query(
        "SELECT a.id, a.label, a.status, a.disabled, a.cookie_expires_at, d.host FROM account a "
        " JOIN domain d ON d.id = a.domain_id "
        "WHERE a.profile_id = ? ORDER BY d.host, a.label", (int(profile_id),))
    return [dict(row) for row in rows]


def blockers(profile_id: int) -> list[str]:
    """Recipe THẬT SỰ hỏng nếu xoá profile này. Đúng hai trường hợp:

    * recipe ghim thẳng `profile_id` — mất profile là mất chỗ chạy;
    * profile này giữ account CUỐI CÙNG còn bật của domain mà recipe dùng.

    Domain còn account ở profile khác thì recipe vẫn xoay vòng qua chúng và chạy
    bình thường, nên không được chặn. Trước đây chỉ cần "chung domain" là chặn,
    làm người dùng không xoá nổi profile thừa — một máy hay có 2-3 profile cùng
    đăng nhập một site, tình huống mà multi-account sinh ra để phục vụ.
    """
    db = store.default()
    if db is None:
        return []
    rows = db.query(
        "SELECT DISTINCT r.slug FROM recipe r WHERE r.profile_id = ? "
        "UNION "
        "SELECT DISTINCT r.slug FROM recipe r "
        " JOIN account a ON a.domain_id = r.domain_id "
        "WHERE a.profile_id = ? AND a.disabled = 0 "
        # Không còn account nào khác phục vụ domain đó: account rời (profile_id
        # NULL, seed từ storage_state) cũng tính là "khác".
        "  AND NOT EXISTS (SELECT 1 FROM account o WHERE o.domain_id = r.domain_id "
        "                    AND o.disabled = 0 "
        "                    AND (o.profile_id IS NULL OR o.profile_id <> ?))",
        (int(profile_id), int(profile_id), int(profile_id)))
    return sorted(row["slug"] for row in rows)


def _clean(values: dict) -> dict:
    """Lọc và ép kiểu các cột sửa được. Ném ValueError khi giá trị vô lý."""
    out: dict = {}
    for key in EDITABLE:
        if key not in values or values[key] is None:
            continue
        value = values[key]
        if key == "headless":
            out[key] = 1 if value in (True, 1, "1", "true", "True") else 0
        elif key == "max_tabs":
            tabs = int(value)
            if not 1 <= tabs <= 32:
                raise ValueError("max_tabs phải từ 1 đến 32")
            out[key] = tabs
        elif key == "scrapling_mode":
            mode = str(value).strip().lower()
            if mode not in MODES:
                raise ValueError(f"scrapling_mode phải là {', '.join(MODES)}")
            out[key] = mode
        elif key == "viewport":
            viewport = str(value).strip().lower()
            if not re.fullmatch(r"\d{3,5}x\d{3,5}", viewport):
                raise ValueError("viewport phải dạng 1280x800")
            out[key] = viewport
        elif key in ("proxy", "user_agent", "timezone"):
            text = str(value).strip()
            out[key] = text or None
        else:
            out[key] = str(value).strip()
    return out


def create(name: str, profiles_dir: Path, values: dict | None = None) -> dict:
    """Tạo profile mới + thư mục user_data_dir. Ném ValueError khi trùng tên."""
    if not valid_name(name):
        raise ValueError("tên profile chỉ gồm chữ thường, số và dấu -")
    db = store.default()
    if db is None:
        raise RuntimeError("kho dữ liệu chưa mở")
    conn = db.connection()
    if conn.execute("SELECT 1 FROM profile WHERE name = ?", (name,)).fetchone():
        raise ValueError(f"profile '{name}' đã tồn tại")
    clean = _clean(values or {})
    user_data_dir = Path(profiles_dir) / name
    user_data_dir.mkdir(parents=True, exist_ok=True)
    columns = ["name", "user_data_dir", "created_at", *clean]
    placeholders = ", ".join("?" * len(columns))
    with conn:
        conn.execute(
            f"INSERT INTO profile({', '.join(columns)}) VALUES ({placeholders})",
            (name, str(user_data_dir), store.now_ms(), *clean.values()))
        # Profile đầu tiên phải là mặc định, nếu không router không biết chạy ở đâu.
        conn.execute("UPDATE profile SET is_default = 1 WHERE name = ? AND NOT EXISTS"
                     " (SELECT 1 FROM profile WHERE is_default = 1)", (name,))
    return find(name)


# Thư mục user_data_dir to gấp nhiều lần phần thực sự giữ đăng nhập: cache HTTP,
# code cache của V8, shader GPU — Chromium tự dựng lại nên copy làm gì cho chậm.
# Nhóm Singleton*/lockfile thì BẮT BUỘC phải bỏ: mang sang bản sao là Chromium
# tưởng còn tiến trình khác đang giữ profile và từ chối mở.
_CLONE_SKIP_DIRS = frozenset({
    "Cache", "Code Cache", "GPUCache", "GrShaderCache", "ShaderCache",
    "DawnCache", "DawnGraphiteCache", "DawnWebGPUCache", "Crashpad",
    "component_crx_cache", "optimization_guide_model_store",
})
_CLONE_SKIP_FILES = frozenset({
    "SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile",
})


def _copy_user_data_dir(source: Path, target: Path) -> None:
    """Copy thư mục Chromium, bỏ cache và file khoá. Dọn sạch nếu copy dở dang."""
    import shutil

    def ignore(_directory: str, names: list[str]) -> set[str]:
        return {name for name in names
                if name in _CLONE_SKIP_DIRS or name in _CLONE_SKIP_FILES}

    try:
        shutil.copytree(source, target, ignore=ignore, dirs_exist_ok=True,
                        ignore_dangling_symlinks=True)
    except Exception:
        # Nửa vời còn tệ hơn không có: hàng DB sẽ trỏ vào một profile hỏng mà
        # nhìn từ UI không phân biệt được với profile lành.
        shutil.rmtree(target, ignore_errors=True)
        raise


def clone(source_id: int, name: str, profiles_dir: Path,
          values: dict | None = None) -> dict | None:
    """Nhân bản profile: copy cả user_data_dir lẫn account đã khai báo.

    Đây là cách "dùng lại đăng nhập" mà không đụng vào bản gốc — ví dụ muốn thử
    chế độ `stealthy` trên một profile `dynamic` đang chạy tốt. (Đổi thẳng
    `scrapling_mode` bằng PATCH cũng giữ nguyên đăng nhập vì cùng một `user_data_dir`;
    clone chỉ cần khi muốn giữ lại đường lui.)

    `values` ghi đè các cột sửa được; cột nào không nói thì thừa kế từ nguồn.
    Bản sao không bao giờ là default và không mang theo khoá pid.
    """
    if not valid_name(name):
        raise ValueError("tên profile chỉ gồm chữ thường, số và dấu -")
    db = store.default()
    if db is None:
        raise RuntimeError("kho dữ liệu chưa mở")
    source = get_by_id(source_id)
    if source is None:
        return None
    conn = db.connection()
    if conn.execute("SELECT 1 FROM profile WHERE name = ?", (name,)).fetchone():
        raise ValueError(f"profile '{name}' đã tồn tại")
    # Chromium ghi SQLite (Cookies, Local Storage) theo kiểu WAL: copy trong lúc
    # nó đang chạy ra một bản sao mất cookie hoặc hỏng hẳn.
    if source["lock_pid"] and _pid_alive(int(source["lock_pid"])):
        raise ProfileLocked(
            f"profile '{source['name']}' đang mở ở tiến trình {source['lock_pid']}. "
            "Đóng nó rồi nhân bản lại.")

    target_dir = Path(profiles_dir) / name
    if target_dir.exists() and any(target_dir.iterdir()):
        raise ValueError(f"thư mục '{target_dir}' đã có dữ liệu — chọn tên khác")
    source_dir = Path(source["user_data_dir"]) if source["user_data_dir"] else None
    if source_dir is not None and source_dir.is_dir():
        _copy_user_data_dir(source_dir, target_dir)
    else:
        # Nguồn chưa mở lần nào (hàng do importer tạo): không có gì để copy,
        # bản sao vẫn hợp lệ và sẽ tự seed từ storage_state như nguồn.
        target_dir.mkdir(parents=True, exist_ok=True)

    inherited = {key: source[key] for key in EDITABLE}
    inherited.update(_clean(values or {}))
    columns = ["name", "user_data_dir", "created_at", *inherited]
    placeholders = ", ".join("?" * len(columns))
    with conn:
        cursor = conn.execute(
            f"INSERT INTO profile({', '.join(columns)}) VALUES ({placeholders})",
            (name, str(target_dir), store.now_ms(), *inherited.values()))
        new_id = int(cursor.lastrowid)
        # Account đi kèm, nếu không thì router không biết bản sao phục vụ domain
        # nào và mọi đăng nhập vừa copy thành vô hình. `used_*` không copy: đó là
        # lịch sử dùng của bản gốc, quota của bản sao bắt đầu lại từ 0.
        conn.execute(
            "INSERT INTO account(profile_id, domain_id, label, display_name, plan, "
            "                    status, storage_state_path, quota, cookie_expires_at, "
            "                    disabled, created_at) "
            "SELECT ?, domain_id, label, display_name, plan, status, storage_state_path, "
            "       quota, cookie_expires_at, disabled, ? "
            "  FROM account WHERE profile_id = ?",
            (new_id, store.now_ms(), int(source["id"])))
    return get_by_id(new_id)


# ------------------------------------------- mang profile sang máy khác
#
# Copy nguyên `user_data_dir` sang máy khác KHÔNG mang theo đăng nhập: Chromium
# mã hoá cookie bằng khoá gắn với tài khoản hệ điều hành (DPAPI trên Windows,
# Keychain trên macOS), sang máy khác là không giải mã được. Vì vậy gói xuất
# dùng `storage_state` do chính browser đọc ra (cookie đã giải mã + localStorage
# + IndexedDB) — chạy được trên mọi máy, mọi hệ điều hành, và nhẹ hơn nhiều.

BUNDLE_FORMAT = "chat2api-profile"
BUNDLE_VERSION = 1
# State của gói nhập nằm chờ ngay trong user_data_dir; lần mở đầu tiên pool đổ
# nó vào browser rồi xoá (xem `BrowserPool._seed_profile`).
SEED_FILENAME = "chat2api-import-state.json"
_ACCOUNT_FIELDS = ("label", "display_name", "plan", "status", "quota",
                   "cookie_expires_at", "disabled")


def import_seed_path(user_data_dir: str | Path) -> Path:
    return Path(user_data_dir) / SEED_FILENAME


def export_bundle(profile_id: int) -> dict | None:
    """Gói mô tả profile + account, chưa có `storage_state` (người gọi tự điền).

    Không mang theo `is_default`, khoá pid hay bộ đếm `used_*`: đó là trạng thái
    của máy nguồn, máy đích bắt đầu lại từ đầu.
    """
    row = get_by_id(profile_id)
    if row is None:
        return None
    rows = store.default().query(
        f"SELECT d.host, {', '.join('a.' + f for f in _ACCOUNT_FIELDS)} FROM account a "
        " JOIN domain d ON d.id = a.domain_id "
        "WHERE a.profile_id = ? ORDER BY d.host, a.label", (int(profile_id),))
    return {
        "format": BUNDLE_FORMAT,
        "version": BUNDLE_VERSION,
        "exported_at": store.now_ms(),
        "profile": {"name": row["name"], **{key: row[key] for key in EDITABLE}},
        "accounts": [dict(item) for item in rows],
        "storage_state": None,
    }


def unseeded_state(profile_id: int) -> dict:
    """State còn nằm trên đĩa, chưa đổ vào browser, gộp lại thành một.

    Đường lui của export khi profile không mở được browser (chế độ `fetcher`):
    thứ duy nhất nó có là các file storage_state chờ seed.
    """
    import json

    row = get_by_id(profile_id)
    paths = [path for _, path in pending_seeds(profile_id)]
    if row is not None and row["user_data_dir"]:
        paths.append(import_seed_path(row["user_data_dir"]))
    cookies: list = []
    origins: list = []
    for path in paths:
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        cookies.extend(state.get("cookies") or [])
        origins.extend(state.get("origins") or [])
    return {"cookies": cookies, "origins": origins}


def import_bundle(bundle: dict, profiles_dir: Path, name: str | None = None) -> dict:
    """Dựng lại profile từ gói của `export_bundle`. Ném ValueError khi gói hỏng.

    `name` đổi tên profile ở máy đích (mặc định giữ tên gốc). Đăng nhập chưa vào
    browser ngay: state được ghi cạnh profile và đổ vào ở lần mở đầu tiên.
    """
    import json
    import shutil

    from . import accounts as accounts_mod

    if not isinstance(bundle, dict) or bundle.get("format") != BUNDLE_FORMAT:
        raise ValueError("đây không phải gói profile của chat2api")
    try:
        version = int(bundle.get("version") or 0)
    except (TypeError, ValueError):
        version = 0
    if not 1 <= version <= BUNDLE_VERSION:
        raise ValueError(f"gói profile phiên bản {bundle.get('version')!r} — "
                         "cập nhật chat2api ở máy này rồi nhập lại")
    source = bundle.get("profile") if isinstance(bundle.get("profile"), dict) else {}
    name = (name or source.get("name") or "").strip().lower()
    if not valid_name(name):
        raise ValueError("tên profile chỉ gồm chữ thường, số và dấu -")
    db = store.default()
    if db is None:
        raise RuntimeError("kho dữ liệu chưa mở")
    conn = db.connection()
    if conn.execute("SELECT 1 FROM profile WHERE name = ?", (name,)).fetchone():
        raise ValueError(f"profile '{name}' đã tồn tại — đặt tên khác cho bản nhập")
    target_dir = Path(profiles_dir) / name
    if target_dir.exists() and any(target_dir.iterdir()):
        raise ValueError(f"thư mục '{target_dir}' đã có dữ liệu — chọn tên khác")
    clean = _clean(source)

    state = bundle.get("storage_state") if isinstance(bundle.get("storage_state"), dict) else {}
    cookies = state.get("cookies") or []
    has_state = bool(cookies or state.get("origins"))
    target_dir.mkdir(parents=True, exist_ok=True)
    try:
        if has_state:
            import_seed_path(target_dir).write_text(
                json.dumps(state, ensure_ascii=False), encoding="utf-8")
        columns = ["name", "user_data_dir", "created_at", *clean]
        placeholders = ", ".join("?" * len(columns))
        now = store.now_ms()
        imported = 0
        with conn:
            cursor = conn.execute(
                f"INSERT INTO profile({', '.join(columns)}) VALUES ({placeholders})",
                (name, str(target_dir), now, *clean.values()))
            new_id = int(cursor.lastrowid)
            conn.execute("UPDATE profile SET is_default = 1 WHERE id = ? AND NOT EXISTS"
                         " (SELECT 1 FROM profile WHERE is_default = 1)", (new_id,))
            for item in bundle.get("accounts") or []:
                if not isinstance(item, dict):
                    continue
                host = str(item.get("host") or "").strip().lower()
                label = str(item.get("label") or "").strip()
                # Gói là file người dùng đưa vào: hàng hỏng thì bỏ, không để
                # một account lạ chặn cả lượt nhập.
                if not (accounts_mod.valid_domain(host) and accounts_mod.valid_name(label)):
                    continue
                conn.execute("INSERT OR IGNORE INTO domain(host, created_at) VALUES (?, ?)",
                             (host, now))
                domain_id = conn.execute("SELECT id FROM domain WHERE host = ?",
                                         (host,)).fetchone()["id"]
                conn.execute(
                    "INSERT OR IGNORE INTO account(profile_id, domain_id, label, display_name, "
                    "  plan, status, quota, cookie_expires_at, disabled, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (new_id, domain_id, label, str(item.get("display_name") or ""),
                     str(item.get("plan") or ""), str(item.get("status") or "unknown"),
                     int(item.get("quota") or 0), item.get("cookie_expires_at"),
                     1 if item.get("disabled") else 0, now))
                imported += 1
    except Exception:
        shutil.rmtree(target_dir, ignore_errors=True)
        raise
    row = get_by_id(new_id)
    row["imported"] = {"accounts": imported, "cookies": len(cookies),
                       "origins": len(state.get("origins") or [])}
    return row


def update(profile_id: int, values: dict) -> dict | None:
    row = get_by_id(profile_id)
    if row is None:
        return None
    clean = _clean(values)
    db = store.default()
    conn = db.connection()
    with conn:
        if clean:
            assignments = ", ".join(f"{key} = ?" for key in clean)
            conn.execute(f"UPDATE profile SET {assignments} WHERE id = ?",
                         (*clean.values(), int(profile_id)))
        if values.get("is_default"):
            conn.execute("UPDATE profile SET is_default = 0 WHERE is_default = 1")
            conn.execute("UPDATE profile SET is_default = 1 WHERE id = ?", (int(profile_id),))
    return get_by_id(profile_id)


def delete(profile_id: int, *, remove_dir: bool = False) -> bool:
    """Xoá profile (account của nó cascade theo). Ném ProfileInUse khi còn recipe dùng."""
    row = get_by_id(profile_id)
    if row is None:
        return False
    used = blockers(profile_id)
    if used:
        raise ProfileInUse(
            f"xoá profile '{row['name']}' sẽ làm hỏng recipe: {', '.join(used)} "
            "(recipe ghim profile này, hoặc đây là account cuối cùng của domain nó dùng)")
    if row["lock_pid"] and _pid_alive(int(row["lock_pid"])):
        raise ProfileLocked(
            f"profile '{row['name']}' đang mở ở tiến trình {row['lock_pid']}. Đóng nó trước.")
    db = store.default()
    conn = db.connection()
    with conn:
        conn.execute("DELETE FROM profile WHERE id = ?", (int(profile_id),))
    if remove_dir and row["user_data_dir"]:
        import shutil

        shutil.rmtree(row["user_data_dir"], ignore_errors=True)
    return True


def add_account(profile_id: int, host: str, label: str) -> dict | None:
    """Khai báo 'profile này đã đăng nhập host kia' — tạo domain nếu chưa có.

    Đây là đường của nút "thêm luôn" sau khi /detect thấy profile còn đăng nhập
    một domain chưa khai báo: không mở browser lại, chỉ ghi nhận quan hệ.
    """
    db = store.default()
    if db is None:
        return None
    conn = db.connection()
    now = store.now_ms()
    with conn:
        conn.execute("INSERT OR IGNORE INTO domain(host, created_at) VALUES (?, ?)", (host, now))
        domain_id = conn.execute("SELECT id FROM domain WHERE host = ?", (host,)).fetchone()["id"]
        conn.execute(
            "INSERT INTO account(profile_id, domain_id, label, created_at) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(profile_id, domain_id, label) DO UPDATE SET disabled = 0",
            (int(profile_id), domain_id, label, now))
        row = conn.execute(
            "SELECT a.id, a.label, d.host FROM account a JOIN domain d ON d.id = a.domain_id"
            " WHERE a.profile_id = ? AND a.domain_id = ? AND a.label = ?",
            (int(profile_id), domain_id, label)).fetchone()
    return dict(row) if row else None


def add_account_with_state(profile_id: int, host: str, label: str,
                           storage_state_path: str) -> dict | None:
    """Như `add_account`, nhưng kèm sẵn `storage_state_path` để lần mở đầu
    profile tự seed cookie từ đó (§3.4). Dùng khi tích hợp mới lưu login thẳng
    vào profile người dùng đã chọn, thay vì để nó trôi vào recipe rồi tới lúc
    restart mới bị `importer` gom vào một profile tự sinh.
    """
    db = store.default()
    if db is None:
        return None
    conn = db.connection()
    now = store.now_ms()
    expires_ms = state_file_expiry_ms(storage_state_path, host)
    with conn:
        conn.execute("INSERT OR IGNORE INTO domain(host, created_at) VALUES (?, ?)", (host, now))
        domain_id = conn.execute("SELECT id FROM domain WHERE host = ?", (host,)).fetchone()["id"]
        # Hạn tính lại mỗi lần lưu: state mới thay state cũ thì ngày cũ không còn
        # đúng, và state toàn cookie opaque thì phải XOÁ ngày chứ không giữ lại.
        conn.execute(
            "INSERT INTO account(profile_id, domain_id, label, storage_state_path,"
            "  cookie_expires_at, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(profile_id, domain_id, label)"
            " DO UPDATE SET storage_state_path = excluded.storage_state_path,"
            "  cookie_expires_at = excluded.cookie_expires_at, disabled = 0",
            (int(profile_id), domain_id, label, storage_state_path, expires_ms, now))
        row = conn.execute(
            "SELECT a.id, a.label, d.host FROM account a JOIN domain d ON d.id = a.domain_id"
            " WHERE a.profile_id = ? AND a.domain_id = ? AND a.label = ?",
            (int(profile_id), domain_id, label)).fetchone()
    return dict(row) if row else None


def state_file_expiry_ms(path, host: str = "") -> int | None:
    """Hạn phiên (epoch ms) đoán từ file storage_state; None khi không rõ."""
    import json

    from .providers.web_cookie import storage_state_expiry

    try:
        state = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    exp = storage_state_expiry(state if isinstance(state, dict) else {}, host)
    return int(exp * 1000) if exp is not None else None


def import_cookie_account(profile_id: int, host: str, label: str, cookie: str,
                          recipes_dir: Path, cookie_name: str = "",
                          local_storage: dict | None = None) -> dict | None:
    """Account từ cookie người dùng dán: ghi storage_state rồi gắn vào profile.

    Profile tự seed cookie từ file này ở lần mở kế tiếp (như login qua cửa sổ).
    Ném ValueError khi cookie rỗng/hỏng.
    """
    import json

    from . import accounts as accounts_mod
    from .providers.web_cookie import header_to_storage_state, normalize_session_cookie

    header = normalize_session_cookie(cookie, cookie_name)
    if not header and not local_storage:
        raise ValueError("cookie rỗng")
    if header and "=" not in header:
        raise ValueError("cookie là giá trị trần — điền cookie_name hoặc dán cả Cookie header")
    state = header_to_storage_state(header, host, local_storage)
    if not state["cookies"] and not state["origins"]:
        raise ValueError("không đọc được cookie nào")
    target = accounts_mod.account_path(Path(recipes_dir), host, label)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    item = add_account_with_state(profile_id, host, label, str(target))
    if item is not None:
        item["cookie_expires_at"] = state_file_expiry_ms(target, host)
        item["cookies"] = len(state["cookies"])
    return item


def account_blockers(account_id: int) -> list[str]:
    db = store.default()
    if db is None:
        return []
    rows = db.query("SELECT domain_id FROM account WHERE id = ?", (int(account_id),))
    if not rows:
        return []
    domain_id = rows[0]["domain_id"]
    others = db.query(
        "SELECT COUNT(*) AS n FROM account WHERE domain_id = ? AND disabled = 0 AND id <> ?",
        (domain_id, int(account_id)))
    if others and int(others[0]["n"]) > 0:
        return []
    recs = db.query("SELECT slug FROM recipe WHERE domain_id = ?", (domain_id,))
    return sorted(row["slug"] for row in recs)


def remove_account(account_id: int) -> bool:
    db = store.default()
    if db is None:
        return False
    conn = db.connection()
    row = conn.execute("SELECT id FROM account WHERE id = ?", (int(account_id),)).fetchone()
    if row is None:
        return False
    with conn:
        conn.execute("DELETE FROM account WHERE id = ?", (int(account_id),))
    return True


def domain_recipes(host: str) -> list[str]:
    """Recipe trong DB trỏ vào domain, kể cả recipe đang lỗi nên router chưa nạp."""
    db = store.default()
    if db is None:
        return []
    rows = db.query(
        "SELECT r.slug FROM recipe r JOIN domain d ON d.id = r.domain_id WHERE d.host = ?",
        (host,))
    return sorted(row["slug"] for row in rows)


def delete_domain(host: str) -> bool:
    """Xoá hàng domain cùng mọi account của nó. False khi DB không có domain này."""
    db = store.default()
    if db is None:
        return False
    conn = db.connection()
    with conn:
        # Xoá account tường minh để không phụ thuộc vào cascade của kết nối.
        conn.execute(
            "DELETE FROM account WHERE domain_id IN (SELECT id FROM domain WHERE host = ?)",
            (host,))
        cursor = conn.execute("DELETE FROM domain WHERE host = ?", (host,))
    return cursor.rowcount > 0


def known_hosts() -> list[str]:
    """Mọi domain DB từng thấy — nguồn cho dropdown gợi ý ở dialog thêm account."""
    db = store.default()
    if db is None:
        return []
    return [row["host"] for row in db.query("SELECT host FROM domain ORDER BY host")]


def domain_login_urls() -> dict[str, str]:
    """{host: login_url} cho các domain đã lưu URL trang đăng nhập tùy chỉnh."""
    db = store.default()
    if db is None:
        return {}
    rows = db.query("SELECT host, login_url FROM domain")
    return {row["host"]: (row["login_url"] or "") for row in rows}


def get_domain(host: str) -> dict | None:
    db = store.default()
    if db is None:
        return None
    host = (host or "").strip().lower()
    rows = db.query("SELECT id, host, title, login_url FROM domain WHERE host = ?", (host,))
    return dict(rows[0]) if rows else None


def ensure_domain(host: str) -> dict | None:
    """Đảm bảo có hàng domain cho host, trả về thông tin domain."""
    from . import accounts as accounts_mod

    host = (host or "").strip().lower()
    if not accounts_mod.valid_domain(host):
        raise ValueError("Domain không hợp lệ")
    db = store.default()
    if db is None:
        return None
    conn = db.connection()
    now = store.now_ms()
    with conn:
        conn.execute("INSERT OR IGNORE INTO domain(host, created_at) VALUES (?, ?)", (host, now))
    return get_domain(host)


def set_domain_login_url(host: str, login_url: str | None) -> dict | None:
    """Lưu URL trang đăng nhập tùy chỉnh cho domain (dùng khi đăng nhập Google/site)."""
    from . import accounts as accounts_mod

    host = (host or "").strip().lower()
    if not accounts_mod.valid_domain(host):
        raise ValueError("Domain không hợp lệ")
    raw = (login_url or "").strip()
    if raw and not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    if raw:
        if accounts_mod.domain_of(raw) != host:
            raise ValueError("URL đăng nhập phải thuộc cùng domain")
    db = store.default()
    if db is None:
        raise RuntimeError("kho dữ liệu chưa mở")
    ensure_domain(host)
    conn = db.connection()
    with conn:
        conn.execute("UPDATE domain SET login_url = ? WHERE host = ?", (raw, host))
    return get_domain(host)
