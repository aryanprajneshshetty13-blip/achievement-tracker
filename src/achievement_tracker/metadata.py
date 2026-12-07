"""Optional online Steam Storefront & Web API schema enrichment with offline caching."""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import math
import os
import re
import threading
import time
from pathlib import Path
from typing import Callable, Sequence
from urllib.parse import urljoin, urlparse

import httpx

from .db import TrackerDB
from .models import MetadataSyncSummary, RaritySyncSummary, SchemaEntry
from .parsers import is_safe_app_id, sanitize_app_id

logger = logging.getLogger(__name__)

STEAM_APPDETAILS_URL = "https://store.steampowered.com/api/appdetails"
STEAM_SCHEMA_URL = "https://api.steampowered.com/ISteamUserStats/GetSchemaForGame/v2/"
STEAM_GLOBAL_PERCENTAGES_URL = "https://api.steampowered.com/ISteamUserStats/GetGlobalAchievementPercentagesForApp/v0002/"
STEAM_COMMUNITY_STATS_URL = "https://steamcommunity.com/stats/{app_id}/achievements/"
STEAM_ICON_CDN_URL = "https://steamcdn-a.akamaihd.net/steamcommunity/public/images/apps/{app_id}/{filename}"
ALLOWED_IMAGE_SCHEMES = frozenset({"https"})
STEAM_IMAGE_ALLOWED_HOSTS = frozenset({"steamcdn-a.akamaihd.net", "steamuserimages-a.akamaihd.net"})
STEAM_IMAGE_ALLOWED_SUFFIXES = (".steamstatic.com", ".steampowered.com", ".steamcommunity.com")
MAX_COVER_BYTES = 5 * 1024 * 1024
MAX_ICON_BYTES = 2 * 1024 * 1024
_KEY_REDACT_RE = re.compile(r"([?&]key=)[^&\s]+", re.IGNORECASE)
_SAFE_ICON_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}\.(?:jpg|jpeg|png)$", re.IGNORECASE)


