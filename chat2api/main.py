import asyncio
import base64
import binascii
import json
import re
import sys
import time
import uuid
from contextlib import asynccontextmanager
from urllib.parse import unquote_to_bytes

from fastapi import Depends, FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse

from . import (account_limits, accounts, apikeys, applog, attachments, auth, errors, flows,  # noqa: F401  (import auth để đăng ký dependency)
               profiles, sessions, settings, store, tailscale)
from .browserpool import BrowserModeError, normalize_mode
from .config import Config
from .errors import OpenAIError
from .automation.account_errors import AccountLimitExceeded, TrialLimitExceeded
from .router import ModelNotFound, Router
from .schemas import (ChatRequest, ComboCreateRequest, ComboUpdateRequest, DomainUpdateRequest,
                       ImageGenerateRequest)


def _sse(cid: str, model: str, delta: str) -> str:
    chunk = {
        "id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": {"content": delta}, "finish_reason": None}],
    }
    return "data: " + json.dumps(chunk) + "\n\n"


def _sse_error(e: OpenAIError) -> str:
    # Lỗi nổ ra GIỮA stream (sau khi headers 200 đã gửi) không thể đổi status
    # được nữa — nếu chỉ raise, Starlette cắt kết nối và client chỉ thấy
    # "network error" mù mờ. Gửi payload lỗi chuẩn OpenAI qua SSE để client
    # hiển thị đúng thông điệp (timeout, hết lượt dùng thử, upstream fail...).
    return "data: " + json.dumps(
        {"error": {"message": e.message, "type": e.typ, "code": e.code}}) + "\n\n"


def _image_mime(data: bytes, declared: str = "") -> str:
    declared = (declared or "").split(";")[0].strip().lower()
    if declared.startswith("image/"):
        return declared
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return declared or "image/png"


