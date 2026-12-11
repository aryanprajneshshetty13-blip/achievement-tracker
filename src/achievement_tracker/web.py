"""FastAPI web dashboard and REST API for viewing and managing tracked achievements."""

from __future__ import annotations

import asyncio
import json
import queue
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from dataclasses import asdict
from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from .auth import (
    DEFAULT_SESSION_TTL_SECONDS,
    REMEMBER_SESSION_TTL_SECONDS,
    SESSION_COOKIE_NAME,
    LoginRateLimiter,
    burn_dummy_scrypt,
    hash_password,
    is_safe_same_origin,
    sanitize_public_user,
    sign_session_id,
    validate_display_name,
    validate_email,
    verify_password,
    verify_signed_session_cookie,
)
from .config import TrackerConfig
from .db import VALID_SORT_MODES, VALID_STATUS_FILTERS, TrackerDB
from .live_sentinel import detect_anti_cheat, discover_hidden_ini_paths, is_anti_cheat_running
from .metadata import SteamMetadataService
from .notifier import AchievementNotifier
from .parsers import parse_schema_json, sanitize_app_id
from .profile import (
    AVATAR_FRAMES,
    AVATAR_PRESETS,
    BACKGROUND_MODES,
    BACKGROUND_PRESETS,
    MAX_AVATAR_BYTES,
    MAX_BACKGROUND_BYTES,
    MAX_REQUEST_BODY_BYTES,
    SAFE_SHARE_ID_RE,
    UI_CODE_PRESETS,
    UI_SUGGESTIONS,
    UNLOCK_CHIME_PRESETS,
    WatchEventHub,
    WatchShareManager,
    build_share_html_export,
    build_showcase_payload,
    decode_and_sanitize_data_uri,
    default_client_profile,
    delete_profile_media,
    delete_share_media,
    install_request_guards,
    register_watch_routes,
    render_custom_html_template,
    resolve_watch_profile,
    sanitize_custom_css,
    sanitize_image_to_data_uri,
    save_profile_media,
    save_share_media_from_data_uri,
    validate_profile_updates,
)
from .resources import (
    get_default_covers_dir,
    get_default_icons_dir,
    get_default_profile_dir,
    get_package_dir,
)
from .watcher import AchievementWatcher

PACKAGE_DIR = get_package_dir()
TEMPLATES_DIR = PACKAGE_DIR / "templates"
STATIC_DIR = PACKAGE_DIR / "static"
SAFE_API_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{4,128}$")


class RenameGameRequest(BaseModel):
    """Payload to assign a human-readable title to a tracked AppID."""

    name: str = Field(default="", max_length=200)


class ImportSchemaRequest(BaseModel):
    """Payload containing Goldberg/Steam achievement schema JSON (parsed or raw string)."""

    schema_data: Any = Field(default=None, alias="schema")
    raw: str | None = Field(default=None, max_length=2_000_000)

    model_config = {"populate_by_name": True}


class UpdateSettingsRequest(BaseModel):
    """Payload to update optional local runtime settings such as STEAM_API_KEY."""

    steam_api_key: str = Field(default="", max_length=128)


class LiveHookToggleRequest(BaseModel):
    """Payload to opt in/out of Tier 2 Live Sentinel for a single-player offline game."""

    enabled: bool = True
    install_dir: str | None = Field(default=None, max_length=512)
    exe_name: str | None = Field(default=None, max_length=128)


class Tier1SeekRequest(BaseModel):
    """Payload to scan a game's install directory for hidden INI paths and anti-cheat markers."""

    install_dir: str | None = Field(default=None, max_length=512)


class ProfilePreviewRequest(BaseModel):
    """Payload to sanitize & preview custom CSS/HTML UI code before saving."""

    custom_css: str = Field(default="", max_length=64_000)
    custom_html: str = Field(default="", max_length=64_000)
    profile: dict[str, Any] | None = None


class LiveShareToggleRequest(BaseModel):
    """Payload to start or stop the opt-in read-only LAN watch server."""

    enabled: bool = True
    share_id: str | None = Field(default=None, max_length=64)


class PublishWatchShareRequest(BaseModel):
    """Client-scoped snapshot published only to its own watch share link."""

    share_id: str | None = Field(default=None, max_length=64)
    manage_secret: str | None = Field(default=None, max_length=128)
    profile: dict[str, Any] = Field(default_factory=dict)


class RotateShareRequest(BaseModel):
    """Request to revoke a client's previous watch share link and mint a fresh one."""

    share_id: str | None = Field(default=None, max_length=64)
    manage_secret: str | None = Field(default=None, max_length=128)
    profile: dict[str, Any] | None = None


class ExportShowcaseRequest(BaseModel):
    """Client-side profile snapshot to bundle into a portable offline HTML showcase."""

    profile: dict[str, Any] = Field(default_factory=dict)


class RegisterAccountRequest(BaseModel):
    """Payload to register a new local player account with email & password."""

    email: str = Field(..., min_length=3, max_length=254)
    display_name: str = Field(..., min_length=2, max_length=64)
    password: str = Field(..., min_length=8, max_length=128)
    remember_me: bool = True


class LoginRequest(BaseModel):
    """Payload to sign in to an existing local player account."""

    email: str = Field(..., min_length=1, max_length=254)
    password: str = Field(..., min_length=1, max_length=128)
    remember_me: bool = True


class ChatMessageRequest(BaseModel):
    """Payload to post a sanitized plain-text chat message."""

    room_id: str = Field(default="global", max_length=64)
    body: str = Field(..., min_length=1, max_length=500)
    guest_name: str = Field(default="Guest", max_length=32)