class _RedactSteamKeyFilter(logging.Filter):
    """Ensure STEAM_API_KEY query parameters are never written to logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str) and "key=" in record.msg.lower():
            record.msg = _KEY_REDACT_RE.sub(r"\1***", record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    _KEY_REDACT_RE.sub(r"\1***", a) if isinstance(a, str) else a
                    for a in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: (_KEY_REDACT_RE.sub(r"\1***", v) if isinstance(v, str) else v)
                    for k, v in record.args.items()
                }
        return True


logging.getLogger("httpx").addFilter(_RedactSteamKeyFilter())
logging.getLogger("httpcore").addFilter(_RedactSteamKeyFilter())


def is_valid_steam_app_id(app_id: str) -> bool:
    """Return True if app_id is a safe strictly numeric Steam AppID."""
    return is_safe_app_id(app_id) and app_id.isdigit() and 1 <= len(app_id) <= 12


def safe_cover_dest(covers_dir: Path, app_id: str) -> Path:
    """Resolve covers/{app_id}.jpg strictly inside covers_dir (preventing traversal)."""
    safe_id = sanitize_app_id(app_id)
    if not safe_id.isdigit():
        raise ValueError(f"Steam AppID must be numeric: {app_id!r}")

    root = covers_dir.expanduser().resolve(strict=False)
    dest = (root / f"{safe_id}.jpg").resolve(strict=False)
    if not dest.is_relative_to(root):
        raise ValueError(f"Unsafe cover path traversal rejected for {app_id!r}")
    return dest


def safe_icon_dest(icons_dir: Path, app_id: str, achievement_id: str) -> Path:
    """Resolve icons/{app_id}/{safe_achievement}.jpg strictly inside icons_dir."""
    safe_id = sanitize_app_id(app_id)
    if not safe_id.isdigit():
        raise ValueError(f"Steam AppID must be numeric: {app_id!r}")
    if not achievement_id or "\x00" in achievement_id:
        raise ValueError("Invalid achievement_id for icon cache")

    root = icons_dir.expanduser().resolve(strict=False)
    app_dir = (root / safe_id).resolve(strict=False)
    if not app_dir.is_relative_to(root):
        raise ValueError(f"Unsafe icon directory traversal rejected for {app_id!r}")

    sanitized = re.sub(r"[^A-Za-z0-9._-]", "_", achievement_id).strip(".")
    if not sanitized or sanitized != achievement_id or len(sanitized) > 48:
        digest = hashlib.sha256(achievement_id.encode("utf-8")).hexdigest()[:8]
        prefix = sanitized[:40] if sanitized else "ach"
        stem = f"{prefix}_{digest}"
    else:
        stem = sanitized

    dest = (app_dir / f"{stem}.jpg").resolve(strict=False)
    if not dest.is_relative_to(app_dir):
        raise ValueError(f"Unsafe icon path traversal rejected for {achievement_id!r}")
    return dest


def is_safe_steam_image_url(
    image_url: str, *, extra_allowed_hosts: Sequence[str] = ()
) -> bool:
    """Validate that a downloaded image URL targets an official HTTPS Steam host (no SSRF)."""
    cleaned = str(image_url or "").strip()
    if not cleaned or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        return False

    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ALLOWED_IMAGE_SCHEMES:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        return False
    try:
        ipaddress.ip_address(hostname)
        return False
    except ValueError:
        pass

    extra_norm = {h.strip().lower().rstrip(".") for h in extra_allowed_hosts if h and h.strip()}
    if hostname in STEAM_IMAGE_ALLOWED_HOSTS or hostname in extra_norm:
        return True
    return any(hostname.endswith(suffix) for suffix in STEAM_IMAGE_ALLOWED_SUFFIXES)


def _find_achievements_list(obj: object, *, _depth: int = 0) -> list[dict]:
    if _depth > 32:
        return []
    if isinstance(obj, dict):
        candidate = obj.get("achievements")
        if isinstance(candidate, list) and candidate and isinstance(candidate[0], dict):
            if "api_name" in candidate[0] or "name" in candidate[0]:
                return candidate
        for value in obj.values():
            found = _find_achievements_list(value, _depth=_depth + 1)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_achievements_list(item, _depth=_depth + 1)
            if found:
                return found
    return []


def _extract_balanced_array(text: str, bracket_start: int) -> str | None:
    depth = 0
    in_string = False
    escaped = False
    for idx in range(bracket_start, len(text)):
        ch = text[idx]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return text[bracket_start : idx + 1]
    return None


def _is_unescaped_quote(text: str, idx: int) -> bool:
    if text[idx] != '"':
        return False
    backslashes = 0
    pos = idx - 1
    while pos >= 0 and text[pos] == "\\":
        backslashes += 1
        pos -= 1
    return backslashes % 2 == 0


def parse_steamcommunity_achievements_html(html: str) -> list[dict]:
    """Extract achievement objects from public steamcommunity.com/stats/{app_id}/achievements/ SSR HTML."""
    import json

    escaped_match = re.search(r'\\"achievements\\"\s*:\s*\[', html)
    if escaped_match is not None:
        escaped_pos = escaped_match.start()
        start = escaped_pos - 1
        while start >= 0 and not _is_unescaped_quote(html, start):
            start -= 1
        end = escaped_pos
        while end < len(html) and not _is_unescaped_quote(html, end):
            end += 1
        if start >= 0 and end < len(html):
            try:
                decoded = json.loads(html[start : end + 1])
                if isinstance(decoded, str):
                    data = json.loads(decoded)
                    found = _find_achievements_list(data)
                    if found:
                        return found
            except ValueError:
                pass

    unescaped_match = re.search(r'"achievements"\s*:\s*\[', html)
    if unescaped_match is not None:
        bracket_idx = html.find("[", unescaped_match.start())
        if bracket_idx != -1:
            raw_arr = _extract_balanced_array(html, bracket_idx)
            if raw_arr:
                try:
                    loaded = json.loads(raw_arr)
                    if isinstance(loaded, list):
                        return [item for item in loaded if isinstance(item, dict)]
                except ValueError:
                    pass

    return []


class SteamMetadataService:
    """Queries Steam Storefront & optional GetSchemaForGame with rate-limit backoff."""

    def __init__(
        self,
        db: TrackerDB,
        covers_dir: Path,
        *,
        icons_dir: Path | None = None,
        steam_api_key: str = "",
        timeout_seconds: float = 3.0,
        delay_seconds: float = 1.5,
        backoff_base_seconds: float = 2.0,
        max_429_retries: int = 3,
        sleep_fn: Callable[[float], None] = time.sleep,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.db = db
        self.covers_dir = covers_dir.expanduser().resolve(strict=False)
        self.icons_dir = (
            icons_dir.expanduser().resolve(strict=False)
            if icons_dir is not None
            else (self.covers_dir.parent / "icons").resolve(strict=False)
        )
        self.steam_api_key = steam_api_key.strip()
        self.timeout_seconds = max(0.5, float(timeout_seconds))
        self.delay_seconds = max(0.0, float(delay_seconds))
        self.backoff_base_seconds = max(0.0, float(backoff_base_seconds))
        self.max_429_retries = max(0, int(max_429_retries))
        self._sleep = sleep_fn
        self._transport = transport
        self._sync_lock = threading.Lock()

    def _build_client(self) -> httpx.Client:
        kwargs: dict = {
            "timeout": httpx.Timeout(self.timeout_seconds),
            "follow_redirects": True,
            "headers": {"User-Agent": "AchievementTracker/0.1 (Offline Desktop Client)"},
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.Client(**kwargs)

    def _get_with_backoff(
        self, client: httpx.Client, url: str, *, params: dict[str, str]
    ) -> tuple[str, httpx.Response | None]:
        """Execute GET with exponential backoff on HTTP 429."""
        for attempt in range(self.max_429_retries + 1):
            try:
                response = client.get(url, params=params)
            except (httpx.TimeoutException, httpx.RequestError) as exc:
                logger.debug("Network unreachable for %s: %s", url, exc)
                return "offline", None

            if response.status_code != 429:
                return "ok", response

            if attempt >= self.max_429_retries:
                logger.warning("Steam returned HTTP 429 after %d retries", attempt)
                return "rate_limited", response

            retry_after = response.headers.get("Retry-After", "").strip()
            delay = self.backoff_base_seconds * (2**attempt)
            if retry_after.isdigit():
                delay = max(delay, min(float(retry_after), 30.0))
            if delay > 0:
                logger.info("Steam HTTP 429 rate limit hit; backing off %.2fs", delay)
                self._sleep(delay)

        return "rate_limited", None

    def _query_appdetails(
        self, client: httpx.Client, app_id: str
    ) -> tuple[str, str | None, str | None]:
        """Return (status, official_name, header_image_url) for one numeric AppID."""
        if not is_valid_steam_app_id(app_id):
            return "not_found", None, None

        net_status, response = self._get_with_backoff(
            client, STEAM_APPDETAILS_URL, params={"appids": app_id}
        )
        if net_status != "ok" or response is None:
            return net_status, None, None

        if response.status_code == 403:
            logger.warning("Steam Storefront returned HTTP 403 on AppID %s", app_id)
            return "rate_limited", None, None

        if response.status_code != 200:
            return ("offline" if response.status_code >= 500 else "not_found"), None, None

        try:
            payload = response.json()
        except ValueError:
            return "not_found", None, None

        if not isinstance(payload, dict):
            return "not_found", None, None

        entry = payload.get(app_id)
        if not isinstance(entry, dict) or not entry.get("success"):
            return "not_found", None, None

        data = entry.get("data")
        if not isinstance(data, dict):
            return "not_found", None, None

        name = str(data.get("name") or "").strip() or None
        header_image = str(data.get("header_image") or "").strip() or None
        return "ok", name, header_image

    def _download_image(
        self, client: httpx.Client, image_url: str, dest: Path, max_bytes: int
    ) -> bool:
        """Validate HTTPS Steam host, download image bytes safely (no SSRF redirects), and write."""
        current_url = str(image_url or "").strip()
        resp: httpx.Response | None = None
        for _hop in range(3):
            if not is_safe_steam_image_url(current_url):
                logger.warning("Rejected unsafe image URL: %s", current_url)
                return False
            try:
                resp = client.get(current_url, follow_redirects=False)
            except (httpx.TimeoutException, httpx.RequestError):
                return False

            if resp.status_code in {301, 302, 303, 307, 308}:
                location = resp.headers.get("location", "").strip()
                if not location:
                    return False
                current_url = urljoin(current_url, location)
                continue
            break
        else:
            logger.warning("Rejected image download after excessive redirects: %s", image_url)
            return False

        if resp is None or resp.status_code != 200:
            return False

        dest.parent.mkdir(parents=True, exist_ok=True)
        content = resp.content
        if not content or len(content) > max_bytes:
            return False

        tmp_path = dest.with_name(f"{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp_path.write_bytes(content)
            os.replace(tmp_path, dest)
            return True
        except OSError as exc:
            if dest.is_file() and dest.stat().st_size > 0:
                return True
            logger.warning("Failed to write cached image %s: %s", dest.name, exc)
            return False
        finally:
            try:
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _download_cover(self, client: httpx.Client, app_id: str, image_url: str) -> str:
        dest = safe_cover_dest(self.covers_dir, app_id)
        if self._download_image(client, image_url, dest, MAX_COVER_BYTES):
            return f"/static/covers/{app_id}.jpg"
        return ""

    def _download_achievement_icon(
        self, client: httpx.Client, app_id: str, achievement_id: str, image_url: str
    ) -> str:
        dest = safe_icon_dest(self.icons_dir, app_id, achievement_id)
        if dest.is_file() and dest.stat().st_size > 0:
            return f"/static/icons/{app_id}/{dest.name}"
        if self._download_image(client, image_url, dest, MAX_ICON_BYTES):
            return f"/static/icons/{app_id}/{dest.name}"
        return ""

    def _cache_schema_items(
        self,
        client: httpx.Client,
        app_id: str,
        items: list[dict],
        *,
        from_community: bool,
    ) -> int:
        entries: list[SchemaEntry] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            if from_community:
                ach_id = str(item.get("api_name") or item.get("name") or "").strip()
                display_name = str(item.get("name") or "").strip() or ach_id
                icon_file = str(item.get("icon_achieved") or "").strip()
                icon_url = (
                    STEAM_ICON_CDN_URL.format(app_id=app_id, filename=icon_file)
                    if _SAFE_ICON_FILENAME_RE.fullmatch(icon_file)
                    else ""
                )
            else:
                ach_id = str(item.get("name") or "").strip()
                display_name = str(item.get("displayName") or "").strip() or ach_id
                icon_url = str(item.get("icon") or "").strip()

            if not ach_id:
                continue
            description = str(item.get("description") or "").strip()
            try:
                hidden = bool(int(item.get("hidden", 0) or 0))
            except (TypeError, ValueError):
                hidden = bool(item.get("hidden", False))

            icon_path = ""
            if icon_url:
                try:
                    icon_path = self._download_achievement_icon(
                        client, app_id, ach_id, icon_url
                    )
                except ValueError:
                    icon_path = ""

            entries.append(
                SchemaEntry(
                    achievement_id=ach_id,
                    display_name=display_name,
                    description=description,
                    hidden=hidden,
                    icon_path=icon_path,
                )
            )

        imported = self.db.import_schema(app_id, entries) if entries else 0
        self.db.mark_schema_fetched(app_id, 1)
        return imported

    def _query_steamcommunity_schema(
        self, client: httpx.Client, app_id: str
    ) -> tuple[str, int]:
        """Fetch key-free public Steam Community achievement schema and cache icons."""
        url = STEAM_COMMUNITY_STATS_URL.format(app_id=app_id)
        net_status, response = self._get_with_backoff(client, url, params={})
        if net_status != "ok" or response is None:
            return net_status, 0

        if response.status_code == 403:
            return "rate_limited", 0
        if response.status_code != 200:
            if response.status_code >= 500:
                return "offline", 0
            self.db.mark_schema_fetched(app_id, 1)
            return "not_found", 0

        raw_achievements = parse_steamcommunity_achievements_html(response.text)
        if not raw_achievements:
            self.db.mark_schema_fetched(app_id, 1)
            return "not_found", 0

        imported = self._cache_schema_items(
            client, app_id, raw_achievements, from_community=True
        )
        return "ok", imported

    def _query_and_cache_schema(
        self, client: httpx.Client, app_id: str
    ) -> tuple[str, int]:
        """Fetch achievement names, descriptions, and icons (API key if set, else public Community)."""
        if not is_valid_steam_app_id(app_id):
            return "skipped", 0

        if not self.steam_api_key:
            return self._query_steamcommunity_schema(client, app_id)

        net_status, response = self._get_with_backoff(
            client,
            STEAM_SCHEMA_URL,
            params={"key": self.steam_api_key, "appid": app_id, "l": "english"},
        )
        if net_status != "ok" or response is None:
            return net_status, 0

        if response.status_code in {401, 403}:
            logger.warning(
                "Steam Web API rejected STEAM_API_KEY (HTTP %d); falling back to public Steam Community.",
                response.status_code,
            )
            return self._query_steamcommunity_schema(client, app_id)

        if response.status_code != 200:
            return ("offline" if response.status_code >= 500 else "not_found"), 0

        try:
            payload = response.json()
        except ValueError:
            return self._query_steamcommunity_schema(client, app_id)

        game = payload.get("game") if isinstance(payload, dict) else None
        available = game.get("availableGameStats") if isinstance(game, dict) else None
        raw_achievements = (
            available.get("achievements") if isinstance(available, dict) else None
        )
        if not isinstance(raw_achievements, list) or not raw_achievements:
            return self._query_steamcommunity_schema(client, app_id)

        imported = self._cache_schema_items(
            client, app_id, raw_achievements, from_community=False
        )
        return "ok", imported

    def sync_missing_metadata(
        self,
        *,
        app_ids: Sequence[str] | None = None,
        force: bool = False,
    ) -> MetadataSyncSummary:
        """Enrich game titles/covers and achievement schemas with backoff & offline fallback."""
        with self._sync_lock:
            store_candidates = (
                [aid for aid in app_ids if is_valid_steam_app_id(aid)]
                if app_ids is not None
                else self.db.list_games_needing_metadata(force=force)
            )
            schema_candidates = (
                [aid for aid in app_ids if is_valid_steam_app_id(aid)]
                if app_ids is not None
                else self.db.list_games_needing_schema(force=force)
            )
            if not store_candidates and not schema_candidates:
                return MetadataSyncSummary()

            checked = 0
            updated = 0
            schemas_checked = 0
            schemas_updated = 0
            failed_offline = 0
            consecutive_offline = 0
            rate_limited = False
            updated_ids: list[str] = []

            with self._build_client() as client:
                for idx, app_id in enumerate(store_candidates):
                    checked += 1
                    status, name, header_image = self._query_appdetails(client, app_id)

                    if status == "rate_limited":
                        rate_limited = True
                        break

                    if status == "offline":
                        failed_offline += 1
                        consecutive_offline += 1
                        if consecutive_offline >= 2:
                            logger.info(
                                "Steam Storefront appears offline; skipping remaining lookups."
                            )
                            break
                    else:
                        consecutive_offline = 0

                    if status == "not_found":
                        self.db.save_game_metadata(app_id, metadata_fetched=1)
                    elif status == "ok":
                        cover_path = ""
                        if header_image:
                            cover_path = self._download_cover(client, app_id, header_image)
                        self.db.save_game_metadata(
                            app_id,
                            name=name,
                            cover_url=header_image or "",
                            cover_path=cover_path,
                            metadata_fetched=1,
                        )
                        updated += 1
                        updated_ids.append(app_id)

                    if self.delay_seconds > 0 and (
                        idx + 1 < len(store_candidates) or schema_candidates
                    ):
                        self._sleep(self.delay_seconds)

                # Run achievement schema & icon pass (works key-free via public Steam Community).
                if not rate_limited and consecutive_offline < 2:
                    for idx, app_id in enumerate(schema_candidates):
                        schemas_checked += 1
                        s_status, imported = self._query_and_cache_schema(client, app_id)
                        if s_status == "rate_limited":
                            rate_limited = True
                            break
                        if s_status == "offline":
                            failed_offline += 1
                            consecutive_offline += 1
                            if consecutive_offline >= 2:
                                break
                        else:
                            consecutive_offline = 0
                        if s_status == "ok" and imported > 0:
                            schemas_updated += 1
                            if app_id not in updated_ids:
                                updated_ids.append(app_id)

                        if self.delay_seconds > 0 and idx + 1 < len(schema_candidates):
                            self._sleep(self.delay_seconds)

            return MetadataSyncSummary(
                checked=checked,
                updated=updated,
                schemas_checked=schemas_checked,
                schemas_updated=schemas_updated,
                failed_offline=failed_offline,
                rate_limited=rate_limited,
                updated_app_ids=updated_ids,
            )

    def _query_global_rarity(
        self, client: httpx.Client, app_id: str
    ) -> tuple[str, dict[str, float]]:
        """Query Steam's key-free GlobalAchievementPercentages endpoint for one numeric AppID."""
        if not is_valid_steam_app_id(app_id):
            return "not_found", {}

        net_status, response = self._get_with_backoff(
            client,
            STEAM_GLOBAL_PERCENTAGES_URL,
            params={"gameid": app_id, "format": "json"},
        )
        if net_status != "ok" or response is None:
            return net_status, {}

        if response.status_code == 403:
            return "rate_limited", {}
        if response.status_code != 200:
            return ("offline" if response.status_code >= 500 else "not_found"), {}

        try:
            payload = response.json()
        except ValueError:
            return "not_found", {}

        root = payload.get("achievementpercentages") if isinstance(payload, dict) else None
        raw_items = root.get("achievements") if isinstance(root, dict) else None
        if not isinstance(raw_items, list):
            return "not_found", {}

        percentages: dict[str, float] = {}
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            try:
                pct = float(item.get("percent"))  # type: ignore[arg-type]
            except (TypeError, ValueError, OverflowError):
                continue
            if not math.isfinite(pct):
                continue
            percentages[name] = max(0.0, min(100.0, pct))
        return "ok", percentages

    def sync_rarity_percentages(
        self,
        *,
        app_ids: Sequence[str] | None = None,
        force: bool = False,
    ) -> RaritySyncSummary:
        """Fetch key-free global Steam unlock percentages with offline & 429 handling."""
        with self._sync_lock:
            candidates = (
                [aid for aid in app_ids if is_valid_steam_app_id(aid)]
                if app_ids is not None
                else self.db.list_games_needing_rarity(force=force)
            )
            if not candidates:
                return RaritySyncSummary()

            checked = 0
            updated = 0
            achievements_updated = 0
            failed_offline = 0
            consecutive_offline = 0
            rate_limited = False
            updated_ids: list[str] = []

            with self._build_client() as client:
                for idx, app_id in enumerate(candidates):
                    checked += 1
                    status, percentages = self._query_global_rarity(client, app_id)

                    if status == "rate_limited":
                        rate_limited = True
                        break

                    if status == "offline":
                        failed_offline += 1
                        consecutive_offline += 1
                        if consecutive_offline >= 2:
                            logger.info(
                                "Steam rarity endpoint unreachable; skipping remaining lookups."
                            )
                            break
                    else:
                        consecutive_offline = 0
                        if status == "ok" and percentages:
                            rows_changed = self.db.save_game_rarity(
                                app_id, percentages, rarity_fetched=1
                            )
                            if rows_changed > 0:
                                updated += 1
                                achievements_updated += rows_changed
                                updated_ids.append(app_id)
                        elif status == "not_found":
                            self.db.save_game_rarity(app_id, {}, rarity_fetched=1)

                    if self.delay_seconds > 0 and idx + 1 < len(candidates):
                        self._sleep(self.delay_seconds)

            return RaritySyncSummary(
                checked=checked,
                updated=updated,
                achievements_updated=achievements_updated,
                failed_offline=failed_offline,
                rate_limited=rate_limited,
                updated_app_ids=updated_ids,
            )