def _image_extension(mime: str) -> str:
    return {"image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}.get(mime, ".png")


async def _image_bytes(item: dict) -> tuple[bytes, str]:
    """Bytes + mime của một item ảnh, dù site trả b64, data URL hay http URL.

    ChatGPT trả blob URL chỉ sống trong browser; endpoint luôn xin b64 từ
    provider nên nhánh đó đã có sẵn base64. URL http còn lại (Qwen CDN) được tải
    về để lưu bền, tránh chữ ký hết hạn.
    """
    raw = item.get("b64_json")
    if raw:
        try:
            data = base64.b64decode(re.sub(r"\s+", "", str(raw)))
            return data, _image_mime(data, item.get("mime", ""))
        except (binascii.Error, ValueError):
            return b"", ""
    url = str(item.get("url") or "")
    if url.startswith("data:"):
        match = re.match(r"^data:([^;,]+)(;base64)?,(.*)$", url, re.DOTALL)
        if match:
            try:
                data = (base64.b64decode(match.group(3)) if match.group(2)
                        else unquote_to_bytes(match.group(3)))
                return data, _image_mime(data, match.group(1))
            except (binascii.Error, ValueError):
                return b"", ""
        return b"", ""
    if url.startswith(("http://", "https://")):
        try:
            import httpx
            async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
                response = await client.get(url)
                response.raise_for_status()
                data = response.content
                if data:
                    return data, _image_mime(data, response.headers.get("content-type", ""))
        except Exception:
            return b"", ""
    return b"", ""


def _target_headers(session_id: str, assignment) -> dict[str, str]:
    """Header nói thẳng request này chạy trên profile/account nào.

    Client đọc được ngay từ response đầu tiên, kể cả khi stream còn chưa có
    delta nào — nên "gửi tới đâu" không còn phải suy đoán từ log.
    """
    out = {"X-Chat2api-Session-Id": session_id}
    if assignment is None or assignment.account_id is None:
        return out
    out["X-Chat2api-Account-Id"] = str(assignment.account_id)
    out["X-Chat2api-Account-Label"] = assignment.account_label or ""
    out["X-Chat2api-Profile-Id"] = str(assignment.profile_id or "")
    out["X-Chat2api-Profile-Name"] = assignment.profile_name or ""
    out["X-Chat2api-Target"] = assignment.label
    if assignment.headed is not None:
        out["X-Chat2api-Headed"] = "true" if assignment.headed else "false"
    return out


def _reply_extras(provider, assignment, browser_recipe_cls) -> tuple[str | None, str | None]:
    """(HTML gốc, link hội thoại) của đúng request này.

    Đọc từ assignment chứ không từ `provider.last_response_html`: một provider
    phục vụ nhiều request song song, thuộc tính trên instance là của lượt nào
    ghi sau cùng chứ không phải của lượt đang kết thúc.
    """
    if assignment is not None:
        return assignment.html, assignment.conversation_url
    if isinstance(provider, browser_recipe_cls):
        return provider.last_response_html, None
    return None, None


def merge_recipe(base: dict, patch: dict) -> dict:
    """Ghép mảnh `patch` vào recipe `base`, giữ nguyên khóa ngoài patch.

    Biểu mẫu sửa recipe chỉ mô hình hóa được một phần recipe.yaml; những khóa
    nó không biết (`response.format`, `response.capture_html`, `login.accounts`,
    …) phải sống sót qua một lần Lưu. Quy ước:

    - mapping lồng nhau → merge đệ quy; rỗng sau khi merge → bỏ luôn khóa, để
      biểu mẫu xóa trắng cả cụm `timing` mà không để lại một mớ khóa `null`;
    - `None` → xóa hẳn khóa đó (biểu mẫu bỏ chọn `new_chat` chẳng hạn);
    - giá trị khác (kể cả list `models`) → thay thế nguyên khối.
    """
    out = dict(base)
    for key, value in patch.items():
        if value is None:
            out.pop(key, None)
        elif isinstance(value, dict):
            current = out.get(key)
            merged = merge_recipe(current if isinstance(current, dict) else {}, value)
            if merged:
                out[key] = merged
            else:
                out.pop(key, None)
        else:
            out[key] = value
    return out


def account_limit_error(slug: str, error: AccountLimitExceeded,
                          response: Response | None = None) -> OpenAIError:
    """Hết account vì limit (429). Không trả msg cảnh báo của site cho client."""
    retry = max(0, int(getattr(error, "retry_after", 0) or 0))
    if response is not None:
        try:
            response.headers["Retry-After"] = str(retry or 3600)
        except Exception:
            pass
    applog.log(f"limit: hết account phục vụ '{slug}' (thử lại sau {retry}s)", "warn")
    return OpenAIError(
        429, "account_limit_exceeded",
        f"Mọi account phục vụ '{slug}' đang tạm khóa, thử lại sau {retry}s.",
        "rate_limit")


def llm_upstream_error(error) -> OpenAIError:
    """Đổi `agents.llm.LlmError` (429 rate limit, 401 sai key, mạng chết…) thành
    lỗi đọc được cho client — không để nó nổi lên thành 500 kèm traceback."""
    status = getattr(error, "status", None)
    return OpenAIError(status if status == 429 else 502, "llm_error", str(error))


async def run_recipe_trial(cfg: Config, pool, recipe: dict, headed: bool,
                           flow: str = "text", prompt: str | None = None,
                           model_id: str | None = None) -> dict:
    """Chạy thử `recipe` mà KHÔNG ghi nó xuống đĩa, báo cáo từng bước.

    Dùng chung cho cả recipe tạo mới lẫn bản đang sửa: người dùng biết selector
    nào sai trước khi bấm lưu (form thủ công không có bước round-trip tự sửa
    như analyzer AI). Phần soi selector nằm ở `trial.run_trial`.

    `model_id` trống = model đầu tiên phục vụ flow (hành vi cũ); truyền vào để
    soi đúng đường bấm của một model cụ thể trong dropdown.
    """
    from .trial import run_trial

    return await run_trial(cfg, pool, recipe, headed, flow, prompt, model_id)


async def _remote_json(method: str, base_url: str, api_key: str, path: str) -> dict:
    """Gọi admin API của một chat2api ở máy khác (đường kéo profile qua mạng)."""
    import httpx

    base = base_url.strip().rstrip("/")
    if not base:
        raise OpenAIError(400, "invalid_remote", "Thiếu địa chỉ máy nguồn")
    if not base.startswith(("http://", "https://")):
        base = "http://" + base
    headers = {"Authorization": f"Bearer {api_key.strip()}"} if api_key.strip() else {}
    try:
        # Xuất profile phải mở browser ở máy nguồn nên chờ lâu hơn một request thường.
        async with httpx.AsyncClient(timeout=180) as client:
            response = await client.request(method, base + path, headers=headers)
    except httpx.HTTPError as error:
        raise OpenAIError(502, "remote_unreachable",
                          f"Không kết nối được máy nguồn {base}: {error or type(error).__name__}")
    try:
        data = response.json()
    except ValueError:
        data = None
    if response.status_code != 200 or not isinstance(data, dict):
        detail = ""
        if isinstance(data, dict) and isinstance(data.get("error"), dict):
            detail = str(data["error"].get("message") or "")
        raise OpenAIError(502, "remote_error",
                          f"Máy nguồn {base} trả lỗi {response.status_code}"
                          + (f": {detail}" if detail else ""))
    return data


def create_app(cfg: Config) -> FastAPI:
    from . import router as router_mod  # trigger LOADERS registration
    from .browserpool import BrowserPool
    from .login_sessions import LoginSessionManager
    from .store import importer

    pool = BrowserPool(cfg.scrapling_mode, cfg.pool_max_contexts,
                       max_profiles=cfg.pool_max_profiles)
    login_manager = LoginSessionManager(mode=cfg.scrapling_mode)
    router = Router(cfg.recipes_dir, pool)
    router.reload()
    from .google_auth import GoogleAuthService
    google = GoogleAuthService(pool, cfg)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        from . import jobs

        # Mở kho SQLite trước mọi thứ khác để dòng log đầu tiên cũng được lưu.
        # Đặt ở lifespan chứ không phải create_app: module này tạo `app` lúc
        # import, và import không được phép ghi ra đĩa của người dùng.
        try:
            version = store.connect(cfg.db_path).migrate()
        except Exception as error:
            # Kho hỏng chỉ mất phần ghi lịch sử — app vẫn phải chat được.
            print(f"[chat2api] không mở được kho {cfg.db_path}: {error}", file=sys.stderr)
            store.shutdown()
            version = None
        # Nạp sẵn tập api_key để request đầu tiên không phải xuống đĩa giữa
        # đường xác thực (auth.require_key chỉ tra dict sau bước này).
        active_keys = await asyncio.to_thread(apikeys.active)
        await pool.start()
        applog.log(f"Server khởi động (scrapling mode={cfg.scrapling_mode})")
        if active_keys:
            applog.log(f"auth: {len(active_keys)} api key đang hoạt động")
        elif cfg.api_keys:
            applog.log(f"auth: {len(cfg.api_keys)} key bootstrap từ CHAT2API_KEYS")
        else:
            applog.log("auth: chưa đặt api key nào, server đang mở", "warn")
        if version is not None:
            applog.log(f"store: {cfg.db_path} (schema v{version})")
        else:
            applog.log("store: không mở được kho, log chỉ nằm trong RAM", "warn")
        # Gom account kiểu cũ vào kho chung khi server thật sự chạy — không đặt
        # trong create_app vì module này tạo `app` lúc import, và import không
        # được phép ghi vào thư mục recipes của người dùng.
        migrated = accounts.migrate_legacy(cfg.recipes_dir)
        if migrated:
            applog.log(f"account: gom {len(migrated)} account vào kho chung: {', '.join(migrated)}")
        # Flows → recipes safe migration (1): dùng helpers sẵn có, giữ source, không đè.
        from .router import _has_branch_or_eval, _try_migrate_flows as _migrate_flows_safe
        flows_dir = cfg.data_dir / "flows"
        if flows_dir.exists():
            # Alias check: model ids thay đổi sẽ log concrete mapping, không im lặng bỏ.
            res = await asyncio.to_thread(_migrate_flows_safe, flows_dir, cfg.recipes_dir)
            if res.get("migrated"):
                applog.log(f"flows→recipes migrate: {', '.join(res['migrated'])}")
            if res.get("skipped_existing"):
                applog.log(f"flows→recipes skipped (đã có recipe): {', '.join(res['skipped_existing'])}")
            if res.get("unsupported"):
                # Branch/eval: chỉ legacy compat, báo explicit — không flatten im lặng.
                applog.log(f"flows legacy branch/eval giữ compat (FlowRunner): {', '.join(res['unsupported'])}", "warn")
            for err in res.get("errors") or []:
                applog.log(f"flows migrate lỗi: {err}", "error")
        # Mirror đĩa vào DB *sau* migrate_legacy (để account vừa gom cũng vào kho)
        # và *trước* reload cuối (để provider dựng lại đọc được state đã lưu, ví
        # dụ số lượt dùng thử ẩn danh đã tiêu).
        db = store.default()
        if db is not None:
            try:
                counts = await asyncio.to_thread(importer.import_all, db, cfg.recipes_dir)
                applog.log("store: import {recipes} recipe / {models} model / {accounts} account"
                           " ({versions} bản YAML mới)".format(**counts))
                if counts.get("openai_providers"):
                    applog.log(f"store: migrate {counts['openai_providers']} OpenAI provider"
                               " từ recipes/openai vào DB")
            except Exception as error:
                applog.log(f"store: import thất bại: {error}", "error")
            if cfg.browser_profile_mode == "profile":
                # Dựng profile mặc định ngay lúc khởi động để trang Profiles có
                # cái để hiện, thay vì chỉ xuất hiện sau request chat đầu tiên.
                try:
                    await asyncio.to_thread(
                        profiles.ensure_profile, profiles.DEFAULT_PROFILE, cfg.profiles_dir,
                        max_tabs=cfg.profile_max_tabs, make_default=True)
                    applog.log(f"profile: chế độ profile bật, thư mục {cfg.profiles_dir}")
                except Exception as error:
                    applog.log(f"profile: không dựng được profile mặc định: {error}", "error")
        router.reload()
        # Watchdog Google: kiểm tra phiên Google của các profile theo chu kỳ
        # GOOGLE_CHECK_INTERVAL_MIN và tự đăng nhập lại khi rớt.
        google.start(router)
        # Vòng dọn RAM: đóng Chromium headless rảnh quá POOL_IDLE_TIMEOUT (mỗi
        # tiến trình ~600–900 MB) và bỏ job cũ khỏi JOBS (DB vẫn giữ).
        async def housekeeping() -> None:
            idle = cfg.pool_idle_timeout
            interval = max(15.0, min(60.0, idle / 4)) if idle else 60.0
            while True:
                await asyncio.sleep(interval)
                try:
                    if idle:
                        closed = await pool.close_background(router, idle_seconds=idle)
                        if closed:
                            applog.log(f"pool: đóng {closed} Chromium rảnh quá {idle}s "
                                       "để trả RAM")
                    jobs.prune(cfg.job_retention)
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    applog.log(f"pool: vòng dọn RAM lỗi: {error}", "warn")

        reaper = asyncio.create_task(housekeeping())
        try:
            yield
        finally:
            applog.log("Server đang tắt")
            reaper.cancel()
            try:
                await reaper
            except asyncio.CancelledError:
                pass
            await google.stop()
            # Close login browsers first, then shutdown jobs; pool always last
            # (even when jobs.shutdown raises) so Chromium processes never leak.
            try:
                await login_manager.close_all()
                await jobs.shutdown(login_manager)
            finally:
                try:
                    await pool.aclose()
                finally:
                    # Cuối cùng: xả nốt hàng đợi ghi rồi đóng, để dòng log lúc
                    # tắt máy không rơi mất.
                    await asyncio.to_thread(store.shutdown)

    app = FastAPI(title="chat2api", lifespan=lifespan)
    # The browser playground is same-origin (this app serves its own HTML), but
    # the Tauri desktop app's frontend runs on a different origin than this API
    # port, making every request cross-origin. No cookies/credentials are used
    # (auth is a Bearer token), so a wildcard origin is safe here.
    # expose_headers là bắt buộc: trình duyệt chỉ cho JS đọc vài header
    # safelisted, nên nếu không liệt kê ra đây thì desktop nhận response 200
    # nhưng `headers.get("X-Chat2api-...")` luôn null — mất cả session id lẫn
    # thông tin "request này đi tới account/profile nào".
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=[
            "X-Chat2api-Session-Id", "X-Chat2api-Account-Id",
            "X-Chat2api-Account-Label", "X-Chat2api-Profile-Id",
            "X-Chat2api-Profile-Name", "X-Chat2api-Target",
            "X-Chat2api-Conversation-Url", "X-Chat2api-Headed",
            "X-Chat2api-Request-Id", "X-Chat2api-Generation",
            "X-Chat2api-Successful-Requests", "X-Chat2api-Context-Reset",
            "X-Chat2api-Combo", "X-Chat2api-Combo-Member", "X-Chat2api-Combo-Strategy",
        ],
    )
    errors.register_error_handler(app)
    app.state.cfg = cfg
    app.state.pool = pool
    app.state.login_manager = login_manager
    app.state.google = google
    app.state.router = router
    app.state.recipe_publish_lock = asyncio.Lock()

    @app.get("/health")
    async def health(request: Request):
        return {"status": "ok", "engine": "scrapling", "mode": cfg.scrapling_mode,
                "contexts": request.app.state.pool.size,
                "models": len(request.app.state.router.all_models())}

    @app.get("/")
    async def index():
        # Playground HTML đã bị thay bằng desktop app (Tauri + Svelte), server
        # không còn phục vụ UI nào nữa — chỉ báo mình là ai để người dò cổng
        # biết đây là chat2api.
        return {"name": "chat2api", "docs": "/docs", "api": "/v1",
                "ui": "desktop app"}

    from fastapi import APIRouter

    v1 = APIRouter(dependencies=[Depends(auth.require_key)])

    @v1.get("/models")
    async def models(request: Request):
        data = [{"id": m.id, "object": "model", "owned_by": m.slug, "ready": m.ready,
                 "capability": getattr(m, "capability", "chat")}
                for m in request.app.state.router.all_models()]
        return {"object": "list", "data": data}

    @v1.post("/images/generations")
    async def images_generations(body: ImageGenerateRequest, request: Request, response: Response):
        cfg_ = request.app.state.cfg
        rt = request.app.state.router
        try:
            provider, local = rt.resolve(body.model)
        except ModelNotFound:
            applog.log(f"images: model không tồn tại: {body.model}", "error")
            raise OpenAIError(404, "model_not_found", f"The model '{body.model}' does not exist")
        # validate response_format
        if body.response_format not in ("url", "b64_json"):
            raise OpenAIError(400, "invalid_request_error",
                              "response_format phải là 'url' hoặc 'b64_json'")
        if not body.prompt or not body.prompt.strip():
            raise OpenAIError(400, "invalid_request_error", "prompt không được rỗng")
        # check provider supports image
        supports = False
        try:
            supports = provider.supports_image()
        except Exception:
            supports = False
        if not supports:
            raise OpenAIError(400, "model_not_supported",
                              f"Model '{body.model}' không hỗ trợ tạo ảnh (capability=chat)")
        from .providers.browser_recipe import BrowserRecipe as BR
        from .providers.combo import ComboProvider as ComboPImg
        requested_session = sessions.normalize_session_id(
            request.headers.get("x-chat2api-session-id"))
        # ---- Combo cho images ----
        combo_info_img: dict | None = None
        combo_member_id_img: str | None = None
        combo_strategy_img: str | None = None
        original_combo_provider_img = None
        original_combo_local_img = None
        if isinstance(provider, ComboPImg):
            data = provider.get_combo(local)
            if data is None or not data.get("members"):
                raise OpenAIError(404, "model_not_found", f"Combo '{body.model}' không có member")
            combo_strategy_img = data.get("strategy", "round_robin")
            combo_info_img = data
            original_combo_provider_img = provider
            original_combo_local_img = local
            if combo_strategy_img != "failover":
                picked = await provider._pick_one(local, sticky_key=requested_session or "")
                combo_member_id_img = picked["model_id"]
                try:
                    provider, local = rt.resolve(combo_member_id_img)
                except ModelNotFound:
                    raise OpenAIError(502, "upstream_error", f"Combo member '{combo_member_id_img}' không tồn tại")
        target_account_id = None
        raw_target = request.headers.get("x-chat2api-account-id", "").strip()
        if raw_target:
            if isinstance(provider, ComboPImg):
                raise OpenAIError(400, "target_unsupported",
                                  "Combo failover không hỗ trợ ghim X-Chat2api-Account-Id")
            if not isinstance(provider, BR):
                raise OpenAIError(400, "target_unsupported",
                                  "Chỉ browser recipe hỗ trợ chọn profile/account")
            try:
                target_account_id = int(raw_target)
            except (TypeError, ValueError):
                raise OpenAIError(400, "invalid_target",
                                  f"X-Chat2api-Account-Id không phải số: {raw_target!r}")
        is_combo_failover_img = isinstance(original_combo_provider_img, ComboPImg) and combo_strategy_img == "failover"
        assignment = None
        if not is_combo_failover_img and isinstance(provider, BR):
            try:
                assignment = await provider.assign(
                    target_account_id, sticky_key=requested_session or "")
            except ValueError as error:
                raise OpenAIError(400, "invalid_target", str(error))
            except TrialLimitExceeded as error:
                applog.log(f"images: hết lượt dùng thử ({provider.slug}): {error}", "warn")
                raise OpenAIError(403, "trial_limit_exceeded", str(error))
            except AccountLimitExceeded as error:
                raise account_limit_error(provider.slug, error, response)
        raw_headed = request.headers.get("x-chat2api-headed", "").strip().lower()
        headed = True if raw_headed == "true" else False if raw_headed == "false" else None
        # log session: prompt stored as messages list for reuse
        recipe_slug_for_session_img = provider.slug if not isinstance(original_combo_provider_img, ComboPImg) else (
            provider.slug if combo_strategy_img != "failover" else "combo")
        try:
            if combo_info_img is not None and not combo_info_img.get("save_history", True):
                recording = sessions.unrecorded(
                    requested_session,
                    assignment.account_id if assignment else None,
                    assignment.profile_id if assignment else None)
            else:
                recording = await asyncio.to_thread(
                    sessions.begin,
                    requested_session, body.model, recipe_slug_for_session_img,
                    [{"role": "user", "content": body.prompt}], False,
                    request.headers.get("authorization", ""),
                    request.headers.get("user-agent", ""),
                    getattr(request.state, "api_key_id", None),
                    assignment.account_id if assignment else None,
                    assignment.profile_id if assignment else None,
                    settings.current("API_SESSION_MODE"),
                )
        except Exception:
            if assignment is not None:
                assignment.release()
            raise
        if assignment is not None:
            assignment.headed = provider.resolve_headed(headed, assignment.profile) if isinstance(provider, BR) else headed
        target_headers = _target_headers(recording.session_id, assignment)
        if combo_info_img is not None:
            target_headers["X-Chat2api-Combo"] = f"combo/{original_combo_local_img}"
            target_headers["X-Chat2api-Combo-Strategy"] = combo_strategy_img or ""
            if combo_member_id_img:
                target_headers["X-Chat2api-Combo-Member"] = combo_member_id_img
        response.headers.update(target_headers)
        applog.log(
            f"images: model={body.model} n={body.n} size={body.size} session={recording.session_id[:8]}"
            + (f" [combo:{original_combo_local_img}→{combo_member_id_img or combo_strategy_img}]" if combo_info_img else "")
            + (f" → {assignment.label}" if assignment and assignment.account_id else "")
            + (" (cửa sổ)" if assignment and assignment.headed else ""))

        async def _do_generate():
            nonlocal assignment
            from .automation.account_errors import AccountLimitExceeded as _ALE2
            from .automation.account_broker import account_key_of as _akey2
            tried_img: set[str] = set()
            if assignment is not None:
                tried_img.add(_akey2(assignment))
            while True:
                try:
                    sent = {"n": 0}
                    async with rt.slot():
                        try:
                            # Combo failover giữ provider là combo, delegate bên trong sẽ thử từng member
                            if isinstance(original_combo_provider_img, ComboPImg) and combo_strategy_img == "failover":
                                kwargs = {"headed": headed, "response_format": "b64_json",
                                          "model_id": original_combo_local_img, "sticky_key": requested_session or ""}
                                if assignment is not None:
                                    kwargs["assignment"] = assignment
                                data = await original_combo_provider_img.generate_images(body.prompt, n=body.n, size=body.size, **kwargs)
                                return data
                            kwargs = {"headed": headed, "response_format": "b64_json",
                                      "model_id": local}
                            if assignment is not None:
                                kwargs["assignment"] = assignment
                            # passthrough & gemini need prompt via positional
                            if isinstance(provider, BR):
                                data = await provider.generate_images(body.prompt, n=body.n, size=body.size, **kwargs)
                            else:
                                # generic provider: prompt, n, size, model_id, response_format
                                data = await provider.generate_images(body.prompt, n=body.n, size=body.size,
                                                                      model_id=local,
                                                                      response_format="b64_json")
                            if not isinstance(provider, ComboPImg):
                                rt.mark_success(provider.slug)
                            return data
                        except TrialLimitExceeded as e:
                            applog.log(f"images: hết lượt dùng thử ({provider.slug}): {e}", "warn")
                            raise OpenAIError(403, "trial_limit_exceeded", str(e))
                        except TimeoutError:
                            rt.mark_failure(provider.slug, f"timeout sau {cfg_.recipe_timeout_ms}ms")
                            applog.log(f"images: timeout ({provider.slug})", "error")
                            raise OpenAIError(504, "recipe_timeout",
                                              f"Không nhận được ảnh trong thời hạn ({cfg_.recipe_timeout_ms}ms)",
                                              "api_error")
                        except OpenAIError:
                            raise
                        except AccountLimitExceeded:
                            raise
                        except NotImplementedError as e:
                            raise OpenAIError(400, "model_not_supported", str(e))
                        except Exception as e:
                            rt.mark_failure(provider.slug, str(e))
                            applog.log(f"images: lỗi ({provider.slug}): {e}", "error")
                            raise OpenAIError(502, "upstream_error", str(e), "api_error")
                except _ALE2 as limit_exc:
                    if (target_account_id is not None or assignment is None
                            or not isinstance(provider, BR)):
                        raise account_limit_error(provider.slug, limit_exc, response)
                    tried_img.add(limit_exc.account_key or _akey2(assignment))
                    assignment.release()
                    try:
                        assignment = await provider.assign(
                            target_account_id, sticky_key=requested_session or "",
                            exclude=tried_img)
                    except _ALE2 as exhausted:
                        raise account_limit_error(provider.slug, exhausted, response)
                    tried_img.add(_akey2(assignment))
                    assignment.headed = provider.resolve_headed(headed, assignment.profile)
                    for _k, _v in _target_headers(recording.session_id, assignment).items():
                        target_headers[_k] = _v

        try:
            sessions.first_delta(recording)
            data = await _do_generate()
            # Normalize + giữ bytes để lưu bền. Response luôn xin b64 từ
            # provider (blob URL của ChatGPT chỉ sống trong browser), rồi tự
            # dựng lại đúng định dạng client yêu cầu.
            normed: list[dict] = []
            stored: list = []
            stored_at: dict[int, int] = {}
            for item in data:
                if not isinstance(item, dict):
                    continue
                payload, mime = await _image_bytes(item)
                slot = None
                if payload:
                    mime = mime or "image/png"
                    name = f"image-{len(stored) + 1}{_image_extension(mime)}"
                    stored.append(attachments.Attachment(name=name, mime=mime, data=payload))
                    slot = len(stored) - 1
                entry: dict = {}
                if body.response_format == "url":
                    if item.get("url") and not str(item["url"]).startswith("blob:"):
                        entry["url"] = item["url"]
                    elif payload:
                        entry["url"] = (f"data:{mime};base64,"
                                        + base64.b64encode(payload).decode("ascii"))
                    else:
                        continue
                else:
                    if payload:
                        entry["b64_json"] = base64.b64encode(payload).decode("ascii")
                    elif item.get("b64_json"):
                        entry["b64_json"] = item["b64_json"]
                    elif item.get("url"):
                        entry["url"] = item["url"]
                    else:
                        continue
                if item.get("revised_prompt"):
                    entry["revised_prompt"] = item["revised_prompt"]
                if slot is not None:
                    stored_at[len(normed)] = slot
                normed.append(entry)
            # finish ok
            url = assignment.conversation_url if assignment else None
            html = assignment.html if assignment else None
            saved = await asyncio.to_thread(
                sessions.finish, recording, f"[images] {body.prompt}",
                html=html, conversation_url=url, attachments=stored)
            saved = saved or []
            base = str(request.base_url).rstrip("/")
            for index, slot in stored_at.items():
                if slot >= len(saved):
                    continue
                image_id = saved[slot]
                normed[index]["image_id"] = image_id
                # URL do chat2api phục vụ không hết hạn như link CDN đã ký.
                if body.response_format == "url":
                    normed[index]["url"] = (
                        f"{base}/v1/images/{recording.session_id}/{image_id}")
            if assignment is not None:
                assignment.release()
            response.headers.update(target_headers)
            if url:
                response.headers["X-Chat2api-Conversation-Url"] = url
            return {"created": int(time.time()), "data": normed}
        except OpenAIError as error:
            _, url = _reply_extras(provider, assignment, BR)
            await asyncio.to_thread(
                sessions.finish, recording, f"[images] {body.prompt}",
                status="trial_limit" if error.code == "trial_limit_exceeded" else "error",
                error_code=error.code, error_message=error.message,
                http_status=error.status, finish_reason="error",
                conversation_url=url)
            if assignment is not None:
                assignment.release()
            raise
        except Exception as error:
            if assignment is not None:
                assignment.release()
            raise

    @v1.get("/images/{session_id}/{attachment_id}")
    async def image_file(session_id: str, attachment_id: int):
        """Tải ảnh đã lưu của một session bằng API key (URL ổn định, không hết hạn)."""
        found = await asyncio.to_thread(sessions.attachment_file, session_id, attachment_id)
        if found is None:
            raise OpenAIError(404, "not_found", "Ảnh không tồn tại")
        path, mime, name = found
        return FileResponse(path, media_type=mime or "application/octet-stream",
                            filename=name, content_disposition_type="inline")

    @v1.post("/chat/completions")
    async def chat(body: ChatRequest, request: Request, response: Response):
        from .automation.service import current_turn, handle as durable_chat
        turn = current_turn.get()
        if turn is None and (body.session_id or body.request_id or body.project_id or body.thinking is not None):
            return await durable_chat(body, request, response, chat)
        cfg_ = request.app.state.cfg
        rt = request.app.state.router
        try:
            provider, local = rt.resolve(body.model)
        except ModelNotFound:
            applog.log(f"chat: model không tồn tại: {body.model}", "error")
            raise OpenAIError(404, "model_not_found", f"The model '{body.model}' does not exist")
        msgs = body.as_list()
        cid = "chatcmpl-" + uuid.uuid4().hex[:29]
        from .providers.browser_recipe import BrowserRecipe as BR
        from .providers.combo import ComboProvider as ComboP

        requested_session = sessions.normalize_session_id(
            request.headers.get("x-chat2api-session-id"))
        # ---- Combo: chọn member trước khi xử lý account/profile ----
        combo_info: dict | None = None
        combo_member_id: str | None = None
        combo_strategy: str | None = None
        original_combo_provider = None
        original_combo_local = None
        if isinstance(provider, ComboP):
            combo_data = provider.get_combo(local)
            if combo_data is None or not combo_data.get("members"):
                raise OpenAIError(404, "model_not_found", f"Combo '{body.model}' không có member")
            combo_strategy = combo_data.get("strategy", "round_robin")
            combo_info = combo_data
            original_combo_provider = provider
            original_combo_local = local
            if combo_strategy != "failover":
                # pick một member cho lần này (round_robin/random/weighted/sticky)
                picked = await provider._pick_one(local, sticky_key=requested_session or "")
                combo_member_id = picked["model_id"]
                try:
                    provider, local = rt.resolve(combo_member_id)
                except ModelNotFound:
                    raise OpenAIError(502, "upstream_error",
                                      f"Combo member '{combo_member_id}' không tồn tại")
            else:
                # failover: giữ nguyên combo provider, retry sẽ do ComboProvider.stream lo
                # không gán assignment ở đây (để ComboProvider tự gán per-member)
                pass

        # File/ảnh đính kèm: từ chối sớm nếu provider không đưa được chúng tới
        # model, và tải các URL về ngay đây — lỗi tải là lỗi 400 của request,
        # không phải lỗi recipe để rồi bị đếm vào health hay kích agent fallback.
        has_files = any(m.get("attachments") for m in msgs)
        if has_files:
            if not provider.supports_attachments:
                raise OpenAIError(400, "attachments_unsupported",
                                  f"Model '{body.model}' không nhận file/ảnh đính kèm")
            await attachments.resolve(msgs)

        target_account_id = None
        raw_target = request.headers.get("x-chat2api-account-id", "").strip()
        if raw_target:
            # Combo non-failover đã unwrap thành underlying provider, nên check underlying
            # Combo failover giữ nguyên ComboP thì không hỗ trợ ghim account trực tiếp
            if isinstance(provider, ComboP):
                raise OpenAIError(400, "target_unsupported",
                                  "Combo failover không hỗ trợ ghim X-Chat2api-Account-Id, hãy để combo tự chọn")
            if not isinstance(provider, BR):
                raise OpenAIError(400, "target_unsupported",
                                  "Chỉ browser recipe hỗ trợ chọn profile/account")
            try:
                target_account_id = int(raw_target)
            except (TypeError, ValueError):
                raise OpenAIError(400, "invalid_target",
                                  f"X-Chat2api-Account-Id không phải số: {raw_target!r}")

        if turn is not None and turn.account_id is not None:
            target_account_id = turn.account_id

        # Chọn account/profile TRƯỚC khi mở response: SSE không sửa được header
        # sau byte đầu, mà "request này đi tới đâu" phải trả về ngay. Đây cũng là
        # chỗ hai request đến cùng lúc được tách ra hai account khác nhau — chọn
        # muộn hơn (bên trong stream) thì cả hai đã cùng nhìn thấy mọi account rảnh.
        assignment = None
        # Combo failover giữ assignment = None để ComboProvider tự xử per-member
        is_combo_failover = isinstance(original_combo_provider, ComboP) and combo_strategy == "failover"
        if not is_combo_failover and isinstance(provider, BR):
            try:
                assignment = await provider.assign(
                    target_account_id, sticky_key=requested_session or "")
            except ValueError as error:
                raise OpenAIError(400, "invalid_target", str(error))
            except TrialLimitExceeded as error:
                applog.log(f"chat: hết lượt dùng thử ({provider.slug}): {error}", "warn")
                raise OpenAIError(403, "trial_limit_exceeded", str(error))
            except AccountLimitExceeded as error:
                raise account_limit_error(provider.slug, error, response)

        # Ghi một transaction trước provider và một transaction khi kết thúc;
        # tuyệt đối không ghi từng SSE delta. Header session cho desktop nối
        # nhiều lượt vào cùng một bản ghi; client API không gửi thì mỗi request
        # là một session riêng (đổi được bằng API_SESSION_MODE).
        # Ba trạng thái, không phải hai: "true"/"false" là mệnh lệnh của client,
        # KHÔNG gửi header (None) là nhường cho API_HEADED rồi tới ô "Chạy ẩn"
        # của profile. Trước đây header vắng mặt bị hiểu thành "chạy ẩn", nên
        # request API không bao giờ mở được cửa sổ dù cấu hình thế nào.
        raw_headed = request.headers.get("x-chat2api-headed", "").strip().lower()
        headed = True if raw_headed == "true" else False if raw_headed == "false" else None

        # Combo: giữ slug gốc cho session nhưng recipe_id tra theo underlying (nếu đã unwrap)
        recipe_slug_for_session = provider.slug if not isinstance(original_combo_provider, ComboP) else (
            provider.slug if combo_strategy != "failover" else "combo")
        try:
            if combo_info is not None and not combo_info.get("save_history", True):
                recording = sessions.unrecorded(
                    requested_session,
                    assignment.account_id if assignment else None,
                    assignment.profile_id if assignment else None)
            else:
                recording = await asyncio.to_thread(
                    sessions.begin,
                    requested_session, body.model, recipe_slug_for_session,
                    msgs, body.stream, request.headers.get("authorization", ""),
                    request.headers.get("user-agent", ""),
                    getattr(request.state, "api_key_id", None),
                    assignment.account_id if assignment else None,
                    assignment.profile_id if assignment else None,
                    settings.current("API_SESSION_MODE"),
                )
        except Exception:
            # Chỗ đã giữ ở `assign()` chỉ được nhả trong đường đi qua stream;
            # hỏng trước đó mà không nhả thì account đó bận vĩnh viễn.
            if assignment is not None:
                assignment.release()
            raise
        if assignment is not None:
            # provider lúc này có thể là underlying (non-failover) hoặc BR gốc
            assignment.headed = provider.resolve_headed(headed, assignment.profile) if isinstance(provider, BR) else headed
        target_headers = _target_headers(recording.session_id, assignment)
        # Header combo để client biết mình đang đi qua combo nào
        if combo_info is not None:
            target_headers["X-Chat2api-Combo"] = f"combo/{original_combo_local}"
            target_headers["X-Chat2api-Combo-Strategy"] = combo_strategy or ""
            if combo_member_id:
                target_headers["X-Chat2api-Combo-Member"] = combo_member_id
            response.headers.update(target_headers)
        else:
            response.headers.update(target_headers)
        applog.log(
            f"chat: model={body.model} stream={body.stream} session={recording.session_id[:8]}"
            + (f" [combo:{original_combo_local}→{combo_member_id or combo_strategy}]" if combo_info else "")
            + (f" → {assignment.label}" if assignment and assignment.account_id else "")
            + (" (cửa sổ)" if assignment and assignment.headed else ""))

        def fallback_ok(reason: str) -> bool:
            from .agents import llm

            # Agent fallback chỉ gõ chữ; có file thì thà báo lỗi còn hơn trả lời thiếu file.
            return (turn is None and isinstance(provider, BR) and target_account_id is None and cfg_.enable_fallback
                    and not has_files and llm.configured(cfg_))

        async def agent_stream():
            from .agents import fallback

            recording.fallback_used = True
            log_lines = [f"[fallback:{provider.slug}] recipe lỗi, agent chạy trực tiếp"]
            async for d in fallback.run(provider.url, msgs, request.app.state.pool, cfg_,
                                        log_lines.append):
                yield d

        async def upstream():
            sent = {"n": 0}
            # Trần song song ôm trọn cả stream: giữ chỗ từ lúc bắt đầu tới byte
            # cuối, chứ không phải chỉ lúc mở tab.
            async with rt.slot():
                if rt.is_unhealthy(provider.slug) and fallback_ok("unhealthy recipe"):
                    async for d in agent_stream():
                        yield d
                    return
                async for d in _run_provider(sent):
                    yield d

        async def _run_provider(sent):
            nonlocal assignment
            from .automation.account_broker import account_key_of as _akey
            tried: set[str] = set()
            if assignment is not None:
                tried.add(_akey(assignment))
            while True:
                try:
                    try:
                        # Combo failover cần sticky_key để sticky_session hoạt động
                        if isinstance(provider, ComboP):
                            stream_kwargs: dict = {}
                            if assignment is not None:
                                stream_kwargs["assignment"] = assignment
                            # headed vẫn cần cho underlying BR
                            stream_kwargs["headed"] = headed
                            stream_kwargs["sticky_key"] = requested_session or ""
                        else:
                            stream_kwargs = {"headed": headed} if isinstance(provider, BR) else {}
                            if assignment is not None:
                                stream_kwargs["assignment"] = assignment
                        async for d in provider.stream(msgs, local, **stream_kwargs):
                            sent["n"] += 1
                            yield d
                        # không mark failure/success cho combo ảo (chỉ đếm underlying sẽ tự mark nếu cần)
                        if not isinstance(provider, ComboP):
                            rt.mark_success(provider.slug)
                        return  # Retry chỉ khi account chạm limit, không gửi lại prompt đã hoàn tất.
                    except TrialLimitExceeded as e:
                        applog.log(f"chat: hết lượt dùng thử ({provider.slug}): {e}", "warn")
                        raise OpenAIError(403, "trial_limit_exceeded", str(e))
                    except TimeoutError as timeout_exc:
                        # Lý do thật (recipe nào, timeout bao nhiêu, đã nhận bao
                        # nhiêu chữ) nằm trong exception; cfg_.recipe_timeout_ms
                        # không phải con số recipe đã dùng.
                        reason = str(timeout_exc) or f"timeout sau {cfg_.recipe_timeout_ms}ms"
                        rt.mark_failure(provider.slug, reason)
                        applog.log(f"chat: timeout ({provider.slug}): {reason}", "error")
                        if sent["n"] > 0:
                            raise
                        if fallback_ok("timeout"):
                            async for d in agent_stream():
                                yield d
                            rt.mark_success(provider.slug)
                            return
                        raise OpenAIError(504, "recipe_timeout",
                                          f"Không nhận được reply trong thời hạn: {reason}",
                                          "api_error")
                    except OpenAIError:
                        raise
                    except AccountLimitExceeded:
                        raise
                    except Exception as e:
                        rt.mark_failure(provider.slug, str(e))
                        applog.log(f"chat: lỗi ({provider.slug}): {e}", "error")
                        if sent["n"] > 0:
                            raise
                        if fallback_ok(str(e)):
                            async for d in agent_stream():
                                yield d
                            rt.mark_success(provider.slug)
                            return
                        raise OpenAIError(502, "upstream_error", str(e), "api_error")
                except AccountLimitExceeded as limit_exc:
                    if ((target_account_id is not None and (turn is None or raw_target)) or assignment is None
                            or not isinstance(provider, BR)):
                        raise account_limit_error(provider.slug, limit_exc, response)
                    tried.add(limit_exc.account_key or _akey(assignment))
                    assignment.release()
                    try:
                        assignment = await provider.assign(
                            None if turn is not None else target_account_id, sticky_key=requested_session or "",
                            exclude=tried)
                    except AccountLimitExceeded as exhausted:
                        raise account_limit_error(provider.slug, exhausted, response)
                    tried.add(_akey(assignment))
                    if turn is not None:
                        from .automation.service import switch_account
                        await switch_account(provider, assignment)
                    assignment.headed = provider.resolve_headed(headed, assignment.profile)
                    for _k, _v in _target_headers(recording.session_id, assignment).items():
                        target_headers[_k] = _v

        if body.stream:
            async def gen():
                parts: list[str] = []
                final_error: OpenAIError | None = None
                cancelled = False
                try:
                    async for d in upstream():
                        # Tắt lịch sử thì không ai đọc lại text: khỏi giữ cả
                        # reply trong RAM, delta đi thẳng ra client.
                        if recording.enabled:
                            if not parts:
                                sessions.first_delta(recording)
                            parts.append(d)
                        yield _sse(cid, body.model, d)
                except OpenAIError as error:
                    final_error = error
                    yield _sse_error(error)
                except TimeoutError:
                    final_error = OpenAIError(
                        504, "recipe_timeout",
                        f"Không nhận được reply trong thời hạn ({cfg_.recipe_timeout_ms}ms)",
                        "api_error")
                    yield _sse_error(final_error)
                except asyncio.CancelledError:
                    cancelled = True
                    raise
                finally:
                    text = "".join(parts)
                    html, url = _reply_extras(provider, assignment, BR)
                    if not recording.enabled:
                        pass
                    elif cancelled:
                        await asyncio.to_thread(
                            sessions.finish, recording, text,
                            status="cancelled", error_code="client_cancelled",
                            error_message="Client đã ngắt stream", finish_reason="error",
                            conversation_url=url)
                    elif final_error is not None:
                        status = ("timeout" if final_error.code == "recipe_timeout" else
                                  "trial_limit" if final_error.code == "trial_limit_exceeded" else "error")
                        await asyncio.to_thread(
                            sessions.finish, recording, text,
                            html=html, status=status, error_code=final_error.code,
                            error_message=final_error.message, http_status=final_error.status,
                            finish_reason="error", conversation_url=url)
                    else:
                        await asyncio.to_thread(
                            sessions.finish, recording, text, html=html, conversation_url=url)
                    # Nhả chỗ đã giữ ở `assign()` — kể cả khi client ngắt giữa
                    # chừng, nếu không account đó vĩnh viễn bị coi là đang bận.
                    if assignment is not None:
                        assignment.release()
                if not cancelled:
                    yield "data: [DONE]\n\n"

            return StreamingResponse(gen(), media_type="text/event-stream",
                                     headers=target_headers)

        parts: list[str] = []
        try:
            try:
                async for d in upstream():
                    if not parts:
                        sessions.first_delta(recording)
                    parts.append(d)
            except TimeoutError:
                error = OpenAIError(504, "recipe_timeout", "Recipe timeout", "api_error")
                _, url = _reply_extras(provider, assignment, BR)
                await asyncio.to_thread(
                    sessions.finish, recording, "".join(parts),
                    status="timeout", error_code=error.code,
                    error_message=error.message, http_status=error.status,
                    finish_reason="error", conversation_url=url)
                raise error
            except OpenAIError as error:
                status = "trial_limit" if error.code == "trial_limit_exceeded" else "error"
                _, url = _reply_extras(provider, assignment, BR)
                await asyncio.to_thread(
                    sessions.finish, recording, "".join(parts),
                    status=status, error_code=error.code,
                    error_message=error.message, http_status=error.status,
                    finish_reason="error", conversation_url=url)
                raise
            text = "".join(parts)
            html, url = _reply_extras(provider, assignment, BR)
            await asyncio.to_thread(
                sessions.finish, recording, text, html=html, conversation_url=url)
        finally:
            if assignment is not None:
                assignment.release()
        response.headers.update(target_headers)
        if url:
            response.headers["X-Chat2api-Conversation-Url"] = url
        return {"id": cid, "object": "chat.completion", "created": int(time.time()),
                "model": body.model,
                "choices": [{"index": 0,
                             "message": {"role": "assistant", "content": text},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}

    admin = APIRouter(prefix="/admin", dependencies=[Depends(auth.require_key)])
    from .automation.projects import register as register_projects
    register_projects(app)
    from .automation.catalog import register as register_catalog
    register_catalog(app)
    from .automation.websites import register as register_websites
    register_websites(app)
    register_admin(app, admin)

    app.include_router(v1, prefix="/v1")
    app.include_router(admin)
    return app


def register_admin(app: FastAPI, admin) -> None:
    import re
    import shutil
    from pathlib import Path

    from .agents import llm
    from . import jobs, settings
    from .schemas import (AccountLoginRequest, AddAccountRequest, ApiKeyCreateRequest,
                           ComboCreateRequest, ComboUpdateRequest, IntegrateRequest,
                           OpenAIProviderCreateRequest, OpenAIProviderUpdateRequest,
                           OpenAIModelDiscoverRequest,
                           GoogleIdentityRequest, GoogleLoginRequest, GoogleSitesRequest,
                           ProfileAccountRequest, ProfileCookieAccountRequest,
                           ProfileCloneRequest, ProfileCreateRequest,
                           ProfileImportRequest, ProfileRemoteListRequest,
                           ProfileOpenRequest, ProfileUpdateRequest, RecipeAnalyzeRequest,
                           RecipeManualSpec, RecordRequest, RecordSegmentRequest,
                           RecipeModelDiscoveryRequest, RecipeReanalyzeRequest,
                           RecipeEditRequest, RecipeEditTestRequest, RecipeRenameRequest,
                           RecipeTestRequest, SaveAccountRequest,
                           SessionDeleteRequest, SessionForkRequest, SessionUpdateRequest,
                           SettingsRequest, TestTargetOpenRequest)

    # Tab do người dùng mở tay trong một profile. Đặt tên như một slug recipe để
    # dùng chung cơ chế một-tab-một-slug của pool, nhưng không recipe nào tên
    # được như vậy (slug thật chỉ gồm [a-z0-9-]).
    MANUAL_SLUG = "__manual__"

    def _browser_recipes_by_domain(rt) -> dict[str, list]:
        """domain đã chuẩn hoá → các browser recipe phục vụ nó (theo thứ tự slug)."""
        from .providers.browser_recipe import BrowserRecipe

        out: dict[str, list] = {}
        for slug, provider in sorted(rt.providers.items()):
            if isinstance(provider, BrowserRecipe):
                out.setdefault(provider.domain, []).append(provider)
        return out

    def _account_rows() -> list[dict]:
        db = store.default()
        if db is None:
            return []
        return [dict(row) for row in db.query(
            "SELECT a.id, a.label, a.status, a.disabled, d.host, "
            "p.id AS profile_id, p.name AS profile_name, p.headless, p.max_tabs "
            "FROM account a JOIN profile p ON p.id = a.profile_id "
            "JOIN domain d ON d.id = a.domain_id "
            "WHERE a.disabled = 0 ORDER BY p.name, d.host, a.label")]

    @admin.get("/automation-targets")
    async def test_target_list(request: Request, site: str = ""):
        """Toàn bộ ma trận profile × domain × account có thể đem ra test.

        Khác `/admin/profiles` (chỉ kể account) và `/admin/automations` (chỉ kể
        model): ở đây hai bên đã được ghép sẵn, nên desktop không phải tự đoán
        domain nào khớp recipe nào — chỗ mà 'www.' hay recipe trùng domain vẫn
        làm lệch danh sách.
        """
        cfg = request.app.state.cfg
        pool_ = request.app.state.pool
        by_domain = _browser_recipes_by_domain(request.app.state.router)
        manifest = None
        if site:
            from .automation.websites import site_for_id
            manifest = site_for_id(site, request.app.state.router)
        open_now = set(pool_.open_profiles)
        targets = []
        for row in _account_rows():
            host = str(row["host"] or "").lower()
            domain = host[4:] if host.startswith("www.") else host
            if manifest and domain not in {h.removeprefix("www.").lower() for h in manifest.hosts}:
                continue
            providers_ = by_domain.get(domain, [])
            if manifest:
                providers_ = [p for p in providers_ if manifest.accepts_url(p.url)]
            models_ = [m.id for provider in providers_ for m in provider.models()]
            targets.append({
                "account_id": row["id"], "label": row["label"] or "main",
                "host": host, "domain": domain,
                "status": row["status"] or "",
                "profile_id": row["profile_id"], "profile_name": row["profile_name"],
                "profile_headless": bool(row["headless"]),
                "profile_open": row["profile_name"] in open_now,
                "profile_tabs": pool_.tab_count(row["profile_name"]),
                "profile_max_tabs": int(row["max_tabs"] or cfg.profile_max_tabs),
                "recipes": [provider.slug for provider in providers_],
                "models": models_,
                # Request đang chạy trên account này (mọi recipe cùng domain).
                # Bàn test đọc để biết chọn thêm target là thêm việc song song
                # thật, hay chỉ xếp thêm hàng vào một tab đang bận.
                "busy": sum(provider.account_load(row["id"]) for provider in providers_),
                # Không có recipe nào phục vụ domain này ⇒ chọn cũng không chạy
                # được; desktop hiện nó mờ kèm lý do thay vì giấu đi.
                "ready": bool(models_),
            })
        return {"targets": targets, "max_profiles": cfg.pool_max_profiles,
                "max_tabs": cfg.profile_max_tabs,
                "profile_mode": cfg.browser_profile_mode,
                "open_profiles": sorted(open_now),
                "persisted": store.default() is not None}

    def _provider_for_target(request: Request, model: str, account_id: int):
        """Browser recipe chạy một account: theo `model` nếu có, không thì tự suy."""
        from .providers.browser_recipe import BrowserRecipe

        rt = request.app.state.router
        if model:
            try:
                provider, _ = rt.resolve(model)
            except ModelNotFound:
                raise OpenAIError(404, "model_not_found", f"Model '{model}' không tồn tại")
            if not isinstance(provider, BrowserRecipe):
                raise OpenAIError(400, "target_unsupported",
                                  "Model này không chạy bằng browser recipe")
            return provider
        row = next((r for r in _account_rows() if r["id"] == account_id), None)
        if row is None:
            raise OpenAIError(400, "invalid_target",
                              f"Account {account_id} không tồn tại hoặc đã tắt")
        host = str(row["host"] or "").lower()
        domain = host[4:] if host.startswith("www.") else host
        providers_ = _browser_recipes_by_domain(rt).get(domain, [])
        if not providers_:
            raise OpenAIError(400, "target_unsupported",
                              f"Chưa có recipe nào phục vụ {host}")
        return providers_[0]

    @admin.get("/account-cooldowns")
    async def account_cooldown_list(request: Request, recipe: str = ""):
        """Account đang bị khóa tạm vì limit (theo từng recipe)."""
        return {"cooldowns": account_limits.list_cooldowns(recipe.strip())}

    @admin.delete("/account-cooldowns")
    async def account_cooldown_clear(request: Request, recipe_slug: str = "",
                                     account_key: str = ""):
        """Gỡ khóa tạm một account (mở lại ngay, không chờ hết cooldown)."""
        if not recipe_slug.strip() or not account_key.strip():
            raise OpenAIError(400, "invalid_request_error",
                              "Cần recipe_slug + account_key")
        account_limits.clear_cooldown(recipe_slug.strip(), account_key.strip())
        return {"ok": True}

    @admin.post("/automation-targets/open")
    async def test_target_open(body: TestTargetOpenRequest, request: Request):
        """Open the exact headed tab used by a targeted desktop chat request."""
        provider = _provider_for_target(request, body.model.strip(), body.account_id)
        try:
            target, page = await provider.open_target(body.account_id)
        except ValueError as error:
            raise OpenAIError(400, "invalid_target", str(error))
        applog.log(f"test-target: mở {target['profile_name']}/{target['host']}"
                   f"/{target['label']} qua {provider.slug}")
        return {"ok": True, "profile": target["profile_name"],
                "account": target["label"], "domain": target["host"],
                "url": page.url,
                "model": f"{provider.slug}/{provider.models()[0].id.split('/', 1)[1]}"
                         if provider.models() else "",
                "recipe": provider.slug}
    # Nơi cất tạm state khi người dùng mở browser mà chưa biết domain (§6.1 bậc
    # 4). Không phải domain hợp lệ nên không lọt vào danh sách domain.
    PENDING_DIRNAME = "_pending"

    @admin.post("/automation-jobs/integrate")
    async def integrate(body: IntegrateRequest, request: Request):
        cfg = request.app.state.cfg
        if not llm.configured(cfg):
            raise OpenAIError(503, "agent_not_configured",
                              "Đặt AGENT_LLM_BASE_URL, AGENT_LLM_API_KEY, AGENT_LLM_MODEL "
                              "để dùng tính năng tích hợp tự động.")
        # Bắt buộc có profile hợp lệ trước khi mở job: nếu site cần đăng nhập,
        # login lưu thẳng vào profile này thay vì rơi vào một profile tự sinh.
        profile_row = await asyncio.to_thread(profiles.find, str(body.profile_id))
        if profile_row is None:
            raise OpenAIError(400, "invalid_profile",
                              "Chọn một profile hợp lệ trước khi tích hợp.")
        job_id = jobs.start_integrate(
            body.url, cfg, request.app.state.pool,
            router=request.app.state.router,
            login_manager=request.app.state.login_manager,
            publish_lock=request.app.state.recipe_publish_lock,
            headed=body.headed,
            profile={"id": profile_row["id"], "name": profile_row["name"]},
        )
        applog.log(f"integrate: bắt đầu {body.url} (job={job_id}, headed={body.headed}, "
                   f"profile={profile_row['name']})")
        return {"job_id": job_id}

    def _traces_dir_for_request(request: Request) -> Path:
        cfg = getattr(request.app.state, "cfg", None)
        if cfg is not None and hasattr(cfg, "traces_dir"):
            return Path(cfg.traces_dir)  # type: ignore[attr-defined]
        return Path("data/traces")

    @admin.get("/automation-jobs/record/{job_id}/trace")
    async def get_trace(job_id: str, request: Request, format: str = "json"):
        # Hỗ trợ cả ?format=json|md và path extension /trace.json /trace.md (spec)
        # FastAPI không match dấu chấm trong path param, nên extension truyền qua ?format hoặc suffix trong job_id
        fmt = (format or "json").lower().strip()
        # nếu job_id có đuôi .json/.md (do client gọi /trace.json), tách ra
        if job_id.endswith(".json"):
            job_id = job_id[:-5]
            fmt = "json"
        elif job_id.endswith(".md"):
            job_id = job_id[:-3]
            fmt = "md"
        if fmt not in ("json", "md"):
            fmt = "json"
        traces_dir = _traces_dir_for_request(request)
        # thử job["trace_path"] trước (đã persist), fallback glob
        job = await jobs.get(job_id)
        if job is not None:
            key = "trace_path" if fmt == "json" else "trace_md_path"
            p = job.get(key)
            if p:
                try:
                    pp = Path(p)
                    if pp.exists():
                        mt = "application/json" if fmt == "json" else "text/markdown; charset=utf-8"
                        return Response(content=pp.read_bytes(), media_type=mt)
                except Exception:
                    pass
        from .agents.trace_writer import find_trace

        f = find_trace(traces_dir, job_id, fmt)
        if f is not None:
            mt = "application/json" if fmt == "json" else "text/markdown; charset=utf-8"
            return Response(content=f.read_bytes(), media_type=mt)
        raise OpenAIError(404, "not_found", "Trace không tồn tại")

    # Persisted trace downloads in the automation job namespace.
    @admin.get("/automation-jobs/record/{job_id}/trace.json")
    async def get_trace_json(job_id: str, request: Request):
        return await get_trace(job_id, request, format="json")

    @admin.get("/automation-jobs/record/{job_id}/trace.md")
    async def get_trace_md(job_id: str, request: Request):
        return await get_trace(job_id, request, format="md")

    @admin.get("/automation-traces")
    async def list_traces(request: Request):
        traces_dir = _traces_dir_for_request(request)
        if not traces_dir.exists():
            return {"traces": [], "count": 0}
        # Duyệt cả thư mục con theo domain; name = đường dẫn tương đối (vd chat.z.ai/2026-11-02_14-30-05-x.md)
        files = sorted(
            (p for p in traces_dir.rglob("*") if p.is_file() and p.suffix in (".json", ".md")
             and not p.name.startswith(".")),
            key=lambda p: p.stat().st_mtime, reverse=True,
        )
        out = []
        for f in files:
            name = f.relative_to(traces_dir).as_posix()
            try:
                st = f.stat()
                out.append({"name": name, "size": st.st_size, "mtime": int(st.st_mtime * 1000)})
            except Exception:
                out.append({"name": name})
        return {"traces": out, "count": len(out)}

    @admin.get("/automation-jobs/integrate/{job_id}")
    async def integrate_status(job_id: str):
        job = await jobs.get(job_id)
        if not job:
            raise OpenAIError(404, "not_found", "Job không tồn tại")
        return job

    @admin.post("/automation-jobs/integrate/{job_id}/login-complete")
    async def integrate_login_complete(job_id: str, request: Request):
        try:
            return await jobs.complete_login(
                job_id, request.app.state.cfg, request.app.state.pool,
                request.app.state.router, request.app.state.login_manager)
        except jobs.JobNotFound:
            raise OpenAIError(404, "not_found", "Job không tồn tại")
        except jobs.InvalidJobState:
            raise OpenAIError(409, "invalid_job_state", "Job không chờ đăng nhập")
        except jobs.LoginSaveFailed:
            raise OpenAIError(500, "login_save_failed", "Không thể lưu session đăng nhập")
        except jobs.ContextResetFailed:
            raise OpenAIError(500, "context_reset_failed", "Không thể reset analyzer context")

    @admin.post("/automation-jobs/integrate/{job_id}/cancel")
    async def integrate_cancel(job_id: str, request: Request):
        try:
            return await jobs.cancel_job(job_id, request.app.state.login_manager)
        except jobs.JobNotFound:
            raise OpenAIError(404, "not_found", "Job không tồn tại")
        except jobs.InvalidJobState:
            raise OpenAIError(409, "invalid_job_state", "Không thể hủy job ở trạng thái này")

    @admin.post("/automation-jobs/record")
    async def record_start(body: RecordRequest, request: Request):
        cfg = request.app.state.cfg
        profile_row = await asyncio.to_thread(profiles.find, str(body.profile_id))
        if profile_row is None:
            raise OpenAIError(400, "invalid_profile", "Chọn một profile hợp lệ trước khi ghi thao tác.")
        forced = (body.slug or "").strip() or None
        if forced is not None and not re.fullmatch(r"[a-z0-9-]+", forced):
            raise OpenAIError(400, "invalid_slug", "slug chỉ gồm [a-z0-9-]")
        job_id = jobs.start_record(
            body.url, cfg, request.app.state.pool,
            router=request.app.state.router,
            login_manager=request.app.state.login_manager,
            publish_lock=request.app.state.recipe_publish_lock,
            profile={"id": profile_row["id"], "name": profile_row["name"]},
            forced_slug=forced,
        )
        applog.log(f"record: bắt đầu {body.url} (job={job_id}, profile={profile_row['name']}, slug={forced or '-'})")
        return {"job_id": job_id}

    @admin.post("/automation-jobs/record/{job_id}/segment")
    async def record_segment(job_id: str, body: RecordSegmentRequest):
        """Chuyển đoạn ghi: mỗi đoạn là một việc (chọn model / text / image / video)."""
        action = (body.action or "start").strip().lower()
        flow = (body.flow or "").strip() or None
        if action not in {"start", "stop"}:
            raise OpenAIError(400, "invalid_request_error", "action phải là 'start' hoặc 'stop'")
        # Không chặn theo danh sách có sẵn: người dùng ghi được đoạn cho flow tự
        # đặt tên (site có chế độ riêng), analyzer sẽ dựng `flows.<tên>` từ đó.
        if action == "start" and not flows.flow_name_ok(flow):
            raise OpenAIError(400, "invalid_flow",
                              f"tên flow không hợp lệ: {flow!r} — chữ thường, số và "
                              "gạch dưới, bắt đầu bằng chữ, tối đa 40 ký tự "
                              f"(có sẵn: {', '.join(flows.FLOW_KINDS)})")
        try:
            return await jobs.set_record_segment(job_id, flow, action)
        except jobs.JobNotFound:
            raise OpenAIError(404, "not_found", "Job không tồn tại")
        except jobs.InvalidJobState:
            raise OpenAIError(409, "invalid_job_state", "Job không ở trạng thái ghi thao tác")

    @admin.post("/automation-jobs/record/{job_id}/finish")
    async def record_finish(job_id: str, request: Request, analyze: bool = False):
        if analyze and not llm.configured(request.app.state.cfg):
            raise OpenAIError(503, "agent_not_configured",
                              "Chưa cấu hình LLM để sinh recipe. Chọn Lưu trace để phân tích bằng agent CLI.")
        try:
            return await jobs.finish_record(
                job_id, request.app.state.cfg, request.app.state.pool,
                request.app.state.router, request.app.state.login_manager, analyze=analyze)
        except jobs.JobNotFound:
            raise OpenAIError(404, "not_found", "Job không tồn tại")
        except jobs.InvalidJobState:
            raise OpenAIError(409, "invalid_job_state", "Job không ở trạng thái ghi thao tác")
        except jobs.ContextResetFailed:
            raise OpenAIError(500, "context_reset_failed", "Không thể reset context sau khi ghi")

    @admin.get("/automation-jobs/integrate/{job_id}/log")
    async def integrate_log(job_id: str):
        async def gen():
            cursor = 0
            while True:
                job = await jobs.get(job_id)
                if not job:
                    yield "event: error\ndata: job not found\n\n"
                    return
                while cursor < len(job["log"]):
                    line = job["log"][cursor]
                    cursor += 1
                    yield f"data: {line}\n\n"
                if job["status"] in jobs.TERMINAL_STATUSES:
                    yield f"event: done\ndata: {job['status']}\n\n"
                    return
                await asyncio.sleep(0.5)

        return StreamingResponse(gen(), media_type="text/event-stream")

    @admin.get("/profiles")
    async def profile_list(request: Request):
        cfg = request.app.state.cfg
        pool_ = request.app.state.pool
        items = await asyncio.to_thread(profiles.list_profiles)
        open_now = set(pool_.open_profiles)
        for item in items:
            item["open"] = item["name"] in open_now
            item["tabs"] = pool_.tab_count(item["name"])
        return {"profiles": items, "mode": cfg.browser_profile_mode,
                "profiles_dir": str(cfg.profiles_dir),
                "max_profiles": cfg.pool_max_profiles,
                "persisted": store.default() is not None}

    def _need_store() -> None:
        if store.default() is None:
            raise OpenAIError(503, "store_unavailable",
                              "Kho dữ liệu chưa mở nên chưa quản lý được profile.")

    async def _profile_or_404(ident: str) -> dict:
        row = await asyncio.to_thread(profiles.find, ident)
        if row is None:
            _need_store()
            raise OpenAIError(404, "not_found", f"Profile '{ident}' không tồn tại")
        return row

    async def _apply_mode_switch(pool_, name: str, updated: dict | None) -> None:
        """Đổi chế độ Scrapling của một profile ĐANG MỞ thì phải mở lại mới có tác dụng.

        Đăng nhập không mất: session mới nhận đúng `user_data_dir` cũ nên toàn bộ
        cookie/localStorage đi theo. Chỉ đóng khi profile đang rảnh — cắt ngang
        một request đang stream chỉ để đổi chế độ là đánh đổi tệ, và pool tự mở
        lại bằng chế độ mới ngay lần dùng kế tiếp.
        """
        if not updated:
            return
        running = pool_.launched_mode(name)
        if running is None:
            return
        wanted = normalize_mode(updated.get("scrapling_mode"), pool_.mode)
        if running == wanted:
            return
        if pool_.profile_busy(name):
            applog.log(f"profile: '{name}' đổi chế độ {running} -> {wanted} nhưng đang "
                       "chạy request — mở lại bằng chế độ mới khi rảnh", "warn")
            return
        await pool_.drop_profile(name)
        applog.log(f"profile: '{name}' đổi chế độ {running} -> {wanted}, đã đóng để mở lại "
                   "bằng chế độ mới (giữ nguyên đăng nhập, cùng user_data_dir)")

    @admin.post("/profiles")
    async def profile_create(body: ProfileCreateRequest, request: Request):
        _need_store()
        try:
            row = await asyncio.to_thread(
                profiles.create, (body.name or "").strip().lower(),
                request.app.state.cfg.profiles_dir, body.model_dump(exclude_none=True))
        except ValueError as error:
            raise OpenAIError(400, "invalid_profile", str(error))
        applog.log(f"profile: tạo '{row['name']}'")
        return row

    @admin.post("/profiles/{ident}/clone")
    async def profile_clone(ident: str, body: ProfileCloneRequest, request: Request):
        """Bản sao đầy đủ của một profile: thư mục Chromium + account đã khai báo.

        Dùng khi muốn thử chế độ Scrapling khác (stealthy / dynamic) mà vẫn
        giữ đường lui. Đổi thẳng `scrapling_mode` bằng PATCH cũng không mất đăng nhập —
        cùng một `user_data_dir` — nên clone chỉ cần khi không muốn đụng bản gốc.
        """
        cfg = request.app.state.cfg
        pool_ = request.app.state.pool
        row = await _profile_or_404(ident)
        # Copy trong lúc Chromium đang ghi ra bản sao mất cookie. Không tự đóng
        # hộ: đóng profile là đá người dùng ra khỏi cửa sổ họ đang đăng nhập.
        if row["name"] in set(pool_.open_profiles):
            raise OpenAIError(409, "profile_open",
                              f"Profile '{row['name']}' đang mở. Bấm Đóng rồi nhân bản lại — "
                              "copy thư mục Chromium khi nó còn chạy sẽ ra bản sao hỏng.")
        try:
            created = await asyncio.to_thread(
                profiles.clone, row["id"], (body.name or "").strip().lower(),
                cfg.profiles_dir, body.model_dump(exclude_none=True))
        except ValueError as error:
            raise OpenAIError(400, "invalid_profile", str(error))
        except profiles.ProfileLocked as error:
            raise OpenAIError(409, "profile_locked", str(error))
        except OSError as error:
            raise OpenAIError(500, "clone_failed",
                              f"Không copy được thư mục profile: {error}")
        if created is None:
            _need_store()
            raise OpenAIError(404, "not_found", f"Profile '{ident}' không tồn tại")
        applog.log(f"profile: nhân bản '{row['name']}' -> '{created['name']}'")
        return created

    async def _capture_state(request: Request, row: dict) -> dict:
        """storage_state của một profile, đọc từ chính browser của nó.

        Profile đang mở thì đọc luôn; chưa mở thì mở ẩn, đọc xong đóng lại. Phải
        qua browser vì cookie trong `user_data_dir` bị mã hoá theo máy.
        """
        from dataclasses import replace

        cfg = request.app.state.cfg
        pool_ = request.app.state.pool
        name = row["name"]
        ctx = pool_.open_context(name)
        opened_here = False
        if ctx is None:
            profile = await asyncio.to_thread(profiles.ensure_profile, name, cfg.profiles_dir)
            try:
                ctx = await pool_.context_for_profile(replace(profile, headless=True))
            except BrowserModeError:
                # `fetcher` không có browser: thứ nó có chỉ là state chờ seed.
                return await asyncio.to_thread(profiles.unseeded_state, row["id"])
            except profiles.ProfileLocked as error:
                raise OpenAIError(409, "profile_locked", str(error))
            except Exception as error:
                raise OpenAIError(500, "export_failed",
                                  f"Không mở được profile '{name}' để đọc đăng nhập: {error}")
            opened_here = True
        try:
            try:
                return await ctx.storage_state(indexed_db=True)
            except TypeError:
                return await ctx.storage_state()
        except Exception as error:
            raise OpenAIError(500, "export_failed",
                              f"Không đọc được đăng nhập của profile '{name}': {error}")
        finally:
            # Chỉ đóng thứ chính mình mở, và chỉ khi chưa có request nào chen vào dùng.
            if opened_here and not pool_.profile_busy(name):
                await pool_.drop_profile(name)

    @admin.post("/profiles/{ident}/export")
    async def profile_export(ident: str, request: Request):
        """Gói profile mang sang máy khác: cấu hình + account + đăng nhập.

        Kết quả chứa cookie phiên ở dạng đọc được — ai cầm file là vào được các
        tài khoản đó, nên chỉ trả qua admin API và không ghi ra đĩa ở server.
        """
        row = await _profile_or_404(ident)
        bundle = await asyncio.to_thread(profiles.export_bundle, row["id"])
        bundle["storage_state"] = await _capture_state(request, row)
        applog.log(f"profile: xuất '{row['name']}' ({len(bundle['accounts'])} account, "
                   f"{len(bundle['storage_state'].get('cookies') or [])} cookie)", "warn")
        return bundle

    @admin.post("/profiles/remote-list")
    async def profile_remote_list(body: ProfileRemoteListRequest):
        """Profile đang có ở một chat2api khác — để chọn cái cần kéo về."""
        data = await _remote_json("GET", body.remote_url, body.remote_api_key, "/admin/profiles")
        return {"profiles": [
            {"name": item.get("name"), "scrapling_mode": item.get("scrapling_mode"),
             "accounts": [{"host": a.get("host"), "label": a.get("label")}
                          for a in item.get("accounts") or [] if isinstance(a, dict)]}
            for item in data.get("profiles") or [] if isinstance(item, dict)]}

    @admin.post("/profiles/import")
    async def profile_import(body: ProfileImportRequest, request: Request):
        """Nhập profile từ file đã xuất, hoặc kéo thẳng từ chat2api ở máy khác."""
        _need_store()
        bundle = body.bundle
        origin = "file"
        if bundle is None:
            remote_profile = body.remote_profile.strip()
            if not remote_profile:
                raise OpenAIError(400, "invalid_import",
                                  "Cần file profile đã xuất, hoặc địa chỉ máy nguồn kèm tên profile.")
            from urllib.parse import quote

            bundle = await _remote_json(
                "POST", body.remote_url, body.remote_api_key,
                f"/admin/profiles/{quote(remote_profile, safe='')}/export")
            origin = body.remote_url.strip()
        try:
            created = await asyncio.to_thread(
                profiles.import_bundle, bundle, request.app.state.cfg.profiles_dir, body.name)
        except ValueError as error:
            raise OpenAIError(400, "invalid_profile", str(error))
        info = created["imported"]
        applog.log(f"profile: nhập '{created['name']}' từ {origin} "
                   f"({info['accounts']} account, {info['cookies']} cookie)")
        return created

    @admin.patch("/profiles/{ident}")
    async def profile_update(ident: str, body: ProfileUpdateRequest, request: Request):
        row = await _profile_or_404(ident)
        if body.name is not None and body.name.strip() != row["name"]:
            # Tên profile LÀ tên thư mục Chromium đang giữ mọi đăng nhập của nó.
            # Đổi tên phải kéo theo di chuyển thư mục và nhả khoá pid, nên nói
            # thẳng là không làm chứ không lặng lẽ bỏ qua.
            raise OpenAIError(400, "rename_unsupported",
                              "Không đổi tên profile được. Tạo profile mới rồi đăng nhập lại.")
        try:
            updated = await asyncio.to_thread(profiles.update, row["id"],
                                              body.model_dump(exclude_none=True))
        except ValueError as error:
            raise OpenAIError(400, "invalid_profile", str(error))
        applog.log(f"profile: cập nhật '{row['name']}'")
        await _apply_mode_switch(request.app.state.pool, row["name"], updated)
        return updated

    @admin.delete("/profiles/{ident}")
    async def profile_delete(ident: str, request: Request, purge: bool = False):
        row = await _profile_or_404(ident)
        # Kiểm tra TRƯỚC khi đóng browser: từ chối xoá mà vẫn đá người dùng ra
        # khỏi phiên đang chạy thì tệ hơn là không làm gì cả.
        used = await asyncio.to_thread(profiles.blockers, row["id"])
        if used:
            raise OpenAIError(
                409, "profile_in_use",
                f"Xoá profile '{row['name']}' sẽ làm hỏng recipe: {', '.join(used)} — "
                "recipe ghim thẳng profile này, hoặc đây là account cuối cùng còn bật "
                "của domain nó dùng. Bỏ ghim, hoặc thêm account khác cho domain đó, "
                "rồi xoá lại.")
        await request.app.state.pool.drop_profile(row["name"])
        try:
            await asyncio.to_thread(profiles.delete, row["id"], remove_dir=purge)
        except profiles.ProfileInUse as error:
            raise OpenAIError(409, "profile_in_use", str(error))
        except profiles.ProfileLocked as error:
            raise OpenAIError(409, "profile_locked", str(error))
        applog.log(f"profile: xóa '{row['name']}'" + (" kèm thư mục" if purge else ""), "warn")
        return {"ok": True}

    @admin.post("/profiles/{ident}/open")
    async def profile_open(ident: str, request: Request, body: ProfileOpenRequest):
        """Mở cửa sổ profile để người dùng tự đăng nhập thêm domain (§6.1)."""
        from dataclasses import replace

        cfg = request.app.state.cfg
        pool_ = request.app.state.pool
        row = await _profile_or_404(ident)
        profile = await asyncio.to_thread(profiles.ensure_profile, row["name"], cfg.profiles_dir)
        if profile is None:
            _need_store()
            raise OpenAIError(404, "not_found", f"Profile '{ident}' không tồn tại")
        # Profile đang chạy nền (headless) thì giữ nguyên tiến trình đó — mở lại
        # headed sẽ đụng khoá user_data_dir. Live view vẫn xem được tab.
        reused = pool_.open_context(profile.name) is not None
        tab_key = re.sub(r"[^a-zA-Z0-9_-]", "", body.tab_key.strip())[:80]
        manual_slug = f"{MANUAL_SLUG}-{tab_key}" if tab_key else MANUAL_SLUG
        try:
            page = await pool_.page_for(replace(profile, headless=False), manual_slug)
        except profiles.ProfileLocked as error:
            raise OpenAIError(409, "profile_locked", str(error))
        except BrowserModeError as error:
            raise OpenAIError(400, "no_browser_mode", str(error))
        except Exception as error:
            applog.log(f"profile: không mở được '{profile.name}': {error}", "error")
            raise OpenAIError(500, "profile_open_failed",
                              f"Không mở được profile '{profile.name}': {error}")
        target = body.url.strip()
        if target:
            try:
                await page.goto(target, wait_until="domcontentloaded", timeout=30000)
            except Exception as error:
                applog.log(f"profile: '{profile.name}' không tới được {target}: {error}", "warn")
        applog.log(f"profile: mở cửa sổ '{profile.name}'")
        # `headless: true` ⇒ profile đã chạy nền từ trước nên không có cửa sổ nào
        # hiện ra; client phải bảo người dùng đóng profile rồi mở lại.
        return {"ok": True, "profile": profile.name,
                "headless": reused and bool(row["headless"])}

    @admin.post("/profiles/{ident}/detect")
    async def profile_detect(ident: str, request: Request):
        """Domain profile này còn đăng nhập nhưng chưa khai báo account (§6.1)."""
        row = await _profile_or_404(ident)
        ctx = request.app.state.pool.open_context(row["name"])
        if ctx is None:
            raise OpenAIError(409, "profile_not_open",
                              f"Profile '{row['name']}' chưa mở. Bấm Mở rồi dò lại.")
        try:
            cookies = await ctx.cookies()
        except Exception as error:
            raise OpenAIError(500, "detect_failed", f"Không đọc được cookie: {error}")
        known = {item["host"] for item in await asyncio.to_thread(profiles.accounts_of, row["id"])}
        hosts = accounts.session_hosts(cookies)
        return {"profile": row["name"], "known": sorted(known),
                "suggested": [host for host in hosts if host not in known]}

    @admin.post("/profiles/{ident}/accounts")
    async def profile_add_account(ident: str, body: ProfileAccountRequest):
        """Khai báo "profile này đã đăng nhập domain kia" — nút thêm-luôn."""
        row = await _profile_or_404(ident)
        host = body.domain.strip().lower()
        if not accounts.valid_domain(host):
            raise OpenAIError(400, "invalid_domain", "Domain không hợp lệ")
        label = (body.label or "").strip() or "main"
        if not accounts.valid_name(label):
            raise OpenAIError(400, "invalid_account_name",
                              "Nhãn account chỉ được gồm chữ thường, số và dấu -")
        item = await asyncio.to_thread(profiles.add_account, row["id"], host, label)
        applog.log(f"account: gắn {host}/{label} vào profile '{row['name']}'")
        return {"ok": True, "account": item}

    @admin.post("/profiles/{ident}/accounts/cookie")
    async def profile_add_cookie_account(ident: str, body: ProfileCookieAccountRequest,
                                         request: Request):
        """Nhập account bằng cookie dán từ DevTools/cookie-editor.

        Cookie được ghi thành storage_state và seed vào profile ở lần mở kế tiếp;
        profile đang mở thì phải đóng rồi mở lại mới nhận.
        """
        row = await _profile_or_404(ident)
        host = body.domain.strip().lower()
        if not accounts.valid_domain(host):
            raise OpenAIError(400, "invalid_domain", "Domain không hợp lệ")
        label = (body.label or "").strip() or "main"
        if not accounts.valid_name(label):
            raise OpenAIError(400, "invalid_account_name",
                              "Nhãn account chỉ được gồm chữ thường, số và dấu -")
        try:
            item = await asyncio.to_thread(
                profiles.import_cookie_account, row["id"], host, label, body.cookie,
                cfg.recipes_dir, body.cookie_name.strip(), body.local_storage)
        except ValueError as error:
            raise OpenAIError(400, "invalid_cookie", str(error))
        # Không log giá trị cookie — chỉ số lượng và hạn.
        applog.log(f"account: nhập cookie {host}/{label} vào profile '{row['name']}' "
                   f"({(item or {}).get('cookies', 0)} cookie)")
        reopen = request.app.state.pool.open_context(row["name"]) is not None
        return {"ok": True, "account": item, "reopen_required": reopen}

    @admin.delete("/profiles/{ident}/accounts/{account_id}")
    async def profile_remove_account(ident: str, account_id: int):
        row = await _profile_or_404(ident)
        acc = await asyncio.to_thread(
            lambda: store.default().connection().execute(
                "SELECT id, domain_id, label FROM account WHERE id = ? AND profile_id = ?",
                (int(account_id), int(row["id"]))).fetchone() if store.default() else None)
        if acc is None:
            raise OpenAIError(404, "not_found", f"Account {account_id} không thuộc profile này")
        blockers = await asyncio.to_thread(profiles.account_blockers, int(account_id))
        if blockers:
            raise OpenAIError(
                409, "account_in_use",
                f"Xoá account này sẽ làm recipe mất đăng nhập: {', '.join(blockers)} — "
                "thêm account khác cho domain đó trước.")
        ok = await asyncio.to_thread(profiles.remove_account, int(account_id))
        if not ok:
            raise OpenAIError(404, "not_found", f"Account {account_id} không tồn tại")
        host = ""
        try:
            drow = store.default().connection().execute(
                "SELECT host FROM domain WHERE id = ?", (int(acc["domain_id"]),)).fetchone()
            host = drow["host"] if drow else ""
        except Exception:
            pass
        applog.log(f"account: gỡ {host}/{acc['label']} khỏi profile '{row['name']}'", "warn")
        return {"ok": True}

    @admin.delete("/domains/{host}/profiles/{ident}")
    async def domain_remove_profile(host: str, ident: str):
        host = host.strip().lower()
        if not accounts.valid_domain(host):
            raise OpenAIError(400, "invalid_domain", "Domain không hợp lệ")
        prof = await _profile_or_404(ident)
        db = store.default()
        if db is None:
            _need_store()
        dom = await asyncio.to_thread(
            lambda: db.connection().execute("SELECT id FROM domain WHERE host = ?", (host,)).fetchone())
        if dom is None:
            raise OpenAIError(404, "not_found", f"Domain '{host}' không tồn tại")
        did = int(dom["id"])
        rows = await asyncio.to_thread(
            lambda: db.connection().execute(
                "SELECT id, label FROM account WHERE domain_id = ? AND profile_id = ? AND disabled = 0",
                (did, int(prof["id"]))).fetchall())
        if not rows:
            raise OpenAIError(404, "not_found", f"Profile '{prof['name']}' chưa gắn domain '{host}'")
        blockers = []
        for r in rows:
            blockers.extend(await asyncio.to_thread(profiles.account_blockers, int(r["id"])))
        blockers = sorted(set(blockers))
        if blockers:
            raise OpenAIError(
                409, "account_in_use",
                f"Gỡ profile này khỏi '{host}' sẽ làm recipe mất đăng nhập: {', '.join(blockers)} — "
                "thêm account khác cho domain đó trước.")
        for r in rows:
            await asyncio.to_thread(profiles.remove_account, int(r["id"]))
        applog.log(f"account: gỡ profile '{prof['name']}' khỏi domain '{host}'", "warn")
        return {"ok": True}

    # ----------------------------------------------------------- Google

    def _google_error(error: Exception) -> OpenAIError:
        from .google_auth import GoogleBusy

        if isinstance(error, OpenAIError):
            return error
        if isinstance(error, GoogleBusy):
            return OpenAIError(409, "profile_busy", str(error))
        if isinstance(error, profiles.ProfileLocked):
            return OpenAIError(409, "profile_locked", str(error))
        if isinstance(error, BrowserModeError):
            return OpenAIError(400, "no_browser_mode", str(error))
        return OpenAIError(500, "google_failed", f"Thao tác Google thất bại: {error}")

    @admin.get("/google")
    async def google_list():
        from . import google_auth

        return {"identities": await asyncio.to_thread(google_auth.list_identities)}

    @admin.post("/google/run")
    async def google_run_all(request: Request):
        """Chạy ngay một vòng watchdog (không chờ tới chu kỳ kế tiếp)."""
        try:
            results = await request.app.state.google.run_all()
        except Exception as error:
            raise _google_error(error)
        return {"results": results}

    @admin.get("/profiles/{ident}/google")
    async def google_get(ident: str, request: Request):
        from . import google_auth

        row = await _profile_or_404(ident)
        item = await asyncio.to_thread(google_auth.get_identity, row["id"])
        return {"profile": row["name"], "identity": item,
                "waiting": request.app.state.google.waiting(row["id"])}

    @admin.put("/profiles/{ident}/google")
    async def google_save(ident: str, body: GoogleIdentityRequest):
        from . import google_auth

        _need_store()
        row = await _profile_or_404(ident)
        try:
            item = await asyncio.to_thread(google_auth.save_identity, row["id"],
                                           body.model_dump(exclude_none=True))
        except ValueError as error:
            raise OpenAIError(400, "invalid_google_identity", str(error))
        applog.log(f"google: lưu tài khoản {item['email'] or '(trống)'} cho profile '{row['name']}'")
        return {"profile": row["name"], "identity": item}

    @admin.delete("/profiles/{ident}/google")
    async def google_delete(ident: str):
        from . import google_auth

        row = await _profile_or_404(ident)
        ok = await asyncio.to_thread(google_auth.delete_identity, row["id"])
        if ok:
            applog.log(f"google: xoá tài khoản Google của profile '{row['name']}'", "warn")
        return {"ok": ok}

    @admin.post("/profiles/{ident}/google/check")
    async def google_check(ident: str, request: Request):
        row = await _profile_or_404(ident)
        try:
            item = await request.app.state.google.check(row)
        except Exception as error:
            raise _google_error(error)
        return {"profile": row["name"], "identity": item}

    @admin.post("/profiles/{ident}/google/login")
    async def google_login(ident: str, body: GoogleLoginRequest, request: Request):
        """Kiểm tra rồi tự đăng nhập Google nếu rớt. `headed=true` mở cửa sổ và,
        khi Google đòi xác minh, giữ cửa sổ chờ người dùng làm xong ở nền."""
        row = await _profile_or_404(ident)
        try:
            item = await request.app.state.google.login(row, headed=body.headed)
        except Exception as error:
            raise _google_error(error)
        return {"profile": row["name"], "identity": item}

    @admin.post("/profiles/{ident}/google/sites")
    async def google_sites(ident: str, body: GoogleSitesRequest, request: Request):
        """Đăng nhập lần lượt các web bằng nút "Continue with Google"."""
        row = await _profile_or_404(ident)
        targets = [t.strip() for t in body.targets if t and t.strip()]
        if not targets:
            raise OpenAIError(400, "invalid_request_error", "Chưa chọn web nào")
        label = (body.label or "").strip().lower()
        if label and not accounts.valid_name(label):
            raise OpenAIError(400, "invalid_account_name",
                              "Nhãn account chỉ được gồm chữ thường, số và dấu -")
        try:
            results = await request.app.state.google.sites(
                row, targets, headed=body.headed, register=body.add_account, label=label,
                clear_data=body.clear_data, first_account=body.first_account)
        except Exception as error:
            raise _google_error(error)
        return {"profile": row["name"], "results": results}

    @admin.post("/profiles/{name}/close")
    async def profile_close(name: str, request: Request):
        closed = await request.app.state.pool.drop_profile(name)
        if closed:
            applog.log(f"profile: đã đóng '{name}'")
        return {"ok": True, "closed": closed}

    @admin.get("/sessions")
    async def session_list(request: Request, q: str = "", model: str = "", archived: bool = False,
                           limit: int = 100, site: str = ""):
        if site:
            from .automation.websites import history_slugs, site_for_id
            manifest = site_for_id(site, request.app.state.router)
            slugs = await asyncio.to_thread(history_slugs, manifest)
            items = await asyncio.to_thread(sessions.list_sessions, q, model, archived, limit,
                                            recipe_slugs=slugs)
        else:
            items = await asyncio.to_thread(sessions.list_sessions, q, model, archived, limit)
        return {"sessions": items, "persisted": store.default() is not None}

    @admin.delete("/sessions")
    async def sessions_delete(body: SessionDeleteRequest):
        ids = None if body.all else body.ids or []
        deleted = await asyncio.to_thread(sessions.delete_sessions, ids)
        return {"ok": True, "deleted": deleted}

    @admin.get("/sessions/{session_id}")
    async def session_detail(session_id: str):
        item = await asyncio.to_thread(sessions.get_session, session_id)
        if item is None:
            raise OpenAIError(404, "not_found", "Session không tồn tại")
        db = store.default()
        if db is not None:
            def context():
                rows = db.query("SELECT account_id,project_id,generation,successes,busy_operation "
                                "FROM automation_session WHERE id=?", (session_id,))
                return dict(rows[0]) if rows else None
            item["automation"] = await asyncio.to_thread(context)
        return item

    @admin.get("/sessions/{session_id}/attachments/{attachment_id}")
    async def session_attachment(session_id: str, attachment_id: int):
        found = await asyncio.to_thread(sessions.attachment_file, session_id, attachment_id)
        if found is None:
            raise OpenAIError(404, "not_found", "File đính kèm không tồn tại")
        path, mime, name = found
        return FileResponse(path, media_type=mime or "application/octet-stream", filename=name,
                            content_disposition_type="inline")

    @admin.patch("/sessions/{session_id}")
    async def session_update(session_id: str, body: SessionUpdateRequest):
        values = body.model_dump(exclude_none=True)
        item = await asyncio.to_thread(sessions.update_session, session_id, values)
        if item is None:
            raise OpenAIError(404, "not_found", "Session không tồn tại")
        return item

    @admin.delete("/sessions/{session_id}")
    async def session_delete(session_id: str):
        if not await asyncio.to_thread(sessions.delete_session, session_id):
            raise OpenAIError(404, "not_found", "Session không tồn tại")
        return {"ok": True}

    @admin.post("/sessions/{session_id}/fork")
    async def session_fork(session_id: str, body: SessionForkRequest):
        item = await asyncio.to_thread(sessions.fork_session, session_id, body.up_to_seq)
        if item is None:
            raise OpenAIError(404, "not_found", "Session không tồn tại")
        return item

    @admin.post("/sessions/{session_id}/open")
    async def session_open(session_id: str, request: Request):
        """Mở lại hội thoại của session trong đúng profile đã chạy nó.

        Khác việc dán link vào browser thường: chỉ profile này mới có đăng nhập
        đã tạo ra hội thoại đó, mở chỗ khác chỉ thấy trang đăng nhập.
        """
        from dataclasses import replace

        cfg = request.app.state.cfg
        item = await asyncio.to_thread(sessions.get_session, session_id)
        if item is None:
            raise OpenAIError(404, "not_found", "Session không tồn tại")
        url = (item.get("site_conversation_url") or "").strip()
        if not url:
            raise OpenAIError(409, "no_conversation_url",
                              "Session này chưa ghi được link hội thoại trên site nguồn.")
        profile_name = item.get("profile_name")
        if not profile_name:
            raise OpenAIError(409, "no_profile",
                              "Session này không gắn với profile nào để mở lại.")
        profile = await asyncio.to_thread(profiles.ensure_profile, profile_name,
                                          cfg.profiles_dir)
        if profile is None:
            _need_store()
            raise OpenAIError(404, "not_found", f"Profile '{profile_name}' không tồn tại")
        pool_ = request.app.state.pool
        try:
            page = await pool_.page_for(replace(profile, headless=False),
                                        f"{MANUAL_SLUG}-session-{session_id[:12]}")
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        except profiles.ProfileLocked as error:
            raise OpenAIError(409, "profile_locked", str(error))
        except Exception as error:
            applog.log(f"session: không mở được {url} trong '{profile_name}': {error}", "error")
            raise OpenAIError(500, "session_open_failed", str(error))
        applog.log(f"session: mở lại {url} trong profile '{profile_name}'")
        return {"ok": True, "profile": profile_name, "url": url}

    @admin.get("/sessions/{session_id}/export")
    async def session_export(session_id: str, format: str = "md"):
        if format not in {"md", "html", "json", "jsonl"}:
            raise OpenAIError(400, "invalid_format", "Format phải là md, html, json hoặc jsonl")
        result = await asyncio.to_thread(sessions.export_session, session_id, format)
        if result is None:
            raise OpenAIError(404, "not_found", "Session không tồn tại")
        content, media_type = result
        suffix = "md" if format == "md" else format
        return Response(
            content=content, media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="session-{session_id[:8]}.{suffix}"'},
        )

    @admin.get("/logs")
    async def get_logs(after: int = 0, limit: int = 200):
        # Đường poll nóng: ring buffer trong RAM, `after` là cursor.
        return {"entries": applog.since(after, limit)}

    @admin.get("/logs/history")
    async def get_log_history(level: str = "", source: str = "", q: str = "",
                              before: int = 0, limit: int = 200):
        # Đường tra cứu: đọc bảng app_log nên thấy được cả log trước lần restart
        # gần nhất. `before` là id để phân trang lùi. Rỗng khi chưa mở được kho.
        entries = await asyncio.to_thread(applog.history, level, source, q, before, limit)
        return {"entries": entries, "persisted": store.default() is not None}

    @admin.get("/automations")
    async def automations(request: Request, site: str = ""):
        from .providers.browser_recipe import BrowserRecipe as BR

        rt = request.app.state.router
        if site:
            from .automation.websites import site_for_id
            manifest = site_for_id(site, rt)
        else:
            manifest = None
        out = []
        for slug, provider in sorted(rt.providers.items()):
            if slug == "combo":
                continue
            if not isinstance(provider, BR):
                continue
            if manifest is not None and not manifest.accepts_url(provider.url):
                continue
            entry = {"slug": slug,
                    "models": [m.id.split("/", 1)[1] for m in provider.models()],
                    "unhealthy": rt.is_unhealthy(slug),
                    "type": type(provider).__name__}
            entry["accounts"] = provider.account_count
            entry["account_names"] = provider.account_names
            entry["trial"] = provider.trial_status
            entry["domain"] = provider.domain
            entry["url"] = provider.url
            entry["loaded"] = True
            out.append(entry)
        # Stored/disabled/custom configurations must remain visible even when
        # there is no executable provider. Do not silently enable or overwrite
        # them merely because the operator opened a workspace.
        db = store.default()
        if db:
            loaded = {entry["slug"] for entry in out}
            for row in db.query("SELECT slug,url,enabled FROM recipe WHERE kind='browser' ORDER BY slug"):
                if row["slug"] in loaded or (manifest and not manifest.accepts_url(row["url"])):
                    continue
                out.append({"slug": row["slug"], "url": row["url"], "models": [],
                            "unhealthy": False, "type": "StoredAutomation", "loaded": False,
                            "enabled": bool(row["enabled"]), "accounts": 0, "account_names": []})
        return out

    @admin.post("/automations")
    async def create_recipe(body: RecipeManualSpec, request: Request):
        """Tạo recipe thủ công (không qua analyzer AI) — người dùng tự khai CSS
        selector, dùng khi site quá lạ hoặc analyzer đoán selector sai."""
        import yaml

        from .providers.browser_recipe import validate_recipe as _validate_recipe

        slug = body.slug.strip().lower()
        if not re.fullmatch(r"[a-z0-9-]+", slug) or slug in {"gemini", "openai"}:
            raise OpenAIError(400, "invalid_slug",
                              "Slug chỉ gồm chữ thường, số và dấu -, không trùng tên hệ thống")
        cfg = request.app.state.cfg
        target = cfg.recipes_dir / slug
        if target.exists():
            raise OpenAIError(409, "slug_taken", f"Slug '{slug}' đã tồn tại")
        recipe = body.to_recipe_dict()
        recipe["slug"] = slug
        errs = _validate_recipe(recipe)
        if errs:
            raise OpenAIError(400, "invalid_recipe", "; ".join(errs))
        async with request.app.state.recipe_publish_lock:
            target.mkdir(parents=True, exist_ok=True)
            (target / "recipe.yaml").write_text(
                yaml.safe_dump(recipe, allow_unicode=True, sort_keys=False), encoding="utf-8")
            request.app.state.router.reload()
        applog.log(f"recipe: tạo thủ công {slug}")
        return {"ok": True, "slug": slug}

    @admin.post("/automations/test")
    async def test_recipe(body: RecipeTestRequest, request: Request):
        """Chạy thử một prompt cố định qua recipe CHƯA lưu, để người dùng biết
        selector đúng hay sai trước khi bấm tạo (form thủ công không có bước
        round-trip tự sửa như analyzer AI)."""
        from .providers.browser_recipe import validate_recipe as _validate_recipe

        recipe = body.to_recipe_dict()
        errs = _validate_recipe({**recipe, "slug": recipe.get("slug") or "test"})
        if errs:
            raise OpenAIError(400, "invalid_recipe", "; ".join(errs))
        return await run_recipe_trial(request.app.state.cfg, request.app.state.pool,
                                      recipe, body.headed, body.flow, body.test_prompt,
                                      body.model)

    @admin.post("/automations/analyze")
    async def analyze_recipe(body: RecipeAnalyzeRequest, request: Request):
        """Phân tích URL bằng AI và trả về recipe chưa lưu — dùng để auto-fill
        vào form chi tiết. Không ghi đĩa, không thử round-trip."""
        from urllib.parse import urlparse

        parsed = urlparse(body.url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise OpenAIError(400, "invalid_url", "URL không hợp lệ")
        cfg = request.app.state.cfg
        if not llm.configured(cfg):
            raise OpenAIError(503, "agent_not_configured",
                              "Đặt AGENT_LLM_BASE_URL, AGENT_LLM_API_KEY, AGENT_LLM_MODEL "
                              "để dùng tính năng phân tích AI.")
        # Người dùng chọn profile để AI thấy DOM SAU đăng nhập, nên analyzer phải
        # chạy thẳng trong persistent context của profile đó. Không lấy được
        # đăng nhập qua `account.storage_state_path`: cột đó bị xoá ngay sau lần
        # seed đầu (`profiles.clear_seed`), tức đúng những profile đã dùng thật
        # thì lại không có file để mượn.
        pool_profile = None
        if body.profile_id is not None:
            row = await asyncio.to_thread(profiles.find, str(body.profile_id))
            if row is None:
                raise OpenAIError(400, "invalid_profile", "Profile không tồn tại")
            pool_profile = await asyncio.to_thread(profiles.get_profile, row["name"])
            if pool_profile is None:
                raise OpenAIError(400, "invalid_profile", "Profile không mở được")
        from .agents.analyzer import analyze_preview

        log_lines: list[str] = []

        def _log(line: str) -> None:
            log_lines.append(line)

        key = f"__analyze_preview__{uuid.uuid4().hex[:8]}"
        try:
            result = await analyze_preview(
                body.url, request.app.state.pool, cfg, _log,
                analyze_key=key, headed=body.headed, profile=pool_profile)
        except llm.LlmError as error:
            raise llm_upstream_error(error) from error
        except profiles.ProfileLocked as error:
            raise OpenAIError(409, "profile_locked", str(error)) from error
        finally:
            try:
                await request.app.state.pool.drop(key)
            except Exception:
                pass
        if result.get("status") == "login_required":
            return {"status": "login_required", "hint": result.get("hint", ""), "log": log_lines}
        if result.get("status") != "ok":
            raise OpenAIError(500, "analyze_failed",
                              result.get("error") or result.get("hint") or "Phân tích thất bại")
        return {"status": "ok", "recipe": result["recipe"], "notes": result.get("notes", ""),
                "log": log_lines, "slug": result.get("slug", "")}

    @admin.post("/automations/discover-models")
    async def discover_recipe_models(body: RecipeModelDiscoveryRequest, request: Request):
        """Chủ động mở trang và dò model controls; không chạy trong tải trang nền."""
        from urllib.parse import urlparse

        from .providers.browser_recipe import discover_models

        parsed = urlparse(body.url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise OpenAIError(400, "invalid_url", "URL không hợp lệ")
        key = f"__discover_models__{uuid.uuid4().hex}"
        context = await request.app.state.pool.context_for(key, headed=body.headed)
        page = await context.new_page()
        try:
            await page.goto(body.url, wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(1200)
            found = await discover_models(page)
            method = "dom"
            before_action = ""
            # Nhiều site chỉ render options sau khi mở nút Model.
            if not found:
                trigger = page.get_by_role("button", name=re.compile(
                    r"model|modèle|mô hình|模型", re.IGNORECASE)).first
                if await trigger.count() and await trigger.is_visible():
                    trigger_selector = await trigger.evaluate(
                        """el => el.id ? '#' + CSS.escape(el.id) : [
                          'aria-label', 'data-testid'
                        ].map(name => el.getAttribute(name) ?
                          `${el.tagName.toLowerCase()}[${name}=${JSON.stringify(el.getAttribute(name))}]`
                          : '').find(Boolean) || 'button'""")
                    await trigger.click()
                    await page.wait_for_timeout(300)
                    before_action = f"click:{trigger_selector}"
                    found = await discover_models(page, before_action)
            # Site dùng tên nút lạ hoặc custom control thường thoát khỏi heuristic.
            # Khi đã cấu hình Agent LLM, nhờ agent đọc DOM và mở picker có kiểm soát.
            if not found and llm.configured(request.app.state.cfg):
                from .agents import model_discovery

                found = await model_discovery.discover(
                    page, request.app.state.cfg, before_action=before_action)
                method = "agent" if found else method
            return {"models": found, "method": method}
        except llm.LlmError as error:
            raise llm_upstream_error(error) from error
        finally:
            await page.close()
            await request.app.state.pool.drop(key)

    @admin.post("/automations/{slug}/reload")
    async def reload_recipes(slug: str, request: Request):
        request.app.state.router.reload()
        applog.log(f"recipe: reload {slug}")
        return {"ok": True}

    @admin.delete("/automations/{slug}")
    async def delete_recipe(slug: str, request: Request):
        if not re.fullmatch(r"[a-z0-9-]+", slug or "") or slug in {"gemini", "openai"}:
            raise OpenAIError(400, "invalid_slug", "Slug không được xóa")
        target = request.app.state.cfg.recipes_dir / slug
        if target.exists():
            shutil.rmtree(target)
        request.app.state.router.reload()
        applog.log(f"recipe: xóa {slug}", "warn")
        return {"ok": True}

    @admin.patch("/automations/{slug}")
    async def rename_recipe(slug: str, body: RecipeRenameRequest, request: Request):
        import yaml

        new_slug = (body.slug or "").strip().lower()
        if slug in {"gemini", "openai"}:
            raise OpenAIError(400, "invalid_slug", "Không thể đổi tên recipe hệ thống")
        if not re.fullmatch(r"[a-z0-9-]+", new_slug) or new_slug in {"gemini", "openai"}:
            raise OpenAIError(400, "invalid_slug",
                              "Slug chỉ gồm chữ thường, số và dấu -, không trùng tên hệ thống")
        cfg = request.app.state.cfg
        src = cfg.recipes_dir / slug
        recipe_file = src / "recipe.yaml"
        if not recipe_file.exists():
            raise OpenAIError(404, "not_found", "Recipe không tồn tại")
        if new_slug == slug:
            return {"ok": True, "slug": slug}
        dst = cfg.recipes_dir / new_slug
        if dst.exists():
            raise OpenAIError(409, "slug_taken", f"Slug '{new_slug}' đã tồn tại")
        async with request.app.state.recipe_publish_lock:
            data = yaml.safe_load(recipe_file.read_text(encoding="utf-8")) or {}
            data["slug"] = new_slug
            recipe_file.write_text(
                yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
            shutil.move(str(src), str(dst))
            request.app.state.router.reload()
        applog.log(f"recipe: đổi tên {slug} -> {new_slug}")
        return {"ok": True, "slug": new_slug}

    def _recipe_file(request: Request, slug: str):
        """Đường tới recipe.yaml của một slug do người dùng sở hữu.

        Chặn ngay ở đây cả slug bậy (path traversal) lẫn provider hệ thống
        (`gemini`, `openai`) — chúng không chạy bằng recipe.yaml nên không có
        gì để sửa ở màn này.
        """
        if not re.fullmatch(r"[a-z0-9-]+", slug or "") or slug in {"gemini", "openai"}:
            raise OpenAIError(400, "invalid_slug", "Recipe này không sửa được")
        path = request.app.state.cfg.recipes_dir / slug / "recipe.yaml"
        if not path.exists():
            raise OpenAIError(404, "not_found", "Recipe không tồn tại")
        return path

    def _edited_recipe(request: Request, slug: str, body) -> dict:
        """Recipe sau khi áp bản sửa — chưa ghi đĩa, đã qua validate.

        Hai đường vào (`yaml` toàn văn / `patch` từ biểu mẫu) hội tụ ở đây để
        nút "Kiểm tra" và nút "Lưu" luôn nhìn thấy đúng cùng một recipe.
        """
        import yaml as yaml_mod

        from .providers.browser_recipe import validate_recipe as _validate_recipe

        recipe_file = _recipe_file(request, slug)
        if body.yaml is not None:
            try:
                data = yaml_mod.safe_load(body.yaml)
            except yaml_mod.YAMLError as error:
                raise OpenAIError(400, "invalid_yaml", f"YAML sai cú pháp: {error}") from None
            if not isinstance(data, dict):
                raise OpenAIError(400, "invalid_yaml", "YAML phải là một mapping")
        elif body.patch is not None:
            base = yaml_mod.safe_load(recipe_file.read_text(encoding="utf-8")) or {}
            data = merge_recipe(base if isinstance(base, dict) else {}, body.patch)
        else:
            raise OpenAIError(400, "empty_edit", "Không có gì để sửa")
        # Slug gắn với TÊN THƯ MỤC; đổi nó phải đi qua đường rename (có move
        # thư mục), nếu không recipe sẽ nạp lại dưới slug cũ và người dùng
        # tưởng mình vừa đổi tên thành công.
        edited_slug = data.get("slug")
        if edited_slug is not None and str(edited_slug) != slug:
            raise OpenAIError(400, "slug_mismatch",
                              "Đổi slug phải dùng nút Đổi tên, không sửa trong YAML")
        data["slug"] = slug
        errs = _validate_recipe(data)
        if errs:
            raise OpenAIError(400, "invalid_recipe", "; ".join(errs))
        return data

    @admin.get("/automations/{slug}/source")
    async def recipe_source(slug: str, request: Request):
        """recipe.yaml nguyên văn + bản đã parse, cho màn sửa nâng cao."""
        import yaml as yaml_mod

        read_only = False
        try:
            recipe_file = _recipe_file(request, slug)
            text = recipe_file.read_text(encoding="utf-8")
        except OpenAIError as error:
            if error.status != 404:
                raise
            db = store.default()
            rows = db.query("SELECT yaml,config FROM recipe WHERE slug=? AND kind='browser'", (slug,)) if db else []
            if not rows:
                raise
            import json
            text = rows[0]["yaml"] or yaml_mod.safe_dump(json.loads(rows[0]["config"]), allow_unicode=True, sort_keys=False)
            read_only = True
        try:
            data = yaml_mod.safe_load(text) or {}
        except yaml_mod.YAMLError as error:
            # File hỏng vẫn phải mở được ở tab YAML — đó chính là lúc cần sửa.
            return {"slug": slug, "yaml": text, "data": None, "parse_error": str(error), "read_only": read_only}
        if not isinstance(data, dict):
            return {"slug": slug, "yaml": text, "data": None,
                    "parse_error": "YAML phải là một mapping", "read_only": read_only}
        data.setdefault("slug", slug)
        return {"slug": slug, "yaml": text, "data": data, "parse_error": None, "read_only": read_only}

    @admin.put("/automations/{slug}")
    async def update_recipe(slug: str, body: RecipeEditRequest, request: Request):
        """Ghi đè recipe.yaml rồi nạp lại router ngay."""
        import yaml as yaml_mod

        # Đọc–ghép–ghi nằm trọn trong lock: một lượt đổi tên chen vào giữa sẽ
        # dời thư mục recipe, và bản ghi sẽ rơi vào đường dẫn không còn tồn tại.
        async with request.app.state.recipe_publish_lock:
            data = _edited_recipe(request, slug, body)
            _recipe_file(request, slug).write_text(
                yaml_mod.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
            request.app.state.router.reload()
        mode = "yaml" if body.yaml is not None else "biểu mẫu"
        applog.log(f"recipe: sửa {slug} ({mode})")
        return {"ok": True, "slug": slug}

    @admin.post("/automations/{slug}/preview")
    async def preview_recipe_edit(slug: str, body: RecipeEditRequest, request: Request):
        """Bản sửa sau khi áp, KHÔNG ghi đĩa — trả về cả YAML lẫn dict.

        Màn sửa dùng nó để đổi qua lại giữa tab biểu mẫu và tab YAML mà hai bên
        luôn nói cùng một recipe: đây là chỗ duy nhất biết dịch giữa hai dạng
        (client không có bộ parse YAML).
        """
        import yaml as yaml_mod

        data = _edited_recipe(request, slug, body)
        text = yaml_mod.safe_dump(data, allow_unicode=True, sort_keys=False)
        return {"slug": slug, "yaml": text, "data": data}

    @admin.post("/automations/{slug}/test")
    async def test_recipe_edit(slug: str, body: RecipeEditTestRequest, request: Request):
        """Chạy thử bản đang sửa mà chưa ghi đè recipe đang chạy."""
        data = _edited_recipe(request, slug, body)
        return await run_recipe_trial(request.app.state.cfg, request.app.state.pool,
                                      data, body.headed, body.flow, body.test_prompt,
                                      body.model)

    @admin.post("/automations/{slug}/reanalyze")
    async def reanalyze_recipe(slug: str, body: RecipeReanalyzeRequest, request: Request):
        """Phân tích lại recipe đã có bằng AI — giữ nguyên slug, ghi đè YAML."""
        import yaml as yaml_mod

        from .agents import llm

        if not re.fullmatch(r"[a-z0-9-]+", slug or "") or slug in {"gemini", "openai"}:
            raise OpenAIError(400, "invalid_slug", "Recipe này không phân tích lại được")
        recipe_file = _recipe_file(request, slug)
        cfg = request.app.state.cfg
        if not llm.configured(cfg):
            raise OpenAIError(503, "agent_not_configured",
                              "Đặt AGENT_LLM_BASE_URL, AGENT_LLM_API_KEY, AGENT_LLM_MODEL "
                              "để dùng tính năng phân tích lại.")
        # URL: ưu tiên body.url, fallback đọc từ recipe.yaml hiện tại
        url = (body.url or "").strip()
        if not url:
            try:
                data = yaml_mod.safe_load(recipe_file.read_text(encoding="utf-8")) or {}
                url = str(data.get("url") or "").strip()
            except Exception:
                url = ""
        if not url:
            raise OpenAIError(400, "missing_url", "Không tìm thấy URL của recipe để phân tích lại")
        try:
            parsed = __import__("urllib.parse", fromlist=["urlparse"]).urlparse(url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError
        except Exception:
            raise OpenAIError(400, "invalid_url", "URL không hợp lệ")
        profile_row = None
        if body.profile_id is not None:
            profile_row = await asyncio.to_thread(profiles.find, str(body.profile_id))
            if profile_row is None:
                raise OpenAIError(400, "invalid_profile",
                                  "Profile không tồn tại")
        else:
            # Không chọn profile → vẫn cho chạy nhưng không gắn đăng nhập vào profile
            # (dùng thử ẩn danh hoặc giữ nguyên state cũ).
            profile_row = None
        from . import jobs as jobs_mod

        job_id = jobs_mod.start_reanalyze(
            slug, url, cfg, request.app.state.pool,
            router=request.app.state.router,
            login_manager=request.app.state.login_manager,
            publish_lock=request.app.state.recipe_publish_lock,
            headed=body.headed,
            profile={"id": profile_row["id"], "name": profile_row["name"]} if profile_row else None,
        )
        profile_label = profile_row["name"] if profile_row else "không gắn profile"
        applog.log(f"reanalyze: {slug} -> {url} (job={job_id}, headed={body.headed}, profile={profile_label})")
        return {"job_id": job_id, "slug": slug, "url": url}

    def _browser_recipe_or_404(request: Request, slug: str):
        from .providers.browser_recipe import BrowserRecipe as BR

        provider = request.app.state.router.providers.get(slug)
        if not isinstance(provider, BR):
            raise OpenAIError(404, "not_found", "Recipe không tồn tại")
        return provider

    @admin.post("/automations/{slug}/browser/close")
    async def close_recipe_browser(slug: str, request: Request):
        # Browser của recipe được giữ mở sau mỗi request; đây là đường duy nhất
        # để tắt nó từ app (ngoài việc người dùng tự đóng cửa sổ).
        provider = _browser_recipe_or_404(request, slug)
        closed = await provider.close_browser()
        applog.log(f"browser: đóng thủ công {slug} ({closed} context)")
        return {"ok": True, "closed": closed}

    # ------------------------------------------------------------- picker — chọn selector trực tiếp trên headed browser
    from .schemas import PickerCountRequest, PickerStartRequest

    @admin.post("/picker/start")
    async def picker_start(body: PickerStartRequest, request: Request):
        """Mở headed browser trên profile đã chọn và cài overlay picker.

        Picker highlight hover và capture click KHÔNG trigger action trang:
        click được preventDefault + stopPropagation, kèm nút Cancel.
        """
        from . import picker as picker_mod

        row = await asyncio.to_thread(__import__("chat2api.profiles", fromlist=["find"]).find, str(body.profile_id))
        if row is None:
            raise OpenAIError(400, "invalid_profile", "Profile không tồn tại")
        try:
            info = await picker_mod.start_picker(request.app.state.pool, row["name"], body.url, request.app.state.cfg)
        except Exception as error:
            raise OpenAIError(500, "picker_failed", str(error))
        return info

    @admin.post("/picker/{picker_id}/stop")
    async def picker_stop(picker_id: str, request: Request):
        from . import picker as picker_mod

        ok = await picker_mod.stop_picker(request.app.state.pool, picker_id)
        return {"ok": bool(ok)}

    @admin.post("/picker/{picker_id}/count")
    async def picker_count(picker_id: str, body: PickerCountRequest, request: Request):
        from . import picker as picker_mod

        try:
            result = await picker_mod.count_selector(request.app.state.pool, picker_id, body.selector)
        except KeyError:
            raise OpenAIError(404, "not_found", "Picker không tồn tại hoặc đã đóng")
        except Exception as error:
            raise OpenAIError(400, "invalid_selector", str(error))
        return result

    @admin.post("/picker/{picker_id}/capture")
    async def picker_capture(picker_id: str, request: Request):
        from . import picker as picker_mod

        try:
            result = await picker_mod.capture_pick(request.app.state.pool, picker_id)
        except KeyError:
            raise OpenAIError(404, "not_found", "Picker không tồn tại hoặc đã đóng")
        except TimeoutError:
            raise OpenAIError(408, "picker_timeout", "Chưa chọn element — bấm vào trang rồi thử lại")
        return result

    # ------------------------------------------------------------- combos

    @admin.get("/combos")
    async def combo_list():
        items = await asyncio.to_thread(__import__("chat2api.combos", fromlist=["list_combos"]).list_combos, True)
        return items

    @admin.get("/combos/{slug}")
    async def combo_detail(slug: str):
        item = await asyncio.to_thread(__import__("chat2api.combos", fromlist=["get_combo"]).get_combo, slug)
        if item is None:
            raise OpenAIError(404, "not_found", f"Combo '{slug}' không tồn tại")
        return item

    @admin.post("/combos")
    async def combo_create(body: ComboCreateRequest, request: Request):
        from chat2api import combos as combos_mod
        # kiểm tra member model có tồn tại không (cảnh báo mềm: chỉ log, không chặn nếu do lộn thứ tự tạo)
        available = {m.id for m in request.app.state.router.all_models()}
        # cho phép combo trỏ tới model chưa tồn tại? không, báo lỗi rõ ràng
        missing = [m.model_id for m in body.members if m.model_id not in available]
        if missing:
            raise OpenAIError(400, "invalid_combo_member", f"Member không tồn tại: {', '.join(missing)}")
        try:
            item = await asyncio.to_thread(combos_mod.create_combo, body.model_dump())
        except ValueError as e:
            raise OpenAIError(400, "invalid_combo", str(e))
        except RuntimeError as e:
            raise OpenAIError(503, "store_unavailable", str(e))
        request.app.state.router._ensure_combo_provider()
        applog.log(f"combo: tạo '{item['slug']}' ({item['strategy']}) với {len(item['members'])} member")
        return item

    @admin.put("/combos/{slug}")
    async def combo_update(slug: str, body: ComboUpdateRequest, request: Request):
        from chat2api import combos as combos_mod
        data = body.model_dump(exclude_none=True)
        # map display_name None -> keep
        if "members" in data and data["members"] is not None:
            # validate members exist
            available = {m.id for m in request.app.state.router.all_models()}
            missing = [m["model_id"] for m in data["members"] if m["model_id"] not in available and m["model_id"] != f"combo/{slug}"]
            if missing:
                raise OpenAIError(400, "invalid_combo_member", f"Member không tồn tại: {', '.join(missing)}")
            # tránh tự trỏ vòng
            if any(m["model_id"] == f"combo/{slug}" for m in data["members"]):
                raise OpenAIError(400, "invalid_combo", "Combo không được chứa chính nó")
        try:
            item = await asyncio.to_thread(combos_mod.update_combo, slug, data)
        except ValueError as e:
            raise OpenAIError(400, "invalid_combo", str(e))
        if item is None:
            raise OpenAIError(404, "not_found", f"Combo '{slug}' không tồn tại")
        request.app.state.router._ensure_combo_provider()
        applog.log(f"combo: cập nhật '{slug}'")
        return item

    @admin.delete("/combos/{slug}")
    async def combo_delete(slug: str, request: Request):
        from chat2api import combos as combos_mod
        ok = await asyncio.to_thread(combos_mod.delete_combo, slug)
        if not ok:
            raise OpenAIError(404, "not_found", f"Combo '{slug}' không tồn tại")
        request.app.state.router._ensure_combo_provider()
        applog.log(f"combo: xóa '{slug}'", "warn")
        return {"ok": True}

    # ------------------------------------------------------------- OpenAI providers (pass-through, lưu trong DB)

    @admin.get("/openai")
    async def openai_list(request: Request):
        from . import openai_providers as oap
        items = await asyncio.to_thread(oap.list_providers)
        out = []
        for item in items:
            slug = item["slug"]
            provider = request.app.state.router.providers.get(slug)
            ready = False
            if provider is not None:
                try:
                    ready = any(mi.ready for mi in provider.models())
                except Exception:
                    ready = bool(item.get("has_key"))
            else:
                ready = bool(item.get("has_key"))
            out.append({
                "slug": slug,
                "base_url": item.get("base_url", ""),
                "has_key": bool(item.get("has_key")),
                "api_key_env": item.get("api_key_env", ""),
                "models": item.get("models") or [],
                "stream": bool(item.get("stream", True)),
                "ready": ready,
                "type": "openai",
            })
        return out

    @admin.post("/openai/discover")
    async def openai_discover(body: OpenAIModelDiscoverRequest):
        """Lấy danh sách models từ upstream OpenAI-compatible (`GET {base_url}/models`).

        Dùng cho dialog API Provider: khỏi nhập tay từng id, bấm là có danh
        sách để chọn rồi lưu — model lưu xong xuất hiện trong `/v1/models`
        nên combo chọn được ngay. `slug` để lấy base_url/key đã lưu khi đang
        sửa (ô key để trống nghĩa là giữ key cũ).
        """
        import os as _os

        from . import openai_providers as oap

        base_url = (body.base_url or "").strip()
        api_key = (body.api_key or "").strip()
        api_key_env = (body.api_key_env or "").strip()
        slug = (body.slug or "").strip().lower()
        cfg = None
        if slug:
            cfg = await asyncio.to_thread(oap.get_config, slug)
            if cfg is None:
                raise OpenAIError(404, "not_found", f"OpenAI provider '{slug}' không tồn tại")
            if not base_url:
                base_url = str(cfg.get("base_url") or "").strip()
            if not api_key or api_key == "***":
                api_key = str(cfg.get("api_key") or "")
            if not api_key_env:
                api_key_env = str(cfg.get("api_key_env") or "")
        if not base_url:
            raise OpenAIError(400, "invalid_openai", "Thiếu base_url")
        if not base_url.startswith(("http://", "https://")):
            raise OpenAIError(400, "invalid_openai", "base_url phải là http/https URL hợp lệ")
        key = api_key
        if not key and api_key_env:
            key = _os.environ.get(api_key_env, "")
        import httpx as _httpx

        headers = {"Accept": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        try:
            async with _httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(base_url.rstrip("/") + "/models", headers=headers)
        except _httpx.HTTPError as e:
            raise OpenAIError(502, "upstream_unreachable",
                              f"Không kết nối được {base_url}/models: {e or type(e).__name__}")
        if resp.status_code in (401, 403):
            raise OpenAIError(401, "invalid_key", "Upstream từ chối key (401/403) — kiểm tra API key")
        if resp.status_code == 404:
            raise OpenAIError(502, "upstream_no_models",
                              "Upstream không có endpoint GET /models (404) — nhập tay models")
        if resp.status_code >= 400:
            raise OpenAIError(502, "upstream_error",
                              f"Upstream trả HTTP {resp.status_code}: {resp.text[:300]}")
        try:
            data = resp.json()
        except ValueError:
            raise OpenAIError(502, "upstream_error", "Upstream không trả JSON ở /models")
        try:
            models = oap.normalize_remote_models(data)
        except ValueError as e:
            raise OpenAIError(502, "upstream_error", str(e))
        return {"models": models, "count": len(models)}

    @admin.get("/openai/{slug}")
    async def openai_detail(slug: str, request: Request):
        from . import openai_providers as oap
        item = await asyncio.to_thread(oap.get_provider, slug)
        if item is None:
            raise OpenAIError(404, "not_found", f"OpenAI provider '{slug}' không tồn tại")
        import yaml as _yaml
        masked = dict(item)
        masked["api_key"] = "***" if item.get("has_key") else ""
        masked["yaml"] = _yaml.safe_dump({
            "slug": item["slug"],
            "base_url": item.get("base_url", ""),
            "api_key": masked["api_key"] if item.get("has_key") else "",
            "api_key_env": item.get("api_key_env", ""),
            "models": item.get("models") or [],
            "stream": bool(item.get("stream", True)),
        }, allow_unicode=True, sort_keys=False)
        return masked

    @admin.post("/openai")
    async def openai_create(body: OpenAIProviderCreateRequest, request: Request):
        from . import openai_providers as oap
        payload = body.model_dump(exclude_none=True)
        slug = str(payload.get("slug") or "").strip().lower()
        if slug in request.app.state.router.providers:
            raise OpenAIError(409, "slug_taken", f"Slug '{slug}' đã tồn tại")
        try:
            created = await asyncio.to_thread(oap.create_provider, payload)
        except ValueError as e:
            msg = str(e)
            if "đã tồn tại" in msg:
                raise OpenAIError(409, "slug_taken", msg)
            raise OpenAIError(400, "invalid_openai", msg)
        except RuntimeError as e:
            raise OpenAIError(500, "store_closed", str(e))
        async with request.app.state.recipe_publish_lock:
            request.app.state.router.reload()
        applog.log(f"openai: tạo provider '{created['slug']}' -> {created['base_url']}")
        return {"ok": True, "slug": created["slug"]}

    @admin.put("/openai/{slug}")
    async def openai_update(slug: str, body: OpenAIProviderUpdateRequest, request: Request):
        from . import openai_providers as oap
        payload = body.model_dump(exclude_none=True)
        try:
            updated = await asyncio.to_thread(oap.update_provider, slug, payload)
        except ValueError as e:
            raise OpenAIError(400, "invalid_openai", str(e))
        except RuntimeError as e:
            raise OpenAIError(500, "store_closed", str(e))
        if updated is None:
            raise OpenAIError(404, "not_found", f"OpenAI provider '{slug}' không tồn tại")
        async with request.app.state.recipe_publish_lock:
            request.app.state.router.reload()
        applog.log(f"openai: cập nhật '{slug}'")
        return {"ok": True, "slug": updated["slug"]}

    @admin.delete("/openai/{slug}")
    async def openai_delete(slug: str, request: Request):
        from . import openai_providers as oap
        removed = await asyncio.to_thread(oap.delete_provider, slug)
        if not removed:
            raise OpenAIError(404, "not_found", f"OpenAI provider '{slug}' không tồn tại")
        async with request.app.state.recipe_publish_lock:
            request.app.state.router.reload()
        applog.log(f"openai: xóa '{slug}'", "warn")
        return {"ok": True}

    def _domain_usage(request: Request) -> dict[str, list[str]]:
        from .providers.browser_recipe import BrowserRecipe as BR

        usage: dict[str, list[str]] = {}
        for slug, provider in request.app.state.router.providers.items():
            if isinstance(provider, BR) and provider.domain:
                usage.setdefault(provider.domain, []).append(slug)
        return usage

    @admin.get("/domains")
    async def domain_list(request: Request):
        """Mọi domain đã biết — nguồn cho dropdown ở dialog thêm account (§6.1)."""
        cfg = request.app.state.cfg
        usage = _domain_usage(request)
        known = await asyncio.to_thread(profiles.known_hosts)
        login_urls = await asyncio.to_thread(profiles.domain_login_urls)
        hosts = sorted(set(known) | set(accounts.list_domains(cfg.recipes_dir)) | set(usage))
        return {"domains": [
            {"host": host,
             "accounts": len(accounts.list_accounts(cfg.recipes_dir, host)),
             "recipes": sorted(usage.get(host, [])),
             "login_url": login_urls.get(host, "")}
            for host in hosts]}

    @admin.patch("/domains/{host}")
    async def domain_update(host: str, body: DomainUpdateRequest):
        host = (host or "").strip().lower()
        if not accounts.valid_domain(host):
            raise OpenAIError(400, "invalid_domain", "Domain không hợp lệ")
        try:
            item = await asyncio.to_thread(profiles.set_domain_login_url, host, body.login_url)
        except ValueError as error:
            raise OpenAIError(400, "invalid_domain", str(error))
        except RuntimeError as error:
            raise OpenAIError(500, "store_closed", str(error))
        return {"domain": item}

    @admin.delete("/domains/{host}")
    async def domain_delete(host: str, request: Request):
        """Xoá domain không recipe nào dùng, cùng account và state đăng nhập đã lưu.

        Cookie nằm trong thư mục Chromium của profile không bị đụng tới: đó là
        dữ liệu của profile và không thể tách riêng theo domain một cách an toàn.
        """
        cfg = request.app.state.cfg
        host = host.strip().lower()
        if not accounts.valid_domain(host):
            raise OpenAIError(400, "invalid_domain", "Domain không hợp lệ")
        recipes = set(_domain_usage(request).get(host, []))
        recipes.update(await asyncio.to_thread(profiles.domain_recipes, host))
        if recipes:
            raise OpenAIError(
                409, "domain_in_use",
                f"Domain '{host}' đang được recipe dùng: {', '.join(sorted(recipes))} — "
                "xoá recipe trước.")
        in_db = await asyncio.to_thread(profiles.delete_domain, host)
        on_disk = await asyncio.to_thread(accounts.delete_domain_store, cfg.recipes_dir, host)
        if not (in_db or on_disk):
            raise OpenAIError(404, "not_found", f"Domain '{host}' không tồn tại")
        applog.log(f"account: xóa domain '{host}'", "warn")
        return {"ok": True}

    @admin.get("/accounts")
    async def list_all_accounts(request: Request):
        # Account thuộc về domain chứ không thuộc recipe: mọi recipe cùng domain
        # dùng chung danh sách này.
        cfg = request.app.state.cfg
        usage = _domain_usage(request)
        domains = sorted(set(accounts.list_domains(cfg.recipes_dir)) | set(usage))
        out = []
        for domain in domains:
            items = []
            for name, path in accounts.list_accounts(cfg.recipes_dir, domain):
                stat = path.stat()
                items.append({"name": name, "size": stat.st_size, "updated_at": stat.st_mtime})
            out.append({"domain": domain, "accounts": items,
                        "recipes": sorted(usage.get(domain, []))})
        return out

    @admin.post("/accounts/login")
    async def start_domain_login(request: Request, body: AccountLoginRequest):
        cfg = request.app.state.cfg
        domain = (body.domain or accounts.domain_of(body.url)).strip().lower()
        if domain and not accounts.valid_domain(domain):
            raise OpenAIError(400, "invalid_domain", "Domain không hợp lệ")
        session_id = f"acct-{uuid.uuid4().hex[:10]}"
        if domain:
            url = body.url.strip() or f"https://{domain}"
            login_dir = accounts.domain_dir(cfg.recipes_dir, domain)
            state_path = accounts.account_path(cfg.recipes_dir, domain, body.name.strip()) \
                if accounts.valid_name(body.name.strip()) else None
        else:
            # Bậc 4 của "tự dò domain" (§6.1): chưa biết đi đâu thì mở trang
            # trắng, người dùng tự vào site và đăng nhập; domain suy ra từ cookie
            # lúc lưu. State cất tạm ở _pending rồi chuyển về đúng domain sau.
            url = body.url.strip() or "about:blank"
            login_dir = accounts.store_dir(cfg.recipes_dir) / PENDING_DIRNAME
            state_path = None
        try:
            await request.app.state.login_manager.start(
                session_id, domain or "unknown", url, login_dir, storage_state=state_path)
        except Exception:
            applog.log(f"account: không mở được browser cho {domain or 'domain chưa rõ'}", "error")
            raise OpenAIError(500, "login_open_failed",
                              "Không thể mở browser đăng nhập trên máy chạy chat2api.")
        applog.log("account: mở browser đăng nhập "
                   f"{domain or 'trang trắng, chờ tự dò domain'} (session={session_id})")
        return {"session_id": session_id, "domain": domain}

    async def _login_snapshot(manager, session_id: str) -> dict:
        """Cookie + URL của phiên đăng nhập, {} nếu manager không hỗ trợ.

        Best-effort: đây chỉ là đường tự dò domain, không được làm hỏng việc lưu
        account khi có gì đó trục trặc.
        """
        snapshot = getattr(manager, "snapshot", None)
        if snapshot is None:
            return {}
        try:
            return await snapshot(session_id) or {}
        except Exception:
            return {}

    @admin.post("/accounts/login/{session_id}/complete")
    async def complete_domain_login(session_id: str, request: Request, body: SaveAccountRequest):
        cfg = request.app.state.cfg
        manager = request.app.state.login_manager
        domain, name = body.domain.strip().lower(), body.name.strip()
        # Đọc cookie TRƯỚC complete() — complete() đóng browser, sau đó không
        # còn gì để dò nữa.
        snapshot = await _login_snapshot(manager, session_id)
        cookies = snapshot.get("cookies") or []
        if not domain:
            domain = accounts.infer_domain(cookies, snapshot.get("url", ""))
            if not domain:
                raise OpenAIError(400, "domain_not_detected",
                                  "Chưa dò được domain: hãy đăng nhập xong rồi lưu lại, "
                                  "hoặc nhập domain bằng tay.")
            applog.log(f"account: tự dò ra domain {domain} (session={session_id})")
        if not accounts.valid_domain(domain):
            raise OpenAIError(400, "invalid_domain", "Domain không hợp lệ")
        if not accounts.valid_name(name):
            raise OpenAIError(400, "invalid_account_name",
                              "Tên account chỉ được gồm chữ thường, số và dấu -")
        try:
            # login_manager ghi vào <recipe_dir>/auth/<file>; recipe_dir ở đây là
            # thư mục domain nên state nằm đúng kho chung.
            saved = await manager.complete(session_id, filename=f"{name}.json")
        except Exception:
            applog.log(f"account: lưu session thất bại cho {domain}/{name}", "error")
            raise OpenAIError(500, "login_save_failed", "Không thể lưu session đăng nhập")
        target = accounts.account_path(cfg.recipes_dir, domain, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        if saved.resolve() != target.resolve():
            shutil.move(str(saved), str(target))
            # Thư mục tạm của luồng "chưa biết domain" không được để lại rác.
            pending = accounts.store_dir(cfg.recipes_dir) / PENDING_DIRNAME
            if pending in saved.parents:
                shutil.rmtree(pending, ignore_errors=True)
        request.app.state.router.reload()
        applog.log(f"account: đã lưu {domain}/{name}")
        # Cùng một lần đăng nhập thường mang theo cookie của domain khác (đăng
        # nhập Google chẳng hạn). Chỉ ra chúng để người dùng thêm luôn, thay vì
        # phải mở browser lại lần nữa — đây là chỗ "một profile nhiều domain"
        # trở nên nhìn thấy được trên UI.
        suggested = [host for host in accounts.session_hosts(cookies)
                     if host != domain and not accounts.list_accounts(cfg.recipes_dir, host)]
        return {"ok": True, "domain": domain, "name": name, "suggested": suggested}

    @admin.post("/accounts/{domain}/{name}/reopen")
    async def reopen_domain_login(domain: str, name: str, request: Request):
        cfg = request.app.state.cfg
        if not (accounts.valid_domain(domain) and accounts.valid_name(name)):
            raise OpenAIError(400, "invalid_account", "Domain hoặc tên account không hợp lệ")
        state_path = accounts.account_path(cfg.recipes_dir, domain, name)
        if not state_path.exists():
            raise OpenAIError(404, "not_found", f"Account '{name}' không tồn tại")
        session_id = f"acct-{uuid.uuid4().hex[:10]}"
        try:
            await request.app.state.login_manager.start(
                session_id, domain, f"https://{domain}",
                accounts.domain_dir(cfg.recipes_dir, domain), storage_state=state_path)
        except Exception:
            applog.log(f"account: không mở lại được browser cho {domain}/{name}", "error")
            raise OpenAIError(500, "login_open_failed",
                              "Không thể mở browser đăng nhập trên máy chạy chat2api.")
        applog.log(f"account: mở lại browser cho {domain}/{name} (session={session_id})")
        return {"session_id": session_id, "domain": domain, "name": name}

    @admin.delete("/accounts/{domain}/{name}")
    async def delete_domain_account(domain: str, name: str, request: Request):
        cfg = request.app.state.cfg
        if not accounts.delete_account(cfg.recipes_dir, domain, name):
            raise OpenAIError(404, "not_found", f"Account '{name}' không tồn tại")
        request.app.state.router.reload()
        applog.log(f"account: xóa {domain}/{name}", "warn")
        return {"ok": True}

    @admin.get("/settings")
    async def get_settings(request: Request):
        fields = await asyncio.to_thread(settings.describe)
        return {"fields": fields,
                "env_path": str(request.app.state.cfg.env_path),
                # false ⇒ đang ghi vào .env vì kho chưa mở; UI nói khác đi.
                "persisted": store.default() is not None}

    @admin.put("/settings")
    async def put_settings(request: Request, body: SettingsRequest):
        clean, errs = settings.validate(body.values)
        if errs:
            raise OpenAIError(400, "invalid_settings", "; ".join(errs))
        needs_restart = await asyncio.to_thread(
            settings.save, request.app.state.cfg.env_path, clean)
        request.app.state.router.reload()
        applog.log(f"settings: cập nhật {', '.join(sorted(clean))}")
        return {"ok": True, "saved": sorted(clean), "needs_restart": sorted(needs_restart),
                # Đã ghi xuống DB nhưng .env vẫn thắng: nói thẳng, đừng để người
                # dùng tưởng đã đổi được.
                "shadowed": settings.shadowed(clean)}

    # ----------------------------------------------------------- tailscale

    def _listen_port(request: Request) -> int:
        # Cổng socket thật sự đang nghe — không tin header Host, vì request có
        # thể đi vào qua chính forwarder của Tailscale.
        server = request.scope.get("server") or (None, 0)
        return int(server[1] or 0)

    async def _tailscale_payload(request: Request, status: dict) -> dict:
        keys = apikeys.cached()
        if keys is None:
            keys = await asyncio.to_thread(apikeys.active)
        # false ⇒ server đang mở không cần key: mở ra tailnet là trao cả
        # /admin cho mọi máy trong tailnet. UI dùng cờ này để cảnh báo.
        return {**status, "auth_enforced": bool(keys or request.app.state.cfg.api_keys)}

    @admin.get("/tailscale")
    async def tailscale_status(request: Request):
        status = await asyncio.to_thread(tailscale.status, _listen_port(request))
        return await _tailscale_payload(request, status)

    @admin.post("/tailscale")
    async def tailscale_open(request: Request):
        port = _listen_port(request)
        try:
            status = await asyncio.to_thread(tailscale.open_tcp, port)
        except tailscale.TailscaleError as error:
            raise OpenAIError(502, "tailscale_error", str(error))
        applog.log(f"tailscale: mở TCP {port} ra tailnet ({', '.join(status['urls'])})", "warn")
        return await _tailscale_payload(request, status)

    @admin.delete("/tailscale")
    async def tailscale_close(request: Request):
        port = _listen_port(request)
        try:
            status = await asyncio.to_thread(tailscale.close_tcp, port)
        except tailscale.TailscaleError as error:
            raise OpenAIError(502, "tailscale_error", str(error))
        applog.log(f"tailscale: đóng TCP {port}")
        return await _tailscale_payload(request, status)

    # ------------------------------------------------------------- api key

    @admin.get("/api-keys")
    async def api_key_list(request: Request):
        keys = await asyncio.to_thread(apikeys.list_keys)
        cfg = request.app.state.cfg
        active = [k for k in keys if not k["revoked_at"]]
        return {
            "keys": keys,
            "persisted": store.default() is not None,
            # Key trong CHAT2API_KEYS không có hàng DB nên không liệt kê được;
            # chỉ đếm để UI giải thích vì sao server vẫn đòi key khi bảng rỗng.
            "bootstrap_keys": len(cfg.api_keys),
            "enforced": bool(active or cfg.api_keys),
        }

    @admin.post("/api-keys")
    async def api_key_create(body: ApiKeyCreateRequest, request: Request):
        try:
            row = await asyncio.to_thread(apikeys.create, body.label, body.scopes)
        except ValueError as error:
            raise OpenAIError(400, "invalid_api_key", str(error))
        except RuntimeError as error:
            raise OpenAIError(503, "store_unavailable", str(error))
        # Chỉ ghi nhãn. Key thô chỉ tồn tại trong response này, không vào log.
        applog.log(f"auth: tạo api key '{row['label']}' ({row['key_prefix']}…)")
        return row

    @admin.delete("/api-keys/{key_id}")
    async def api_key_delete(key_id: int, purge: bool = False):
        if purge:
            removed = await asyncio.to_thread(apikeys.delete, key_id)
            if not removed:
                raise OpenAIError(404, "not_found", f"API key {key_id} không tồn tại")
            applog.log(f"auth: xóa hẳn api key {key_id}", "warn")
            return {"ok": True, "purged": True}
        row = await asyncio.to_thread(apikeys.revoke, key_id)
        if row is None:
            raise OpenAIError(404, "not_found", f"API key {key_id} không tồn tại")
        applog.log(f"auth: thu hồi api key '{row['label']}'", "warn")
        return row

    @admin.get("/overview")
    async def overview(request: Request):
        from .providers.browser_recipe import BrowserRecipe as BR

        rt = request.app.state.router
        cfg = request.app.state.cfg
        browser_recipes = [p for p in rt.providers.values() if isinstance(p, BR)]
        account_total = sum(
            len(accounts.list_accounts(cfg.recipes_dir, d))
            for d in accounts.list_domains(cfg.recipes_dir))

        # Snapshot nhỏ cho dashboard: mỗi hàng là đường đi đã được chốt của một
        # request, từ model/recipe tới account/profile/domain. Polling endpoint này
        # không đụng vào provider và không thay đổi quyết định phân phối.
        def recent_routes() -> tuple[list[dict], int, list[dict]]:
            db = store.default()
            if db is None:
                return [], 0, []
            now = store.now_ms()
            rows = db.query(
                "SELECT q.id, q.session_id, q.model_public_id, q.status, q.started_at, "
                "q.ttfb_ms, q.duration_ms, q.stream, q.fallback_used, q.error_code, "
                "r.slug AS recipe_slug, a.label AS account_label, d.host AS domain, "
                "p.name AS profile_name "
                "FROM request_log q "
                "LEFT JOIN recipe r ON r.id = q.recipe_id "
                "LEFT JOIN account a ON a.id = q.account_id "
                "LEFT JOIN domain d ON d.id = a.domain_id "
                "LEFT JOIN profile p ON p.id = q.profile_id "
                "ORDER BY (q.status = 'running') DESC, q.started_at DESC LIMIT 20")
            last_minute = db.query(
                "SELECT COUNT(*) AS n FROM request_log WHERE started_at >= ?", (now - 60000,))
            # Diagram dùng cùng nguồn với trang Sessions: 100 session chưa archive
            # mới nhất, mỗi session được tính đúng một lần bất kể có bao nhiêu lượt
            # chat/request bên trong. Subquery LIMIT trước GROUP BY để tập dữ liệu
            # trên Overview khớp danh sách mặc định của /admin/sessions.
            distribution = db.query(
                "SELECT recipe_slug, profile_name, account_label, domain, "
                "COUNT(*) AS sessions, SUM(active) AS active, SUM(has_error) AS errors "
                "FROM ("
                "SELECT s.id, COALESCE(r.slug, 'direct') AS recipe_slug, "
                "COALESCE(p.name, '') AS profile_name, COALESCE(a.label, '') AS account_label, "
                "COALESCE(d.host, '') AS domain, "
                "CASE WHEN EXISTS (SELECT 1 FROM request_log q "
                "  WHERE q.session_id = s.id AND q.status = 'running') THEN 1 ELSE 0 END AS active, "
                "CASE WHEN s.error_count > 0 THEN 1 ELSE 0 END AS has_error "
                "FROM session s "
                "LEFT JOIN recipe r ON r.id = s.recipe_id "
                "LEFT JOIN account a ON a.id = s.account_id "
                "LEFT JOIN domain d ON d.id = a.domain_id "
                "LEFT JOIN profile p ON p.id = s.profile_id "
                "WHERE s.archived = 0 ORDER BY s.updated_at DESC LIMIT 100"
                ") recent_sessions "
                "GROUP BY recipe_slug, profile_name, account_label, domain "
                "ORDER BY sessions DESC, recipe_slug LIMIT 8")
            return ([dict(row) for row in rows],
                    int(last_minute[0]["n"] if last_minute else 0),
                    [dict(row) for row in distribution])

        routes, requests_last_minute, session_distribution = await asyncio.to_thread(recent_routes)
        # combo là provider ảo, không tính vào số recipe cho dashboard
        recipe_count = len([p for p in rt.providers.values() if p.slug != "combo"])
        return {
            "engine": "scrapling",
            "mode": cfg.scrapling_mode,
            "contexts": request.app.state.pool.size,
            "models": len(rt.all_models()),
            "recipes": recipe_count,
            "browser_recipes": len(browser_recipes),
            "unhealthy": sorted(s for s in rt.providers if rt.is_unhealthy(s) and s != "combo"),
            "domains": len(accounts.list_domains(cfg.recipes_dir)),
            "accounts": account_total,
            "open_browsers": sorted(p.slug for p in browser_recipes if p.browser_open),
            "request_routes": routes,
            "requests_last_minute": requests_last_minute,
            "session_distribution": session_distribution,
            "routes_persisted": store.default() is not None,
        }

    # Các endpoint theo recipe dưới đây là lối tắt tiện tay từ trang Recipes:
    # chúng chỉ suy ra domain của recipe rồi ghi vào đúng kho account chung, nên
    # account thêm ở đây lập tức dùng được cho mọi recipe cùng domain.
    @admin.post("/automations/{slug}/accounts")
    async def start_account_login(slug: str, request: Request):
        provider = _browser_recipe_or_404(request, slug)
        cfg = request.app.state.cfg
        session_id = f"acct-{uuid.uuid4().hex[:10]}"
        try:
            await request.app.state.login_manager.start(
                session_id, slug, provider.url,
                accounts.domain_dir(cfg.recipes_dir, provider.domain))
        except Exception:
            applog.log(f"account: không mở được browser cho {slug}", "error")
            raise OpenAIError(500, "login_open_failed",
                              "Không thể mở browser đăng nhập trên máy chạy chat2api.")
        applog.log(f"account: mở browser thêm account mới cho {slug} (session={session_id})")
        return {"session_id": session_id, "domain": provider.domain}

    @admin.post("/automations/{slug}/accounts/{name}/reopen")
    async def reopen_account_login(slug: str, name: str, request: Request):
        # Mở lại browser bằng đúng profile (storage_state) của account đã lưu —
        # để re-login khi session hết hạn, thay vì phải tạo account mới.
        provider = _browser_recipe_or_404(request, slug)
        cfg = request.app.state.cfg
        state_path = provider.account_storage_state(name)
        if state_path is None:
            raise OpenAIError(404, "not_found", f"Account '{name}' không tồn tại")
        session_id = f"acct-{uuid.uuid4().hex[:10]}"
        try:
            await request.app.state.login_manager.start(
                session_id, slug, provider.url,
                accounts.domain_dir(cfg.recipes_dir, provider.domain),
                storage_state=state_path)
        except Exception:
            applog.log(f"account: không mở lại được browser cho {slug}/{name}", "error")
            raise OpenAIError(500, "login_open_failed",
                              "Không thể mở browser đăng nhập trên máy chạy chat2api.")
        applog.log(f"account: mở lại browser cho {slug}/{name} (session={session_id})")
        return {"session_id": session_id, "name": name}

    @admin.post("/automations/{slug}/accounts/{session_id}/complete")
    async def complete_account_login(slug: str, session_id: str, request: Request,
                                     body: AddAccountRequest):
        provider = _browser_recipe_or_404(request, slug)
        name = (body.name or "").strip()
        if not accounts.valid_name(name):
            raise OpenAIError(400, "invalid_account_name",
                              "Tên account chỉ được gồm chữ thường, số và dấu -")
        cfg = request.app.state.cfg
        recipe_path = cfg.recipes_dir / slug / "recipe.yaml"
        if not recipe_path.exists():
            raise OpenAIError(404, "not_found", "Recipe không tồn tại")
        try:
            saved = await request.app.state.login_manager.complete(session_id,
                                                                   filename=f"{name}.json")
        except Exception:
            applog.log(f"account: lưu session thất bại cho {slug}/{name}", "error")
            raise OpenAIError(500, "login_save_failed", "Không thể lưu session đăng nhập")
        async with request.app.state.recipe_publish_lock:
            target = accounts.account_path(cfg.recipes_dir, provider.domain, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            if saved.resolve() != target.resolve():
                shutil.move(str(saved), str(target))
            # Có account thật rồi thì bỏ giới hạn dùng thử ẩn danh (không còn dùng tới).
            import yaml
            data = yaml.safe_load(recipe_path.read_text(encoding="utf-8")) or {}
            if isinstance(data.get("login"), dict) and data["login"].pop("anon_trial_limit", None) is not None:
                recipe_path.write_text(
                    yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
            request.app.state.router.reload()
        applog.log(f"account: đã lưu {provider.domain}/{name} (từ recipe {slug})")
        return {"ok": True, "slug": slug, "account": name, "domain": provider.domain}

    @admin.post("/automations/{slug}/accounts/{session_id}/cancel")
    async def cancel_account_login(slug: str, session_id: str, request: Request):
        await request.app.state.login_manager.cancel(session_id)
        return {"ok": True}


app = create_app(Config())