class CallSignalRequest(BaseModel):
    """Payload for lightweight local WebRTC voice-call signaling."""

    room_id: str = Field(default="global", max_length=64)
    kind: str = Field(..., max_length=16)
    sender_id: str = Field(..., min_length=4, max_length=64)
    payload: dict[str, Any] = Field(default_factory=dict)


def _require_valid_app_id(app_id: str) -> str:
    try:
        return sanitize_app_id(app_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def create_app(
    db: TrackerDB,
    *,
    watcher: AchievementWatcher | None = None,
    config: TrackerConfig | None = None,
    notifier: AchievementNotifier | None = None,
    metadata_service: SteamMetadataService | None = None,
) -> FastAPI:
    """Create a configured FastAPI application bound to the SQLite database and optional watcher."""
    shutdown_flag = {"stopping": False}
    cfg = config or TrackerConfig.load(db_path=db.db_path)
    covers_dir = (cfg.covers_dir or get_default_covers_dir(db.db_path)).resolve(strict=False)
    icons_dir = (cfg.icons_dir or get_default_icons_dir(db.db_path)).resolve(strict=False)
    profile_dir = (cfg.profile_dir or get_default_profile_dir(db.db_path)).resolve(strict=False)
    covers_dir.mkdir(parents=True, exist_ok=True)
    icons_dir.mkdir(parents=True, exist_ok=True)
    profile_dir.mkdir(parents=True, exist_ok=True)

    watch_hub = WatchEventHub()
    watch_share = WatchShareManager(db, watcher=watcher, config=cfg, watch_hub=watch_hub)
    login_limiter = LoginRateLimiter()
    hmac_key = db.get_or_create_hmac_key()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        shutdown_flag["stopping"] = False
        try:
            yield
        finally:
            shutdown_flag["stopping"] = True
            watch_share.stop()

    app = FastAPI(
        title="Offline PC Game Achievement Tracker",
        version="0.1.3",
        docs_url="/api/docs",
        redoc_url=None,
        lifespan=lifespan,
    )

    active_notifier = notifier or (
        watcher.notifier
        if watcher is not None
        else AchievementNotifier(enabled=cfg.toast_enabled, app_id=cfg.toast_app_id)
    )
    active_metadata = metadata_service or (
        watcher.metadata_service
        if watcher is not None and watcher.metadata_service is not None
        else SteamMetadataService(
            db,
            covers_dir,
            icons_dir=icons_dir,
            steam_api_key=cfg.steam_api_key,
            timeout_seconds=cfg.metadata_timeout_seconds,
            delay_seconds=cfg.metadata_delay_seconds,
            backoff_base_seconds=cfg.metadata_backoff_seconds,
        )
    )

    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    # Mount writable covers, icons, and profile media caches before /static so frozen .exe serves persistent assets.
    app.mount("/static/covers", StaticFiles(directory=str(covers_dir)), name="covers")
    app.mount("/static/icons", StaticFiles(directory=str(icons_dir)), name="icons")
    app.mount("/static/profile", StaticFiles(directory=str(profile_dir)), name="profile-media")
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    app.state.db = db
    app.state.watcher = watcher
    app.state.config = cfg
    app.state.notifier = active_notifier
    app.state.metadata_service = active_metadata
    app.state.watch_hub = watch_hub
    app.state.watch_share = watch_share
    app.state.login_limiter = login_limiter

    def _extract_cookies(raw_headers: list[tuple[bytes, bytes]] | tuple[tuple[bytes, bytes], ...]) -> dict[str, str]:
        cookies: dict[str, str] = {}
        for name, val in raw_headers:
            if name.lower() == b"cookie":
                for part in val.decode("latin-1", errors="ignore").split(";"):
                    k, sep, v = part.strip().partition("=")
                    if sep:
                        cookies[k.strip()] = v.strip()
        return cookies

    def _current_user_from_request(request: Request) -> tuple[dict | None, str | None]:
        cached = getattr(request.state, "auth_checked", False)
        if cached:
            return getattr(request.state, "user", None), getattr(request.state, "session_id", None)
        cookie_val = request.cookies.get(SESSION_COOKIE_NAME)
        sid = verify_signed_session_cookie(cookie_val, hmac_key)
        user = db.get_session_user(sid) if sid else None
        request.state.user = user
        request.state.session_id = sid if user is not None else None
        request.state.auth_checked = True
        return user, request.state.session_id

    def _set_session_cookie(response: Response, user_id: int, *, remember_me: bool) -> None:
        ttl = REMEMBER_SESSION_TTL_SECONDS if remember_me else DEFAULT_SESSION_TTL_SECONDS
        sid = db.create_session(user_id, ttl_seconds=ttl)
        signed = sign_session_id(sid, hmac_key)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=signed,
            max_age=ttl,
            httponly=True,
            samesite="lax",
            path="/",
        )
        response.headers["Cache-Control"] = "no-store"

    def _enforce_origin(request: Request) -> None:
        if request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
            if not is_safe_same_origin(request):
                raise HTTPException(status_code=403, detail="Cross-origin state-changing request rejected.")

    def _require_admin_if_signed_in(request: Request) -> None:
        user, _ = _current_user_from_request(request)
        if user is not None and str(user.get("role") or "player") != "admin":
            raise HTTPException(
                status_code=403,
                detail="Admin role required for server settings, watch folders, and scans.",
            )

    _LOGIN_CSP = (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self'; "
        "img-src 'self' data:; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "form-action 'self'; "
        "frame-ancestors 'none';"
    )

    def _is_login_enforced() -> bool:
        return bool(cfg.require_login and db.count_users() > 0)

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> Response:
        user, _ = _current_user_from_request(request)
        if _is_login_enforced() and user is None:
            return RedirectResponse(url="/login", status_code=303, headers={"Cache-Control": "no-store"})
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={"title": "Offline Achievement Tracker"},
        )

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request, switch: int = Query(default=0)) -> Response:
        user, _ = _current_user_from_request(request)
        if user is not None and not switch:
            return RedirectResponse(url="/", status_code=303, headers={"Cache-Control": "no-store"})
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "title": "Sign In — Achievement Tracker",
                "user_count": db.count_users(),
                "require_login": bool(cfg.require_login),
            },
            headers={
                "Content-Security-Policy": _LOGIN_CSP,
                "Cache-Control": "no-store",
            },
        )

    @app.get("/api/auth/status")
    def auth_status(request: Request) -> dict:
        user, _ = _current_user_from_request(request)
        user_count = db.count_users()
        return {
            "authenticated": user is not None,
            "auth_required": _is_login_enforced(),
            "require_login": bool(cfg.require_login),
            "user_count": user_count,
            "user": sanitize_public_user(user) if user is not None else None,
        }

    @app.get("/api/auth/me")
    def auth_me(request: Request) -> dict:
        user, _ = _current_user_from_request(request)
        return {
            "authenticated": user is not None,
            "auth_required": _is_login_enforced(),
            "user": sanitize_public_user(user) if user is not None else None,
        }

    @app.post("/api/auth/register")
    def auth_register(request: Request, payload: RegisterAccountRequest) -> Response:
        _enforce_origin(request)
        client_ip = request.client.host if request.client else "127.0.0.1"
        blocked_sec = login_limiter.check_blocked_seconds(client_ip, "__register__")
        if blocked_sec > 0:
            raise HTTPException(
                status_code=429,
                detail="Too many registration attempts. Please wait a moment.",
                headers={"Retry-After": str(blocked_sec)},
            )
        try:
            email_norm = validate_email(payload.email)
            display_name = validate_display_name(payload.display_name)
            pw_hash = hash_password(payload.password)
        except ValueError as exc:
            login_limiter.record_failure(client_ip, "__register__")
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            user = db.create_user(
                email=email_norm,
                display_name=display_name,
                password_hash=pw_hash,
            )
        except ValueError as exc:
            login_limiter.record_failure(client_ip, "__register__")
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        resp = JSONResponse(
            {
                "authenticated": True,
                "auth_required": _is_login_enforced(),
                "user": sanitize_public_user(user),
            },
            status_code=201,
        )
        _set_session_cookie(resp, int(user["id"]), remember_me=payload.remember_me)
        return resp

    @app.post("/api/auth/login")
    def auth_login(request: Request, payload: LoginRequest) -> Response:
        _enforce_origin(request)
        client_ip = request.client.host if request.client else "127.0.0.1"
        raw_email_key = str(payload.email or "").strip().lower()[:254]

        blocked_sec = login_limiter.check_blocked_seconds(client_ip, raw_email_key)
        if blocked_sec > 0:
            raise HTTPException(
                status_code=429,
                detail=f"Too many failed sign-in attempts. Try again in {blocked_sec}s.",
                headers={"Retry-After": str(blocked_sec)},
            )

        try:
            email_norm = validate_email(payload.email)
        except ValueError:
            burn_dummy_scrypt(payload.password or "")
            login_limiter.record_failure(client_ip, raw_email_key)
            raise HTTPException(status_code=401, detail="Invalid email or password.") from None

        user = db.get_user_by_email(email_norm)
        if user is None or not verify_password(payload.password, str(user.get("password_hash") or "")):
            if user is None:
                burn_dummy_scrypt(payload.password or "")
            login_limiter.record_failure(client_ip, email_norm)
            raise HTTPException(status_code=401, detail="Invalid email or password.")

        login_limiter.record_success(client_ip, email_norm)
        db.update_last_login(int(user["id"]))
        fresh_user = db.get_user_by_id(int(user["id"])) or user

        resp = JSONResponse(
            {
                "authenticated": True,
                "auth_required": _is_login_enforced(),
                "user": sanitize_public_user(fresh_user),
            },
            status_code=200,
        )
        _set_session_cookie(resp, int(user["id"]), remember_me=payload.remember_me)
        return resp

    @app.post("/api/auth/logout")
    def auth_logout(request: Request) -> Response:
        _enforce_origin(request)
        _, sid = _current_user_from_request(request)
        if sid:
            db.revoke_session(sid)
        resp = JSONResponse(
            {"logged_out": True, "auth_required": _is_login_enforced()},
            status_code=200,
        )
        resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/api/health")
    def health(request: Request) -> dict:
        user, _ = _current_user_from_request(request)
        auth_req = _is_login_enforced()
        payload: dict[str, Any] = {
            "status": "ok",
            "watcher_active": watcher is not None,
            "auth_required": auth_req,
        }
        if not auth_req or user is not None:
            payload["db_path"] = str(db.db_path)
        return payload

    @app.get("/api/stats")
    def get_stats() -> dict:
        return db.get_stats()

    @app.get("/api/games")
    def get_games(emulator: str | None = Query(default=None, max_length=64)) -> dict:
        return {"games": db.list_games(emulator=emulator)}

    @app.patch("/api/games/{app_id}")
    def rename_game(app_id: str, payload: RenameGameRequest) -> dict:
        safe_app_id = _require_valid_app_id(app_id)
        updated = db.rename_game(safe_app_id, payload.name)
        if updated is None:
            raise HTTPException(status_code=404, detail=f"Game AppID '{safe_app_id}' not found")
        return {"game": updated}

    @app.post("/api/games/{app_id}/schema")
    def import_game_schema(app_id: str, payload: ImportSchemaRequest) -> dict:
        safe_app_id = _require_valid_app_id(app_id)
        if not db.game_exists(safe_app_id):
            raise HTTPException(status_code=404, detail=f"Game AppID '{safe_app_id}' not found")

        source = payload.raw if payload.raw is not None else payload.schema_data
        if source is None:
            raise HTTPException(status_code=400, detail="Provide 'schema' JSON or 'raw' JSON string")
        try:
            entries = parse_schema_json(source)
        except (ValueError, TypeError, json.JSONDecodeError, RecursionError, OverflowError) as exc:
            raise HTTPException(status_code=400, detail=f"Invalid schema JSON: {exc}") from exc

        if not entries:
            raise HTTPException(status_code=400, detail="No achievement entries found in schema")

        imported = db.import_schema(safe_app_id, entries)
        return {"app_id": safe_app_id, "imported": imported}

    @app.post("/api/games/{app_id}/tier1-seek")
    def tier1_seek_game(
        request: Request, app_id: str, payload: Tier1SeekRequest | None = None
    ) -> dict:
        _enforce_origin(request)
        _require_admin_if_signed_in(request)
        safe_app_id = _require_valid_app_id(app_id)
        if not db.game_exists(safe_app_id):
            raise HTTPException(status_code=404, detail=f"Game AppID '{safe_app_id}' not found")

        game_row = next((g for g in db.list_games() if g["app_id"] == safe_app_id), None)
        raw_dir = (
            (payload.install_dir if payload and payload.install_dir is not None else None)
            or (game_row.get("install_dir") if game_row else "")
            or ""
        ).strip()
        install_path = Path(raw_dir).expanduser() if raw_dir else None

        has_ac, ac_name = detect_anti_cheat(install_path)
        db.update_game_anti_cheat(
            safe_app_id,
            protected=has_ac,
            anti_cheat_name=ac_name,
            install_dir=raw_dir if raw_dir else None,
        )

        discovered = discover_hidden_ini_paths(install_path, safe_app_id)
        registered = 0
        if watcher is not None and game_row is not None:
            emu = str(game_row.get("emulator") or "Custom")
            for p in discovered:
                root = p.parent if p.name == safe_app_id or p.name.lower() == "steam_settings" else p
                if watcher.register_watch_path(emu, root):
                    registered += 1

        return {
            "app_id": safe_app_id,
            "anti_cheat_protected": has_ac,
            "anti_cheat_name": ac_name,
            "discovered_paths": [str(p) for p in discovered],
            "registered_watchers": registered,
        }

    @app.post("/api/games/{app_id}/live-hook")
    def toggle_game_live_hook(
        request: Request, app_id: str, payload: LiveHookToggleRequest
    ) -> dict:
        _enforce_origin(request)
        _require_admin_if_signed_in(request)
        safe_app_id = _require_valid_app_id(app_id)
        game_row = next((g for g in db.list_games() if g["app_id"] == safe_app_id), None)
        if game_row is None:
            raise HTTPException(status_code=404, detail=f"Game AppID '{safe_app_id}' not found")

        raw_dir = (
            payload.install_dir if payload.install_dir is not None else game_row.get("install_dir") or ""
        ).strip()
        install_path = Path(raw_dir).expanduser() if raw_dir else None

        # Hard backend Anti-Cheat Shield check before enabling live hooking
        if payload.enabled:
            has_dir_ac, dir_ac_name = detect_anti_cheat(install_path)
            if has_dir_ac:
                db.update_game_anti_cheat(
                    safe_app_id, protected=True, anti_cheat_name=dir_ac_name, install_dir=raw_dir or None
                )
                raise HTTPException(
                    status_code=403,
                    detail=f"Anti-Cheat Protected Game ({dir_ac_name}): Live hooking is strictly blocked.",
                )
            has_proc_ac, proc_ac_name = is_anti_cheat_running()
            if has_proc_ac:
                raise HTTPException(
                    status_code=403,
                    detail=f"Active anti-cheat service detected ({proc_ac_name}): Live hooking is strictly blocked.",
                )

        try:
            updated = db.set_game_live_hook(
                safe_app_id,
                enabled=payload.enabled,
                install_dir=payload.install_dir,
                exe_name=payload.exe_name,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

        sentinel_status = None
        if watcher is not None and updated is not None:
            if payload.enabled:
                exe_target = str(updated.get("exe_name") or "").strip()
                sentinel_status = watcher.live_sentinel.attach_to_game(
                    safe_app_id,
                    exe_target,
                    install_path,
                    live_hook_enabled=True,
                    disk_unlocked_count=int(updated.get("disk_unlocked_count") or 0),
                    silent_emulator=int(updated.get("disk_unlocked_count") or 0) == 0,
                )
            else:
                watcher.live_sentinel.detach_game(safe_app_id)
                sentinel_status = {"attached": False, "status": "disabled", "message": "Live Sentinel disabled."}

        return {"game": updated, "sentinel": sentinel_status}

    @app.get("/api/achievements")
    def get_achievements(
        app_id: str | None = Query(default=None, max_length=64),
        emulator: str | None = Query(default=None, max_length=64),
        status: str = Query(default="unlocked", max_length=32),
        q: str | None = Query(default=None, max_length=200),
        sort: str = Query(default="recent", max_length=32),
        limit: int = Query(default=250, ge=1, le=1000),
        offset: int = Query(default=0, ge=0),
    ) -> dict:
        safe_app_id: str | None = None
        if app_id and app_id.strip().lower() != "all":
            safe_app_id = _require_valid_app_id(app_id)

        norm_status = status.strip().lower()
        if norm_status not in VALID_STATUS_FILTERS:
            raise HTTPException(status_code=400, detail=f"Invalid status filter: {status!r}")

        norm_sort = sort.strip().lower()
        if norm_sort not in VALID_SORT_MODES:
            raise HTTPException(status_code=400, detail=f"Invalid sort mode: {sort!r}")

        return db.list_achievements(
            app_id=safe_app_id,
            emulator=emulator,
            status=norm_status,
            query=q,
            sort=norm_sort,
            limit=limit,
            offset=offset,
        )

    @app.get("/api/watchers")
    def get_watchers(request: Request) -> dict:
        _require_admin_if_signed_in(request)
        if watcher is not None:
            return {
                "watcher_active": True,
                "last_scan": watcher.last_scan_summary,
                "targets": watcher.watcher_status(),
            }
        targets = cfg.refresh_target_existence()
        return {
            "watcher_active": False,
            "last_scan": None,
            "targets": [
                {
                    "emulator": t.emulator,
                    "path": str(t.path),
                    "exists": t.exists,
                    "watching": False,
                }
                for t in targets
            ],
        }

    @app.post("/api/scan")
    def trigger_scan(request: Request, notify: bool = Query(default=False)) -> dict:
        _require_admin_if_signed_in(request)
        target_watcher = watcher or AchievementWatcher(
            cfg, db, active_notifier, metadata_service=active_metadata
        )
        summary = target_watcher.scan_all(emit_unlocks=notify)
        if watcher is not None and cfg.auto_fetch_metadata:
            watcher.trigger_metadata_sync_async()
        return {"scan": summary, "stats": db.get_stats()}

    @app.post("/api/metadata/sync")
    def sync_metadata(request: Request, force: bool = Query(default=True)) -> dict:
        _require_admin_if_signed_in(request)
        summary = active_metadata.sync_missing_metadata(force=force)
        if watcher is not None and summary.updated_app_ids:
            watcher.publish_metadata_update(summary)
        return {
            "checked": summary.checked,
            "updated": summary.updated,
            "schemas_checked": summary.schemas_checked,
            "schemas_updated": summary.schemas_updated,
            "failed_offline": summary.failed_offline,
            "rate_limited": summary.rate_limited,
            "has_steam_api_key": bool(active_metadata.steam_api_key),
            "updated_app_ids": summary.updated_app_ids,
            "games": db.list_games(),
            "stats": db.get_stats(),
        }

    @app.post("/api/metadata/rarity")
    def sync_rarity(request: Request, force: bool = Query(default=True)) -> dict:
        _require_admin_if_signed_in(request)
        summary = active_metadata.sync_rarity_percentages(force=force)
        if watcher is not None and summary.updated_app_ids:
            watcher._publish_event({"type": "metadata_updated", "app_ids": summary.updated_app_ids})
        return {
            "checked": summary.checked,
            "updated": summary.updated,
            "achievements_updated": summary.achievements_updated,
            "failed_offline": summary.failed_offline,
            "rate_limited": summary.rate_limited,
            "updated_app_ids": summary.updated_app_ids,
            "games": db.list_games(),
            "stats": db.get_stats(),
        }

    def _settings_payload() -> dict:
        key = active_metadata.steam_api_key or cfg.steam_api_key
        if not key:
            masked = ""
        elif len(key) >= 4:
            masked = f"****{key[-4:]}"
        else:
            masked = "****"
        return {
            "has_steam_api_key": bool(key),
            "masked_steam_api_key": masked,
            "steam_api_key_source": cfg.steam_api_key_source if key else "none",
            "metadata_delay_seconds": cfg.metadata_delay_seconds,
        }

    @app.get("/api/settings")
    def get_settings() -> dict:
        return _settings_payload()

    @app.post("/api/settings")
    def update_settings(request: Request, payload: UpdateSettingsRequest) -> dict:
        _require_admin_if_signed_in(request)
        cleaned = payload.steam_api_key.strip()
        if cleaned and not SAFE_API_KEY_RE.fullmatch(cleaned):
            raise HTTPException(
                status_code=400,
                detail="STEAM_API_KEY must be 4-128 alphanumeric, dot, dash, or underscore characters.",
            )
        cfg.save_steam_api_key(cleaned)
        active_metadata.steam_api_key = cfg.steam_api_key
        if watcher is not None and watcher.metadata_service is not None:
            watcher.metadata_service.steam_api_key = cfg.steam_api_key
        return _settings_payload()

    @app.post("/api/test-notification")
    def test_notification() -> dict:
        sent = active_notifier.send_test_notification()
        return {"sent": sent, "toast_enabled": active_notifier.enabled}

    def _profile_options_payload() -> dict:
        return {
            "ui_presets": UI_CODE_PRESETS,
            "ui_suggestions": UI_SUGGESTIONS,
            "options": {
                "avatar_presets": list(AVATAR_PRESETS),
                "background_presets": list(BACKGROUND_PRESETS),
                "avatar_frames": list(AVATAR_FRAMES),
                "background_modes": list(BACKGROUND_MODES),
                "unlock_chimes": list(UNLOCK_CHIME_PRESETS),
            },
        }

    def _profile_response_payload(override_profile: dict | None = None, share_id: str | None = None) -> dict:
        showcase = build_showcase_payload(
            db,
            profile_override=override_profile,
            spectator=False,
            status="unlocked",
            limit=25,
        )
        return {
            **showcase,
            "share": asdict(watch_share.status(share_id=share_id)),
            **_profile_options_payload(),
        }

    def _prepare_client_snapshot(raw_profile: dict[str, Any]) -> dict[str, Any]:
        cleaned = validate_profile_updates(raw_profile)
        merged = default_client_profile()
        merged.update(cleaned)
        return merged

    def _notify_profile_changed(share_id: str | None = None) -> None:
        event: dict[str, Any] = {"type": "profile_updated", "ts": int(time.time())}
        if share_id:
            event["share_id"] = share_id
        watch_hub.publish(event)

    @app.get("/api/profile/defaults")
    def get_profile_defaults(share_id: str | None = Query(default=None, max_length=64)) -> dict:
        safe_share = share_id if share_id and SAFE_SHARE_ID_RE.fullmatch(share_id) else None
        return _profile_response_payload(override_profile=default_client_profile(), share_id=safe_share)

    @app.get("/api/profile")
    def get_profile() -> dict:
        return _profile_response_payload()

    @app.put("/api/profile")
    async def update_profile(request: Request) -> dict:
        try:
            body = await request.json()
        except (OverflowError, RecursionError, TypeError, UnicodeDecodeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON body: {exc}") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Profile payload must be a JSON object.")
        try:
            cleaned = validate_profile_updates(body)
        except (OverflowError, RecursionError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        db.update_profile(cleaned)
        return _profile_response_payload()

    @app.post("/api/profile/preview")
    def preview_custom_ui(payload: ProfilePreviewRequest) -> dict:
        profile = default_client_profile()
        if payload.profile:
            try:
                profile.update(validate_profile_updates(payload.profile))
            except (OverflowError, RecursionError, TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        stats = db.get_stats()
        games = db.list_games()
        ach = db.list_achievements(status="unlocked", limit=10).get("items", [])
        safe_css = sanitize_custom_css(payload.custom_css)
        rendered_html = render_custom_html_template(
            payload.custom_html,
            profile=profile,
            stats=stats,
            games=games,
            achievements=ach,
        )
        return {"css": safe_css, "rendered_html": rendered_html}

    @app.post("/api/profile/media/sanitize/{kind}")
    async def sanitize_client_media_endpoint(kind: str, file: UploadFile = File(...)) -> dict:
        """Validate & re-encode an avatar or background image for strictly client-side storage."""
        if kind not in {"avatar", "background"}:
            raise HTTPException(status_code=400, detail="Media kind must be 'avatar' or 'background'.")
        max_bytes = MAX_AVATAR_BYTES if kind == "avatar" else MAX_BACKGROUND_BYTES
        raw = await file.read(max_bytes + 1)
        if not raw:
            raise HTTPException(status_code=400, detail="Uploaded image is empty.")
        if len(raw) > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Uploaded {kind} exceeds {max_bytes // (1024 * 1024)} MB size limit.",
            )
        try:
            data_uri = sanitize_image_to_data_uri(kind, raw)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"kind": kind, "data_uri": data_uri}

    @app.post("/api/profile/media/{kind}")
    async def upload_profile_media(kind: str, file: UploadFile = File(...)) -> dict:
        if kind not in {"avatar", "background"}:
            raise HTTPException(status_code=400, detail="Media kind must be 'avatar' or 'background'.")
        max_bytes = MAX_AVATAR_BYTES if kind == "avatar" else MAX_BACKGROUND_BYTES
        raw = await file.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Uploaded {kind} exceeds {max_bytes // (1024 * 1024)} MB size limit.",
            )
        try:
            rel_url = save_profile_media(profile_dir, kind, raw)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        field_name = "avatar_path" if kind == "avatar" else "background_path"
        db.update_profile({field_name: rel_url})
        return {"kind": kind, "url": rel_url, **_profile_response_payload()}

    @app.delete("/api/profile/media/{kind}")
    def clear_profile_media(kind: str) -> dict:
        if kind not in {"avatar", "background"}:
            raise HTTPException(status_code=400, detail="Media kind must be 'avatar' or 'background'.")
        delete_profile_media(profile_dir, kind)
        field_name = "avatar_path" if kind == "avatar" else "background_path"
        db.update_profile({field_name: ""})
        return {"kind": kind, "cleared": True, **_profile_response_payload()}

    @app.post("/api/profile/reset")
    def reset_profile_endpoint(clear_media: bool = Query(default=False)) -> dict:
        if clear_media:
            delete_profile_media(profile_dir, "avatar")
            delete_profile_media(profile_dir, "background")
        db.reset_profile(clear_media=clear_media)
        return _profile_response_payload()

    @app.post("/api/profile/share-token/rotate")
    def rotate_share_token_endpoint() -> dict:
        db.rotate_share_token()
        return {"share": asdict(watch_share.status())}

    @app.post("/api/share/publish")
    def publish_watch_share(request: Request, payload: PublishWatchShareRequest) -> dict:
        """Publish ONLY this client's profile pic, background, and custom UI code to its own watch link."""
        user, _ = _current_user_from_request(request)
        owner_id = int(user["id"]) if user is not None else None
        requested_share = (
            payload.share_id.strip()
            if payload.share_id and SAFE_SHARE_ID_RE.fullmatch(payload.share_id.strip())
            else None
        )
        try:
            merged = _prepare_client_snapshot(payload.profile)
        except (OverflowError, RecursionError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        # Ensure share slot exists first so media filenames bind cleanly to final share_id.
        try:
            final_share_id, final_secret, _ = db.create_or_update_watch_share(
                merged,
                share_id=requested_share,
                manage_secret=payload.manage_secret,
                owner_user_id=owner_id,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

        try:
            avatar_data = payload.profile.get("avatar_data")
            if avatar_data:
                merged["avatar_path"] = save_share_media_from_data_uri(
                    profile_dir, final_share_id, "avatar", str(avatar_data)
                )
            else:
                delete_share_media(profile_dir, final_share_id, "avatar")
                merged["avatar_path"] = ""

            bg_data = payload.profile.get("background_data")
            if bg_data:
                merged["background_path"] = save_share_media_from_data_uri(
                    profile_dir, final_share_id, "background", str(bg_data)
                )
            else:
                delete_share_media(profile_dir, final_share_id, "background")
                merged["background_path"] = ""
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        db.create_or_update_watch_share(
            merged,
            share_id=final_share_id,
            manage_secret=final_secret,
            owner_user_id=owner_id,
        )
        _notify_profile_changed(share_id=final_share_id)
        return {
            "share": asdict(watch_share.status(share_id=final_share_id)),
            "manage_secret": final_secret,
        }

    @app.post("/api/share/rotate")
    def rotate_client_watch_share(request: Request, payload: RotateShareRequest) -> dict:
        user, _ = _current_user_from_request(request)
        owner_id = int(user["id"]) if user is not None else None
        old_id = (
            payload.share_id.strip()
            if payload.share_id and SAFE_SHARE_ID_RE.fullmatch(payload.share_id.strip())
            else None
        )
        if old_id:
            try:
                deleted = db.delete_watch_share(
                    old_id,
                    manage_secret=str(payload.manage_secret or ""),
                    owner_user_id=owner_id,
                )
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            if deleted:
                delete_share_media(profile_dir, old_id)

        raw_prof = payload.profile or {}
        try:
            merged = _prepare_client_snapshot(raw_prof)
        except (OverflowError, RecursionError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        new_share_id, new_secret, _ = db.create_or_update_watch_share(merged, owner_user_id=owner_id)
        try:
            if raw_prof.get("avatar_data"):
                merged["avatar_path"] = save_share_media_from_data_uri(
                    profile_dir, new_share_id, "avatar", str(raw_prof["avatar_data"])
                )
            if raw_prof.get("background_data"):
                merged["background_path"] = save_share_media_from_data_uri(
                    profile_dir, new_share_id, "background", str(raw_prof["background_data"])
                )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        db.create_or_update_watch_share(
            merged,
            share_id=new_share_id,
            manage_secret=new_secret,
            owner_user_id=owner_id,
        )
        return {
            "share": asdict(watch_share.status(share_id=new_share_id)),
            "manage_secret": new_secret,
        }

    @app.get("/api/share/status")
    def get_share_status(share_id: str | None = Query(default=None, max_length=64)) -> dict:
        safe_share = share_id if share_id and SAFE_SHARE_ID_RE.fullmatch(share_id) else None
        return {"share": asdict(watch_share.status(share_id=safe_share))}

    @app.post("/api/share/live")
    def toggle_live_share(payload: LiveShareToggleRequest) -> dict:
        safe_share = (
            payload.share_id.strip()
            if payload.share_id and SAFE_SHARE_ID_RE.fullmatch(payload.share_id.strip())
            else None
        )
        try:
            state = (
                watch_share.start(share_id=safe_share)
                if payload.enabled
                else watch_share.stop(share_id=safe_share)
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        return {"share": asdict(state)}

    @app.post("/api/share/export.html")
    def export_client_showcase_html(payload: ExportShowcaseRequest) -> Response:
        try:
            merged = _prepare_client_snapshot(payload.profile)
            avatar_data = payload.profile.get("avatar_data")
            if avatar_data:
                raw_av = decode_and_sanitize_data_uri("avatar", str(avatar_data))
                merged["avatar_path"] = sanitize_image_to_data_uri("avatar", raw_av)
            bg_data = payload.profile.get("background_data")
            if bg_data:
                raw_bg = decode_and_sanitize_data_uri("background", str(bg_data))
                merged["background_path"] = sanitize_image_to_data_uri("background", raw_bg)
        except (OverflowError, RecursionError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        raw_name = re.sub(r"[^A-Za-z0-9_-]+", "_", str(merged.get("display_name") or "player")).strip("_")
        safe_filename = f"{raw_name or 'player'}-showcase.html"
        html_doc = build_share_html_export(
            db,
            static_dir=STATIC_DIR,
            profile_dir=profile_dir,
            covers_dir=covers_dir,
            icons_dir=icons_dir,
            profile_override=merged,
        )
        return Response(
            content=html_doc,
            media_type="text/html; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{safe_filename}"'},
        )

    @app.get("/api/share/export.html")
    def download_showcase_html(share_id: str | None = Query(default=None, max_length=64)) -> Response:
        profile_override = resolve_watch_profile(db, share_id) if share_id else None
        active_profile = profile_override or db.get_profile()
        raw_name = re.sub(r"[^A-Za-z0-9_-]+", "_", str(active_profile.get("display_name") or "player")).strip("_")
        safe_filename = f"{raw_name or 'player'}-showcase.html"
        html_doc = build_share_html_export(
            db,
            static_dir=STATIC_DIR,
            profile_dir=profile_dir,
            covers_dir=covers_dir,
            icons_dir=icons_dir,
            profile_override=profile_override,
        )
        return Response(
            content=html_doc,
            media_type="text/html; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{safe_filename}"'},
        )

    register_watch_routes(
        app,
        db,
        templates=templates,
        watcher=watcher,
        watch_hub=watch_hub,
        shutdown_flag=shutdown_flag,
    )

    def _valid_room_id(raw_room: str) -> str:
        cleaned = (raw_room or "global").strip()
        if cleaned == "global" or SAFE_SHARE_ID_RE.fullmatch(cleaned):
            return cleaned
        raise HTTPException(status_code=400, detail="Invalid chat/call room_id.")

    @app.get("/api/chat/messages")
    def get_chat_messages(
        request: Request,
        room_id: str = Query(default="global", max_length=64),
        limit: int = Query(default=60, ge=1, le=200),
    ) -> dict:
        user, _ = _current_user_from_request(request)
        if user is None:
            raise HTTPException(
                status_code=401,
                detail="Sign in or create an account to use Live Chat & Voice Calls.",
            )
        safe_room = _valid_room_id(room_id)
        return {"room_id": safe_room, "messages": db.list_chat_messages(safe_room, limit=limit)}

    @app.post("/api/chat/messages")
    def post_chat_message(request: Request, payload: ChatMessageRequest) -> dict:
        user, _ = _current_user_from_request(request)
        if user is None:
            raise HTTPException(
                status_code=401,
                detail="Sign in or create an account to use Live Chat & Voice Calls.",
            )
        safe_room = _valid_room_id(payload.room_id)
        clean_body = re.sub(r"[\x00-\x09\x0b-\x1f\x7f]", "", payload.body).strip()[:500]
        if not clean_body:
            raise HTTPException(status_code=400, detail="Chat message cannot be empty.")

        sender_id = int(user["id"])
        sender_name = str(user["display_name"] or user["email"])[:48]

        msg = db.add_chat_message(
            room_id=safe_room,
            sender_user_id=sender_id,
            sender_name=sender_name,
            body=clean_body,
        )
        watch_hub.publish({"type": "chat_message", "message": msg})
        return {"message": msg}

    @app.post("/api/call/signal")
    def post_call_signal(request: Request, payload: CallSignalRequest) -> dict:
        user, _ = _current_user_from_request(request)
        if user is None:
            raise HTTPException(
                status_code=401,
                detail="Sign in or create an account to use Live Chat & Voice Calls.",
            )
        safe_room = _valid_room_id(payload.room_id)
        kind = payload.kind.strip().lower()
        if kind not in {"join", "offer", "answer", "ice", "hangup"}:
            raise HTTPException(status_code=400, detail="Unsupported call signal kind.")
        sender_name = str(user["display_name"])
        watch_hub.publish(
            {
                "type": "call_signal",
                "room_id": safe_room,
                "kind": kind,
                "sender_id": payload.sender_id,
                "sender_name": sender_name,
                "payload": payload.payload,
            }
        )
        return {"sent": True}

    @app.get("/api/events")
    async def stream_events(request: Request) -> StreamingResponse:
        if watcher is None:
            async def static_stream():
                yield f"data: {json.dumps({'type': 'connected', 'watcher_active': False})}\n\n"
            return StreamingResponse(static_stream(), media_type="text/event-stream")

        user, _ = _current_user_from_request(request)
        sub_queue = watcher.subscribe()
        hub_queue = watch_hub.subscribe()

        async def event_generator():
            try:
                yield f"data: {json.dumps({'type': 'connected', 'watcher_active': True})}\n\n"
                while not shutdown_flag["stopping"]:
                    if await request.is_disconnected():
                        break
                    sent_any = False
                    for source_q in (sub_queue, hub_queue):
                        try:
                            payload = source_q.get_nowait()
                            if user is None and payload.get("type") in {"chat_message", "call_signal"}:
                                continue
                            yield f"data: {json.dumps(payload)}\n\n"
                            sent_any = True
                        except queue.Empty:
                            pass
                    if not sent_any:
                        await asyncio.sleep(0.5)
                        yield ": keepalive\n\n"
            except asyncio.CancelledError:
                pass
            finally:
                watcher.unsubscribe(sub_queue)
                watch_hub.unsubscribe(hub_queue)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    class _DashboardAuthMiddleware:
        """Gate dashboard & management endpoints once player accounts exist and enforce CSRF."""

        def __init__(self, asgi_app: Any) -> None:
            self.asgi_app = asgi_app

        async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
            if scope.get("type") != "http":
                await self.asgi_app(scope, receive, send)
                return

            path = str(scope.get("path") or "/")
            method = str(scope.get("method") or "GET").upper()
            raw_headers = scope.get("headers") or ()

            cookies = _extract_cookies(raw_headers)
            sid = verify_signed_session_cookie(cookies.get(SESSION_COOKIE_NAME), hmac_key)
            user = db.get_session_user(sid) if sid else None
            scope.setdefault("state", {})
            scope["state"]["user"] = user
            scope["state"]["session_id"] = sid if user is not None else None
            scope["state"]["auth_checked"] = True

            # Check cross-site state changes when session-gated or auth routes.
            if method in {"POST", "PUT", "PATCH", "DELETE"}:
                req_proxy = Request(scope)
                if not is_safe_same_origin(req_proxy):
                    resp = JSONResponse({"detail": "Cross-origin state-changing request rejected."}, status_code=403)
                    await resp(scope, receive, send)
                    return

            # Public paths always allowed (even when player accounts exist).
            is_public_watch_export = False
            if path == "/api/share/export.html" and method == "GET":
                req_proxy = Request(scope)
                q_share = (req_proxy.query_params.get("share_id") or "").strip()
                is_public_watch_export = bool(q_share)

            is_public = (
                path == "/login"
                or path == "/api/health"
                or path in {"/api/auth/status", "/api/auth/login", "/api/auth/register", "/api/auth/logout"}
                or path.startswith("/static/")
                or path.startswith("/watch/")
                or path.startswith("/api/watch/")
                or is_public_watch_export
            )

            if not is_public and user is None and _is_login_enforced():
                if method == "GET" and not path.startswith("/api/") and path != "/openapi.json":
                    resp = RedirectResponse(url="/login", status_code=303, headers={"Cache-Control": "no-store"})
                    await resp(scope, receive, send)
                    return
                resp = JSONResponse(
                    {"detail": "Authentication required.", "login_url": "/login"},
                    status_code=401,
                    headers={"Cache-Control": "no-store"},
                )
                await resp(scope, receive, send)
                return

            await self.asgi_app(scope, receive, send)

    app.add_middleware(_DashboardAuthMiddleware)
    install_request_guards(app, max_body_bytes=MAX_REQUEST_BODY_BYTES)
    return app
