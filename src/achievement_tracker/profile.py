"""Custom player profile management, UI code sanitization, showcase HTML export, and LAN watch server."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import io
import json
import logging
import math
import mimetypes
import queue
import re
import secrets
import socket
import threading
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from PIL import Image, ImageOps, ImageSequence, UnidentifiedImageError

from .config import TrackerConfig
from .db import VALID_SORT_MODES, VALID_STATUS_FILTERS, TrackerDB
from .parsers import sanitize_app_id
from .resources import (
    get_default_covers_dir,
    get_default_icons_dir,
    get_default_profile_dir,
    get_package_dir,
)

logger = logging.getLogger(__name__)

MAX_AVATAR_BYTES = 5 * 1024 * 1024
MAX_BACKGROUND_BYTES = 12 * 1024 * 1024
MAX_REQUEST_BODY_BYTES = 25 * 1024 * 1024
MAX_IMAGE_PIXELS = 36_000_000
MAX_CUSTOM_CSS_LEN = 32_000
MAX_CUSTOM_HTML_LEN = 32_000

HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
SAFE_SHARE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
DATA_IMAGE_URI_RE = re.compile(r"^data:image/(?:png|jpeg|jpg|webp|gif);base64,([A-Za-z0-9+/=\s]+)$", flags=re.IGNORECASE)

AVATAR_PRESETS = ("trophy", "knight", "flame", "crown", "cyber", "skull")
BACKGROUND_PRESETS = ("nebula", "ember", "cyber", "abyss", "emerald", "obsidian")
AVATAR_FRAMES = ("gold", "neon", "emerald", "crimson", "minimal", "none")
BACKGROUND_MODES = ("cover", "contain", "tile")
UNLOCK_CHIME_PRESETS = ("gold_fanfare", "retro_coin", "hollow_bell", "crystal", "silent")

UI_CODE_PRESETS: dict[str, dict[str, str]] = {
    "cyberpunk": {
        "label": "Cyberpunk Neon HUD",
        "css": """/* Cyberpunk Neon HUD Theme */
:root {
  --bg: #070914;
  --bg-elevated: #0d1328;
  --bg-card: #121b38;
  --gold: #22d3ee;
  --indigo: #ec4899;
}
.profile-hero {
  border-color: rgba(34, 211, 238, 0.45);
  box-shadow: 0 0 28px rgba(34, 211, 238, 0.14);
}
.ach-card.earned {
  border-left: 3px solid #22d3ee;
  box-shadow: inset 0 0 18px rgba(236, 72, 153, 0.08);
}
.custom-hud-bar {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  padding: 12px 16px;
  border-radius: 10px;
  border: 1px solid rgba(34, 211, 238, 0.45);
  background: linear-gradient(90deg, rgba(34, 211, 238, 0.12), rgba(236, 72, 153, 0.12));
  font-family: var(--font-mono);
  font-size: 0.84rem;
}""",
        "html": """<div class="custom-hud-bar">
  <span><strong>NEURAL LINK // {{player_name}}</strong> {{handle}}</span>
  <span>TROPHIES: <strong>{{unlocked_count}}</strong> / {{total_achievements}} ({{completion_pct}}%)</span>
  <span>LATEST: <strong>{{latest_game}}</strong></span>
</div>""",
    },
    "souls": {
        "label": "Gothic Gold Sanctuary",
        "css": """/* Gothic Gold Sanctuary Theme */
:root {
  --bg: #0c090a;
  --bg-elevated: #151012;
  --bg-card: #1d1518;
  --gold: #e5b869;
  --indigo: #9f2d3c;
}
.profile-hero {
  border-color: rgba(229, 184, 105, 0.42);
}
.sanctuary-crest {
  text-align: center;
  padding: 12px 18px;
  border: 1px solid rgba(229, 184, 105, 0.35);
  border-radius: 10px;
  background: linear-gradient(180deg, rgba(159, 45, 60, 0.18), rgba(21, 16, 18, 0.85));
  letter-spacing: 0.04em;
  color: #f3dfb6;
}""",
        "html": """<div class="sanctuary-crest">
  <strong>&#9876; {{player_name}} — {{player_title}}</strong>
  <div><em>"{{bio}}"</em> · {{unlocked_count}} Oaths Fulfilled across {{total_games}} Realms</div>
</div>""",
    },
    "streamer": {
        "label": "Minimal Streamer Ticker",
        "css": """/* Clean Streamer Overlay Ticker */
.stream-ticker {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  align-items: center;
  justify-content: space-between;
  padding: 10px 16px;
  border-radius: 999px;
  border: 1px solid rgba(52, 211, 153, 0.35);
  background: rgba(12, 18, 30, 0.82);
}
.stream-badge {
  color: #34d399;
  font-weight: 700;
}""",
        "html": """<div class="stream-ticker">
  <span class="stream-badge">&#9679; {{status_text}}</span>
  <span>{{player_name}} · <strong>{{completion_pct}}%</strong> Total Completion</span>
  <span>Unlocked: <strong>{{unlocked_count}}</strong></span>
</div>""",
    },
}

UI_SUGGESTIONS: list[dict[str, str]] = [
    {
        "id": "glass_cards",
        "title": "Glassmorphic Cards",
        "category": "CSS Style",
        "description": "Soft translucent backdrop blur and bright borders on stats & achievement cards.",
        "css": """.stat-card, .ach-card, .sidebar, .content-panel {
  background: rgba(18, 26, 44, 0.68);
  backdrop-filter: blur(10px);
  border-color: rgba(148, 163, 184, 0.24);
}""",
        "html": "",
    },
    {
        "id": "compact_grid",
        "title": "2-Column Trophy Grid",
        "category": "Layout",
        "description": "Display achievements side-by-side in a responsive 2-column grid on desktop.",
        "css": """.achievements-list {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(340px, 1fr));
  gap: 10px;
}""",
        "html": "",
    },
    {
        "id": "gold_pulse",
        "title": "Gold Trophy Glow",
        "category": "CSS Effect",
        "description": "Adds a subtle golden highlight & border glow to unlocked achievements.",
        "css": """.ach-card.earned {
  border-left: 4px solid var(--gold);
  box-shadow: 0 0 18px rgba(245, 185, 66, 0.12);
}
.ach-card.earned .ach-icon {
  box-shadow: 0 0 12px rgba(245, 185, 66, 0.28);
}""",
        "html": "",
    },
    {
        "id": "minimal_focus",
        "title": "Compact Clean Feed",
        "category": "Layout",
        "description": "Tighter card spacing and muted locked entries so earned trophies stand out.",
        "css": """.ach-card { padding: 9px 12px; }
.ach-card.locked { opacity: 0.48; }""",
        "html": "",
    },
    {
        "id": "hud_ticker",
        "title": "Now-Playing Status Ribbon",
        "category": "Widget",
        "description": "Shows live player handle, unlocked count, completion %, and latest game above stats.",
        "css": """.suggested-ribbon {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px 14px;
  border-radius: 10px;
  border: 1px solid rgba(56, 189, 248, 0.35);
  background: rgba(15, 23, 42, 0.85);
  font-size: 0.84rem;
}""",
        "html": """<div class="suggested-ribbon">
  <span><strong>{{player_name}}</strong> {{handle}} · {{status_text}}</span>
  <span><strong>{{unlocked_count}}</strong> / {{total_achievements}} ({{completion_pct}}%) · Latest: <strong>{{latest_game}}</strong></span>
</div>""",
    },
    {
        "id": "spotlight_banner",
        "title": "Latest Unlock Spotlight",
        "category": "Widget",
        "description": "Displays a sleek trophy callout highlighting your latest unlocked achievement.",
        "css": """.suggested-spotlight {
  padding: 12px 16px;
  border-radius: 10px;
  border: 1px solid rgba(245, 185, 66, 0.38);
  background: linear-gradient(90deg, rgba(245, 185, 66, 0.14), rgba(99, 102, 241, 0.1));
  font-size: 0.86rem;
}""",
        "html": """<div class="suggested-spotlight">
  <strong>Latest Trophy:</strong> {{latest_achievement}} <em>({{latest_game}})</em> — {{bio}}
</div>""",
    },
]


def default_client_profile() -> dict[str, Any]:
    """Return the clean normal default profile shown to any new client on startup."""
    return {
        "display_name": "Player One",
        "handle": "#TROPHY",
        "title": "Achievement Hunter",
        "bio": "Tracking offline & DRM-free PC game unlocks.",
        "status_text": "Hunting Achievements",
        "avatar_path": "",
        "background_path": "",
        "avatar_preset": "trophy",
        "background_preset": "nebula",
        "accent_color": "#f5b942",
        "avatar_frame": "gold",
        "background_mode": "cover",
        "background_blur": 2,
        "background_dim": 58,
        "card_opacity": 88,
        "pinned_app_ids": [],
        "custom_css": "",
        "custom_html": "",
        "ui_code_enabled": True,
        "apply_ui_to_dashboard": True,
        "apply_ui_to_watch": True,
        "unlock_chime": "gold_fanfare",
        "hide_spoilers_for_viewers": True,
    }

_ALLOWED_HTML_TAGS = frozenset(
    {
        "div",
        "span",
        "section",
        "article",
        "header",
        "footer",
        "aside",
        "nav",
        "p",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "strong",
        "b",
        "em",
        "i",
        "u",
        "s",
        "small",
        "sub",
        "sup",
        "mark",
        "code",
        "pre",
        "kbd",
        "blockquote",
        "ul",
        "ol",
        "li",
        "dl",
        "dt",
        "dd",
        "br",
        "hr",
        "a",
        "img",
        "figure",
        "figcaption",
        "details",
        "summary",
        "progress",
        "table",
        "thead",
        "tbody",
        "tr",
        "th",
        "td",
        "time",
    }
)
_VOID_HTML_TAGS = frozenset({"br", "hr", "img"})
_STRIP_CONTENT_TAGS = frozenset(
    {"script", "style", "iframe", "object", "embed", "svg", "math", "form", "textarea", "input", "button", "select", "option"}
)
_ALLOWED_ATTRS = frozenset(
    {"class", "style", "title", "alt", "role", "aria-label", "value", "max", "min", "open", "loading", "datetime"}
)

_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", flags=re.DOTALL)
_CSS_HEX_ESCAPE_RE = re.compile(r"\\([0-9a-fA-F]{1,6})\s?")
_CSS_DANGEROUS_LINE_RE = re.compile(r"@(?:import|charset|font-face)\b[^;]*(?:;|$)", flags=re.IGNORECASE)
_CSS_URL_RE = re.compile(r"url\s*\([^)]*(?:\)|$)", flags=re.IGNORECASE)
_CSS_DANGEROUS_VALUE_RE = re.compile(
    r"(?:expression\s*\(|javascript\s*:|vbscript\s*:|-moz-binding\s*:|behavior\s*:)",
    flags=re.IGNORECASE,
)


def _decode_css_escapes(text: str) -> str:
    def _repl(match: re.Match[str]) -> str:
        try:
            code = int(match.group(1), 16)
            return chr(code) if 0 < code <= 0x10FFFF else ""
        except ValueError:
            return ""

    decoded = _CSS_HEX_ESCAPE_RE.sub(_repl, text)
    return decoded.replace("\\", "")


def sanitize_custom_css(raw_css: str) -> str:
    """Strip tag-breakouts, external url() beacons, escapes, and executable CSS directives."""
    if not raw_css:
        return ""
    cleaned = str(raw_css).replace("\x00", "")[:MAX_CUSTOM_CSS_LEN]
    # Strip comments and backslash/hex escapes so split-token bypasses (e.g. @/**/import, \75rl) cannot evade checks.
    cleaned = _CSS_COMMENT_RE.sub("", cleaned)
    cleaned = _decode_css_escapes(cleaned)
    cleaned = re.sub(
        r"<\s*/?\s*(?:style|script|html|body|iframe|object|embed)\b[^>]*>",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"<\s*/", "<\\/", cleaned)
    cleaned = _CSS_DANGEROUS_LINE_RE.sub("/* blocked directive */", cleaned)
    cleaned = _CSS_URL_RE.sub("/* blocked url */", cleaned)
    cleaned = _CSS_DANGEROUS_VALUE_RE.sub("/* blocked */", cleaned)
    return cleaned.strip()


def _is_safe_url(value: str, *, allow_external: bool = True) -> bool:
    stripped = value.strip()
    if not stripped or any(ord(ch) < 32 or ord(ch) == 127 for ch in stripped):
        return False
    if stripped.startswith(("/static/", "#")):
        return True
    if allow_external:
        parsed = urlparse(stripped)
        if parsed.scheme.lower() in {"https", "http"} and bool(parsed.netloc):
            return True
    return False


class _SafeHtmlSanitizer(HTMLParser):
    """Allowlist HTML serializer removing scripts, event handlers, and unsafe URIs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._chunks: list[str] = []
        self._skip_depth = 0
        self._open_stack: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if tag_l in _STRIP_CONTENT_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0 or tag_l not in _ALLOWED_HTML_TAGS:
            return

        rendered_attrs: list[str] = []
        is_anchor = tag_l == "a"
        has_href = False
        for attr_name, attr_val in attrs:
            name_l = attr_name.lower()
            if name_l.startswith("on"):
                continue
            raw_val = "" if attr_val is None else str(attr_val)
            if name_l == "style":
                safe_style = sanitize_custom_css(raw_val).replace('"', "'")
                if safe_style:
                    rendered_attrs.append(f'style="{html.escape(safe_style, quote=True)}"')
            elif name_l == "href" and is_anchor:
                if _is_safe_url(raw_val, allow_external=True):
                    has_href = True
                    rendered_attrs.append(f'href="{html.escape(raw_val.strip(), quote=True)}"')
            elif name_l == "src" and tag_l == "img":
                if raw_val.strip() == "{{avatar_url}}" or _is_safe_url(raw_val, allow_external=False):
                    rendered_attrs.append(f'src="{html.escape(raw_val.strip(), quote=True)}"')
            elif name_l in _ALLOWED_ATTRS:
                rendered_attrs.append(f'{name_l}="{html.escape(raw_val, quote=True)}"')

        if is_anchor and has_href:
            rendered_attrs.append('rel="noopener noreferrer"')
            rendered_attrs.append('target="_blank"')

        attr_str = (" " + " ".join(rendered_attrs)) if rendered_attrs else ""
        self._chunks.append(f"<{tag_l}{attr_str}>")
        if tag_l not in _VOID_HTML_TAGS:
            self._open_stack.append(tag_l)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        tag_l = tag.lower()
        if tag_l in self._open_stack and tag_l not in _VOID_HTML_TAGS:
            self.handle_endtag(tag_l)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in _STRIP_CONTENT_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0 or tag_l not in _ALLOWED_HTML_TAGS or tag_l in _VOID_HTML_TAGS:
            return
        if tag_l in self._open_stack:
            while self._open_stack:
                top = self._open_stack.pop()
                self._chunks.append(f"</{top}>")
                if top == tag_l:
                    break

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(html.escape(data, quote=False))

    def handle_entityref(self, name: str) -> None:
        if self._skip_depth == 0 and re.fullmatch(r"[A-Za-z0-9]+", name):
            self._chunks.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if self._skip_depth == 0 and re.fullmatch(r"(?:[0-9]+|x[0-9a-fA-F]+)", name):
            self._chunks.append(f"&#{name};")

    def result(self) -> str:
        while self._open_stack:
            top = self._open_stack.pop()
            self._chunks.append(f"</{top}>")
        return "".join(self._chunks).strip()


def sanitize_custom_html(raw_html: str) -> str:
    """Sanitize client-supplied UI widget HTML with a strict tag/attribute allowlist."""
    if not raw_html:
        return ""
    clipped = str(raw_html).replace("\x00", "")[:MAX_CUSTOM_HTML_LEN]
    parser = _SafeHtmlSanitizer()
    parser.feed(clipped)
    parser.close()
    return parser.result()


def render_custom_html_template(
    raw_html: str,
    *,
    profile: dict,
    stats: dict,
    games: list[dict],
    achievements: list[dict],
) -> str:
    """Sanitize client HTML and fill safe read-only player/achievement placeholders."""
    safe_html = sanitize_custom_html(raw_html)
    if not safe_html:
        return ""

    latest_game = "—"
    latest_ach = "—"
    for item in achievements:
        if item.get("earned"):
            latest_game = str(item.get("display_game_name") or item.get("app_id") or "—")
            latest_ach = str(item.get("display_name") or item.get("achievement_id") or "—")
            break
    if latest_game == "—" and games:
        latest_game = str(games[0].get("display_name") or games[0].get("app_id") or "—")

    avatar_val = str(profile.get("avatar_path") or "")
    safe_avatar = (
        avatar_val
        if (avatar_val.startswith("/static/") or avatar_val.startswith("data:image/"))
        else ""
    )

    tokens = {
        "player_name": html.escape(str(profile.get("display_name") or "Player One")),
        "handle": html.escape(str(profile.get("handle") or "")),
        "player_title": html.escape(str(profile.get("title") or "")),
        "bio": html.escape(str(profile.get("bio") or "")),
        "status_text": html.escape(str(profile.get("status_text") or "")),
        "unlocked_count": html.escape(f"{int(stats.get('unlocked_achievements', 0)):,}"),
        "total_achievements": html.escape(f"{int(stats.get('total_achievements', 0)):,}"),
        "locked_achievements": html.escape(f"{int(stats.get('locked_achievements', 0)):,}"),
        "completion_pct": html.escape(str(stats.get("completion_pct", 0.0))),
        "total_games": html.escape(f"{int(stats.get('total_games', 0)):,}"),
        "latest_game": html.escape(latest_game),
        "latest_achievement": html.escape(latest_ach),
        "avatar_url": html.escape(safe_avatar, quote=True),
    }

    def _replace_token(match: re.Match[str]) -> str:
        key = match.group(1)
        return tokens.get(key, match.group(0))

    return re.sub(r"\{\{([a-z_]+)\}\}", _replace_token, safe_html)


def validate_profile_updates(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize incoming profile customization fields."""
    cleaned: dict[str, Any] = {}

    text_limits = {
        "display_name": 48,
        "handle": 28,
        "title": 64,
        "bio": 280,
        "status_text": 80,
    }
    for key, limit in text_limits.items():
        if key in raw and raw[key] is not None:
            cleaned_text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", str(raw[key]))
            if key != "bio":
                cleaned_text = cleaned_text.replace("\r", " ").replace("\n", " ")
            cleaned[key] = cleaned_text.strip()[:limit]

    if "accent_color" in raw and raw["accent_color"] is not None:
        color = str(raw["accent_color"]).strip()
        if not HEX_COLOR_RE.fullmatch(color):
            raise ValueError("accent_color must be a #RRGGBB hex color.")
        cleaned["accent_color"] = color.lower()

    if "avatar_preset" in raw and raw["avatar_preset"] is not None:
        preset = str(raw["avatar_preset"]).strip().lower()
        if preset not in AVATAR_PRESETS:
            raise ValueError(f"Unsupported avatar_preset: {preset!r}")
        cleaned["avatar_preset"] = preset

    if "background_preset" in raw and raw["background_preset"] is not None:
        preset = str(raw["background_preset"]).strip().lower()
        if preset not in BACKGROUND_PRESETS:
            raise ValueError(f"Unsupported background_preset: {preset!r}")
        cleaned["background_preset"] = preset

    if "avatar_frame" in raw and raw["avatar_frame"] is not None:
        frame = str(raw["avatar_frame"]).strip().lower()
        if frame not in AVATAR_FRAMES:
            raise ValueError(f"Unsupported avatar_frame: {frame!r}")
        cleaned["avatar_frame"] = frame

    if "background_mode" in raw and raw["background_mode"] is not None:
        mode = str(raw["background_mode"]).strip().lower()
        if mode not in BACKGROUND_MODES:
            raise ValueError(f"Unsupported background_mode: {mode!r}")
        cleaned["background_mode"] = mode

    int_bounds = {
        "background_blur": (0, 20),
        "background_dim": (0, 90),
        "card_opacity": (35, 100),
    }
    for key, (low, high) in int_bounds.items():
        if key in raw and raw[key] is not None:
            raw_val = raw[key]
            if isinstance(raw_val, bool):
                raise ValueError(f"{key} must be an integer between {low} and {high}.")
            if isinstance(raw_val, float) and not math.isfinite(raw_val):
                raise ValueError(f"{key} must be a finite number between {low} and {high}.")
            try:
                val = int(raw_val)
            except (OverflowError, TypeError, ValueError) as exc:
                raise ValueError(f"{key} must be a finite integer between {low} and {high}.") from exc
            cleaned[key] = max(low, min(high, val))

    if "pinned_app_ids" in raw and raw["pinned_app_ids"] is not None:
        pins_in = raw["pinned_app_ids"]
        if not isinstance(pins_in, list):
            raise ValueError("pinned_app_ids must be a list of AppIDs.")
        valid_pins: list[str] = []
        seen: set[str] = set()
        for entry in pins_in:
            safe_id = sanitize_app_id(str(entry))
            if safe_id not in seen:
                seen.add(safe_id)
                valid_pins.append(safe_id)
            if len(valid_pins) >= 4:
                break
        cleaned["pinned_app_ids"] = valid_pins

    if "custom_css" in raw and raw["custom_css"] is not None:
        cleaned["custom_css"] = sanitize_custom_css(str(raw["custom_css"]))

    if "custom_html" in raw and raw["custom_html"] is not None:
        cleaned["custom_html"] = sanitize_custom_html(str(raw["custom_html"]))

    for bool_key in (
        "ui_code_enabled",
        "apply_ui_to_dashboard",
        "apply_ui_to_watch",
        "hide_spoilers_for_viewers",
    ):
        if bool_key in raw and raw[bool_key] is not None:
            cleaned[bool_key] = bool(raw[bool_key])

    if "unlock_chime" in raw and raw["unlock_chime"] is not None:
        chime = str(raw["unlock_chime"]).strip().lower()
        if chime not in UNLOCK_CHIME_PRESETS:
            raise ValueError(f"Unsupported unlock_chime: {chime!r}")
        cleaned["unlock_chime"] = chime

    return cleaned


def _remove_files_with_prefix(profile_dir: Path, prefix: str) -> None:
    if not profile_dir.is_dir():
        return
    for item in profile_dir.iterdir():
        if item.is_file() and item.name.startswith(prefix):
            try:
                item.unlink(missing_ok=True)
            except OSError:
                pass


def delete_profile_media(profile_dir: Path, kind: str) -> None:
    """Delete uploaded avatar or background media files inside profile_dir."""
    if kind not in {"avatar", "background"}:
        raise ValueError("Media kind must be 'avatar' or 'background'.")
    _remove_files_with_prefix(profile_dir, f"{kind}_")


def delete_share_media(profile_dir: Path, share_id: str, kind: str | None = None) -> None:
    """Delete scoped watch share media files inside profile_dir cleanly."""
    if not SAFE_SHARE_ID_RE.fullmatch(share_id or ""):
        return
    if kind is not None:
        _remove_files_with_prefix(profile_dir, f"share_{share_id}_{kind}_")
    else:
        _remove_files_with_prefix(profile_dir, f"share_{share_id}_")


def _process_and_save_media_bytes(
    profile_dir: Path,
    *,
    file_prefix: str,
    kind: str,
    raw_bytes: bytes,
) -> str:
    """Validate, strip metadata/EXIF via Pillow, and persist profile media cleanly."""
    max_bytes = MAX_AVATAR_BYTES if kind == "avatar" else MAX_BACKGROUND_BYTES
    if not raw_bytes:
        raise ValueError("Uploaded image is empty.")
    if len(raw_bytes) > max_bytes:
        raise ValueError(f"Uploaded {kind} exceeds {max_bytes // (1024 * 1024)} MB limit.")

    prev_max = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    try:
        try:
            with Image.open(io.BytesIO(raw_bytes)) as probe:
                fmt = (probe.format or "").upper()
                if fmt not in {"PNG", "JPEG", "WEBP", "GIF"}:
                    raise ValueError("Only PNG, JPEG, WEBP, or GIF images are supported.")
                probe.verify()
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as exc:
            raise ValueError(f"Invalid or unsupported image file: {exc}") from exc

        profile_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(raw_bytes).hexdigest()[:12]
        target_box = (512, 512) if kind == "avatar" else (1920, 1080)

        with Image.open(io.BytesIO(raw_bytes)) as img:
            is_animated_gif = fmt == "GIF" and bool(getattr(img, "is_animated", False))
            buf = io.BytesIO()
            if is_animated_gif:
                frames: list[Image.Image] = []
                durations: list[int] = []
                for idx, frame in enumerate(ImageSequence.Iterator(img)):
                    if idx >= 120:
                        break
                    rgba = frame.convert("RGBA")
                    rgba.thumbnail(target_box, Image.Resampling.LANCZOS)
                    frames.append(rgba)
                    durations.append(int(frame.info.get("duration", 80) or 80))
                if not frames:
                    raise ValueError("Animated GIF contains no frames.")
                ext = "gif"
                frames[0].save(
                    buf,
                    format="GIF",
                    save_all=True,
                    append_images=frames[1:],
                    loop=int(img.info.get("loop", 0) or 0),
                    duration=durations,
                    disposal=2,
                )
            else:
                normalized = ImageOps.exif_transpose(img)
                if normalized.mode not in {"RGB", "RGBA"}:
                    normalized = normalized.convert("RGBA" if "A" in normalized.getbands() else "RGB")
                normalized.thumbnail(target_box, Image.Resampling.LANCZOS)
                ext = "webp"
                normalized.save(buf, format="WEBP", quality=88, method=4)

        filename = f"{file_prefix}_{digest}.{ext}"
        target_path = (profile_dir / filename).resolve(strict=False)
        resolved_dir = profile_dir.resolve(strict=False)
        if not target_path.is_relative_to(resolved_dir):
            raise ValueError("Invalid target path.")

        _remove_files_with_prefix(profile_dir, f"{file_prefix}_")
        target_path.write_bytes(buf.getvalue())
        return f"/static/profile/{filename}"
    finally:
        Image.MAX_IMAGE_PIXELS = prev_max


def save_profile_media(profile_dir: Path, kind: str, raw_bytes: bytes) -> str:
    """Validate, re-encode (stripping EXIF/polyglots), and persist avatar or background image."""
    if kind not in {"avatar", "background"}:
        raise ValueError("Media kind must be 'avatar' or 'background'.")
    return _process_and_save_media_bytes(
        profile_dir,
        file_prefix=kind,
        kind=kind,
        raw_bytes=raw_bytes,
    )


def decode_and_sanitize_data_uri(kind: str, data_uri: str) -> bytes:
    """Decode a client-supplied base64 image data URI cleanly within byte bounds."""
    if kind not in {"avatar", "background"}:
        raise ValueError("Media kind must be 'avatar' or 'background'.")
    raw_str = str(data_uri or "").strip()
    max_bytes = MAX_AVATAR_BYTES if kind == "avatar" else MAX_BACKGROUND_BYTES
    # Base64 inflates size by ~4/3.
    if len(raw_str) > int(max_bytes * 1.45) + 128:
        raise ValueError(f"Uploaded {kind} exceeds {max_bytes // (1024 * 1024)} MB limit.")
    match = DATA_IMAGE_URI_RE.fullmatch(raw_str)
    if not match:
        raise ValueError("Media data URI must be base64 PNG, JPEG, WEBP, or GIF.")
    try:
        decoded = base64.b64decode(match.group(1), validate=True)
    except ValueError as exc:
        raise ValueError(f"Invalid base64 {kind} image payload.") from exc
    if not decoded or len(decoded) > max_bytes:
        raise ValueError(f"Uploaded {kind} exceeds {max_bytes // (1024 * 1024)} MB limit.")
    return decoded


def save_share_media_from_data_uri(
    profile_dir: Path,
    share_id: str,
    kind: str,
    data_uri: str,
) -> str:
    """Validate & persist client-uploaded avatar/background media scoped to a watch share."""
    if not SAFE_SHARE_ID_RE.fullmatch(share_id or ""):
        raise ValueError("Invalid share_id.")
    raw_bytes = decode_and_sanitize_data_uri(kind, data_uri)
    return _process_and_save_media_bytes(
        profile_dir,
        file_prefix=f"share_{share_id}_{kind}",
        kind=kind,
        raw_bytes=raw_bytes,
    )


def sanitize_image_to_data_uri(kind: str, raw_bytes: bytes) -> str:
    """Validate & re-encode uploaded image bytes directly into a safe base64 data URI."""
    prev_max = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    try:
        try:
            with Image.open(io.BytesIO(raw_bytes)) as probe:
                fmt = (probe.format or "").upper()
                if fmt not in {"PNG", "JPEG", "WEBP", "GIF"}:
                    raise ValueError("Only PNG, JPEG, WEBP, or GIF images are supported.")
                probe.verify()
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as exc:
            raise ValueError(f"Invalid or unsupported image file: {exc}") from exc

        target_box = (512, 512) if kind == "avatar" else (1920, 1080)
        with Image.open(io.BytesIO(raw_bytes)) as img:
            is_animated_gif = fmt == "GIF" and bool(getattr(img, "is_animated", False))
            buf = io.BytesIO()
            if is_animated_gif:
                frames: list[Image.Image] = []
                durations: list[int] = []
                for idx, frame in enumerate(ImageSequence.Iterator(img)):
                    if idx >= 120:
                        break
                    rgba = frame.convert("RGBA")
                    rgba.thumbnail(target_box, Image.Resampling.LANCZOS)
                    frames.append(rgba)
                    durations.append(int(frame.info.get("duration", 80) or 80))
                if not frames:
                    raise ValueError("Animated GIF contains no frames.")
                mime = "image/gif"
                frames[0].save(
                    buf,
                    format="GIF",
                    save_all=True,
                    append_images=frames[1:],
                    loop=int(img.info.get("loop", 0) or 0),
                    duration=durations,
                    disposal=2,
                )
            else:
                normalized = ImageOps.exif_transpose(img)
                if normalized.mode not in {"RGB", "RGBA"}:
                    normalized = normalized.convert("RGBA" if "A" in normalized.getbands() else "RGB")
                normalized.thumbnail(target_box, Image.Resampling.LANCZOS)
                mime = "image/webp"
                normalized.save(buf, format="WEBP", quality=88, method=4)
        return f"data:{mime};base64,{base64.b64encode(buf.getvalue()).decode('ascii')}"
    finally:
        Image.MAX_IMAGE_PIXELS = prev_max


def _sanitize_ach_for_spectator(item: dict) -> dict:
    clean = dict(item)
    clean.pop("source_file", None)
    return clean


def _sanitize_game_for_spectator(game: dict) -> dict:
    clean = dict(game)
    clean.pop("last_source_file", None)
    return clean


def build_showcase_payload(
    db: TrackerDB,
    *,
    profile_override: dict | None = None,
    spectator: bool = False,
    status: str = "unlocked",
    app_id: str | None = None,
    emulator: str | None = None,
    query: str | None = None,
    sort: str = "recent",
    limit: int = 400,
) -> dict:
    """Build combined player profile, custom UI code, stats, pinned games, and achievements."""
    profile = dict(profile_override) if profile_override is not None else db.get_profile()
    stats = db.get_stats()
    raw_games = db.list_games()
    games = [_sanitize_game_for_spectator(g) if spectator else g for g in raw_games]

    norm_status = status.strip().lower()
    if norm_status not in VALID_STATUS_FILTERS:
        norm_status = "unlocked"
    norm_sort = sort.strip().lower()
    if norm_sort not in VALID_SORT_MODES:
        norm_sort = "recent"

    ach_data = db.list_achievements(
        app_id=app_id,
        emulator=emulator,
        status=norm_status,
        query=query,
        sort=norm_sort,
        limit=limit,
        offset=0,
    )
    items = (
        [_sanitize_ach_for_spectator(a) for a in ach_data["items"]]
        if spectator
        else ach_data["items"]
    )

    games_by_id = {g["app_id"]: g for g in games}
    pinned_games = [
        games_by_id[pid]
        for pid in profile.get("pinned_app_ids", [])
        if pid in games_by_id
    ]
    if not pinned_games:
        pinned_games = games[:3]

    apply_custom = bool(profile.get("ui_code_enabled", True)) and (
        bool(profile.get("apply_ui_to_watch", True))
        if spectator
        else bool(profile.get("apply_ui_to_dashboard", True))
    )
    safe_css = sanitize_custom_css(profile.get("custom_css", "")) if apply_custom else ""
    rendered_html = (
        render_custom_html_template(
            profile.get("custom_html", ""),
            profile=profile,
            stats=stats,
            games=games,
            achievements=items,
        )
        if apply_custom
        else ""
    )

    public_profile = dict(profile)
    if spectator:
        public_profile.pop("share_token", None)

    return {
        "profile": public_profile,
        "stats": stats,
        "games": games,
        "pinned_games": pinned_games,
        "achievements": {
            "total": ach_data["total"],
            "limit": ach_data["limit"],
            "offset": ach_data["offset"],
            "items": items,
        },
        "custom_ui": {
            "enabled": apply_custom,
            "css": safe_css,
            "rendered_html": rendered_html,
        },
    }


def _file_to_data_uri(
    web_path: str,
    *,
    profile_dir: Path,
    covers_dir: Path,
    icons_dir: Path,
    max_bytes: int = 3_000_000,
) -> str:
    """Resolve a /static/... local asset safely and encode as a base64 data URI."""
    cleaned = (web_path or "").strip()
    if not cleaned:
        return ""

    root_map: list[tuple[str, Path]] = [
        ("/static/profile/", profile_dir),
        ("/static/covers/", covers_dir),
        ("/static/icons/", icons_dir),
    ]
    target_file: Path | None = None
    for prefix, base_dir in root_map:
        if cleaned.startswith(prefix):
            rel = cleaned[len(prefix) :].lstrip("/\\")
            if not rel or ".." in rel:
                return ""
            candidate = (base_dir / rel).resolve(strict=False)
            if candidate.is_relative_to(base_dir.resolve(strict=False)) and candidate.is_file():
                target_file = candidate
                break

    if target_file is None:
        return ""
    try:
        raw = target_file.read_bytes()
    except OSError:
        return ""
    if not raw or len(raw) > max_bytes:
        return ""
    mime, _ = mimetypes.guess_type(target_file.name)
    if not mime or not mime.startswith("image/"):
        mime = "image/webp"
    encoded = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def build_share_html_export(
    db: TrackerDB,
    *,
    static_dir: Path,
    profile_dir: Path,
    covers_dir: Path,
    icons_dir: Path,
    profile_override: dict | None = None,
) -> str:
    """Generate a self-contained offline HTML profile showcase another player can open in any browser."""
    payload = build_showcase_payload(
        db,
        profile_override=profile_override,
        spectator=True,
        status="all",
        limit=500,
    )
    profile = payload["profile"]
    stats = payload["stats"]
    games = payload["games"]
    achievements = payload["achievements"]["items"]
    custom_css = payload["custom_ui"]["css"]
    rendered_html = payload["custom_ui"]["rendered_html"]

    # Inline media files safely as base64 data URIs so the shared .html is 100% standalone.
    if profile.get("avatar_path") and not str(profile["avatar_path"]).startswith("data:image/"):
        inlined_avatar = _file_to_data_uri(
            profile["avatar_path"],
            profile_dir=profile_dir,
            covers_dir=covers_dir,
            icons_dir=icons_dir,
            max_bytes=MAX_AVATAR_BYTES,
        )
        if inlined_avatar:
            profile["avatar_path"] = inlined_avatar

    if profile.get("background_path") and not str(profile["background_path"]).startswith("data:image/"):
        inlined_bg = _file_to_data_uri(
            profile["background_path"],
            profile_dir=profile_dir,
            covers_dir=covers_dir,
            icons_dir=icons_dir,
            max_bytes=MAX_BACKGROUND_BYTES,
        )
        if inlined_bg:
            profile["background_path"] = inlined_bg

    cover_cache: dict[str, str] = {}
    for g in games:
        cp = g.get("cover_path", "")
        if cp:
            if cp not in cover_cache:
                cover_cache[cp] = _file_to_data_uri(
                    cp,
                    profile_dir=profile_dir,
                    covers_dir=covers_dir,
                    icons_dir=icons_dir,
                    max_bytes=600_000,
                )
            g["cover_path"] = cover_cache[cp]

    for pg in payload["pinned_games"]:
        cp = pg.get("cover_path", "")
        if cp and cp in cover_cache:
            pg["cover_path"] = cover_cache[cp]

    # Inline icons up to a bounded budget (150 unique icons) to keep exported file crisp & fast.
    icon_cache: dict[str, str] = {}
    for item in achievements:
        ip = item.get("icon_path", "")
        if ip:
            if ip not in icon_cache and len(icon_cache) < 150:
                icon_cache[ip] = _file_to_data_uri(
                    ip,
                    profile_dir=profile_dir,
                    covers_dir=covers_dir,
                    icons_dir=icons_dir,
                    max_bytes=200_000,
                )
            item["icon_path"] = icon_cache.get(ip, "")

    base_css_path = static_dir / "styles.css"
    base_css = base_css_path.read_text(encoding="utf-8") if base_css_path.is_file() else ""
    base_css = re.sub(r"<\s*/", "<\\/", base_css)

    snapshot_json = json.dumps(
        {
            "profile": profile,
            "stats": stats,
            "games": games,
            "pinned_games": payload["pinned_games"],
            "achievements": achievements,
            "rendered_custom_html": rendered_html,
            "exported_at": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
        },
        ensure_ascii=False,
    ).replace("</", "<\\/")

    player_title = html.escape(f"{profile.get('display_name', 'Player One')} — Achievement Showcase")

    viewer_script = """
  (() => {
    const data = JSON.parse(document.getElementById("showcase-data").textContent || "{}");
    const esc = (v) => String(v ?? "").replaceAll("&","&amp;").replaceAll("<","&lt;").replaceAll(">","&gt;").replaceAll('"',"&quot;").replaceAll("'","&#39;");
    const profile = data.profile || {};
    const stats = data.stats || {};
    const games = data.games || [];
    const pinned = data.pinned_games || [];
    const allAch = data.achievements || [];
    let activeStatus = "unlocked";
    let activeApp = "all";
    let searchQ = "";

    const fmtTime = (ep) => {
      if (!ep || Number(ep) <= 0) return "Unlocked";
      return new Date(Number(ep) * 1000).toLocaleString();
    };

    const presetAvatarSvg = (preset) => {
      const map = {
        trophy: '<path d="M8 21h8M12 17v4M7 4h10v6a5 5 0 0 1-10 0V4z"/>',
        crown: '<path d="M3 18h18l-2-10-4 4-3-6-3 6-4-4-2 10z"/>',
        flame: '<path d="M12 3c2.5 3.2 5 5.4 5 9a5 5 0 1 1-10 0c0-2.1 1.1-4 2.4-5.6.3 1.4 1.2 2.1 2.1 2.1 0-2.1.5-3.9.5-5.5z"/>',
        knight: '<path d="M12 3l6 4v5c0 4.5-2.6 7.7-6 9-3.4-1.3-6-4.5-6-9V7l6-4z"/>',
        cyber: '<polygon points="12 2 20 7 20 17 12 22 4 17 4 7 12 2"/><circle cx="12" cy="12" r="3"/>',
        skull: '<circle cx="12" cy="10" r="6"/><path d="M9 19v-3h6v3"/><circle cx="10" cy="10" r="1"/><circle cx="14" cy="10" r="1"/>'
      };
      return `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">${map[preset] || map.trophy}</svg>`;
    };

    const root = document.getElementById("watch-root");
    const safeBg = String(profile.background_path || "").startsWith("data:image/") ? profile.background_path : "";
    const safeAv = String(profile.avatar_path || "").startsWith("data:image/") ? profile.avatar_path : "";
    const bgStyle = safeBg
      ? `background-image:url('${esc(safeBg)}');background-size:${profile.background_mode === "contain" ? "contain" : profile.background_mode === "tile" ? "auto" : "cover"};background-repeat:${profile.background_mode === "tile" ? "repeat" : "no-repeat"};background-position:center;filter:blur(${Number(profile.background_blur || 0)}px);`
      : "";
    const dimOpacity = (Math.max(0, Math.min(90, Number(profile.background_dim ?? 58))) / 100).toFixed(2);
    const avatarHtml = safeAv
      ? `<img src="${esc(safeAv)}" alt="Player avatar">`
      : presetAvatarSvg(profile.avatar_preset || "trophy");

    const pinnedHtml = pinned.length
      ? pinned.map(g => `<div class="pinned-chip">${g.cover_path ? `<img src="${esc(g.cover_path)}" alt="">` : ""}<div><strong>${esc(g.display_name)}</strong><span>${g.unlocked_count}/${g.total_count} (${g.completion_pct}%)</span></div></div>`).join("")
      : '<span class="muted">No pinned games yet</span>';

    root.innerHTML = `
      <section class="profile-hero preset-${esc(profile.background_preset || "nebula")}" style="--profile-accent:${esc(profile.accent_color || "#f5b942")};--card-alpha:${(Number(profile.card_opacity ?? 88)/100).toFixed(2)};">
        <div class="profile-bg-layer" style="${bgStyle}"></div>
        <div class="profile-dim-layer" style="background:rgba(7,10,18,${dimOpacity});"></div>
        <div class="profile-hero-inner">
          <div class="profile-identity">
            <div class="profile-avatar frame-${esc(profile.avatar_frame || "gold")}">${avatarHtml}</div>
            <div class="profile-meta">
              <div class="profile-name-row">
                <h1>${esc(profile.display_name || "Player One")}</h1>
                <span class="profile-handle">${esc(profile.handle || "")}</span>
                <span class="profile-title-pill">${esc(profile.title || "Achievement Hunter")}</span>
                <span class="watch-badge">Shared Showcase · ${esc(data.exported_at || "")}</span>
              </div>
              <p class="profile-bio">${esc(profile.bio || "")}</p>
              <div class="profile-status-line"><span class="dot"></span><span>${esc(profile.status_text || "")}</span></div>
            </div>
          </div>
          <div class="profile-side-col">
            <div class="pinned-strip">${pinnedHtml}</div>
          </div>
        </div>
      </section>
      ${data.rendered_custom_html ? `<div class="custom-ui-widget-slot">${data.rendered_custom_html}</div>` : ""}
      <section class="stats-grid">
        <article class="stat-card"><span class="stat-label">Unlocked</span><div class="stat-value">${Number(stats.unlocked_achievements || 0).toLocaleString()}</div><span class="stat-meta">${stats.completion_pct || 0}% of ${Number(stats.total_achievements || 0).toLocaleString()}</span></article>
        <article class="stat-card"><span class="stat-label">Tracked Games</span><div class="stat-value">${Number(stats.total_games || 0).toLocaleString()}</div><span class="stat-meta">${stats.games_with_achievements || 0} with saves</span></article>
        <article class="stat-card"><span class="stat-label">Locked</span><div class="stat-value">${Number(stats.locked_achievements || 0).toLocaleString()}</div><span class="stat-meta">Remaining trophies</span></article>
        <article class="stat-card"><span class="stat-label">Snapshot Mode</span><div class="stat-value stat-value-sm">Portable HTML</div><span class="stat-meta">Offline read-only export</span></article>
      </section>
      <section class="content-panel">
        <div class="controls-bar">
          <div class="status-tabs">
            <button class="tab-btn active" data-st="unlocked" type="button">Unlocked</button>
            <button class="tab-btn" data-st="all" type="button">All</button>
            <button class="tab-btn" data-st="locked" type="button">Locked</button>
          </div>
          <div class="filter-inputs">
            <button id="exp-spoiler-toggle" class="btn btn-ghost btn-sm-toggle" type="button">Show Secret Spoilers</button>
            <select id="exp-game-filter"><option value="all">All Games</option>${games.map(g => `<option value="${esc(g.app_id)}">${esc(g.display_name)} (${g.unlocked_count}/${g.total_count})</option>`).join("")}</select>
            <select id="exp-sort"><option value="recent">Recent</option><option value="rarest">Rarest First</option><option value="name">Name</option></select>
            <input id="exp-search" type="search" placeholder="Search achievements...">
          </div>
        </div>
        <div id="exp-list" class="achievements-list"></div>
      </section>
    `;

    let revealAllSpoilers = false;
    let sortMode = "recent";
    const revealedIds = new Set();
    const rarityBadgeHtml = (a) => {
      if (a.rarity_pct === null || a.rarity_pct === undefined) return "";
      const pct = Number(a.rarity_pct).toFixed(1);
      const t = a.rarity_tier || "unknown";
      const label = t === "ultra_rare" ? `&#9670; Ultra Rare · ${pct}%` : t === "very_rare" ? `&#9733; Very Rare · ${pct}%` : t === "rare" ? `Rare · ${pct}%` : t === "uncommon" ? `Uncommon · ${pct}%` : `Common · ${pct}%`;
      return `<span class="rarity-badge rarity-${esc(t)}">${label}</span>`;
    };
    const isSpoilerBlurred = (a) => {
      if (!a.hidden) return false;
      const key = `${a.app_id}:${a.achievement_id}`;
      if (revealAllSpoilers || revealedIds.has(key)) return false;
      return !a.earned || profile.hide_spoilers_for_viewers !== false;
    };

    const renderList = () => {
      const list = document.getElementById("exp-list");
      const q = searchQ.trim().toLowerCase();
      const rows = allAch.filter(a => {
        if (activeStatus === "unlocked" && !a.earned) return false;
        if (activeStatus === "locked" && a.earned) return false;
        if (activeApp !== "all" && a.app_id !== activeApp) return false;
        if (q && !isSpoilerBlurred(a) && !(`${a.display_name} ${a.description} ${a.display_game_name} ${a.achievement_id}`.toLowerCase().includes(q))) return false;
        if (q && isSpoilerBlurred(a) && !(`${a.display_game_name}`.toLowerCase().includes(q))) return false;
        return true;
      }).slice();
      if (sortMode === "rarest") {
        rows.sort((x, y) => {
          const rx = x.rarity_pct == null ? 999 : Number(x.rarity_pct);
          const ry = y.rarity_pct == null ? 999 : Number(y.rarity_pct);
          return rx - ry;
        });
      } else if (sortMode === "name") {
        rows.sort((x, y) => String(x.display_name || "").localeCompare(String(y.display_name || "")));
      }
      list.innerHTML = rows.length ? rows.map(a => {
        const blurred = isSpoilerBlurred(a);
        const key = `${a.app_id}:${a.achievement_id}`;
        const rarityTier = a.rarity_tier ? `tier-${esc(a.rarity_tier)}` : "";
        return `
        <article class="ach-card ${a.earned ? "earned" : "locked"} ${rarityTier} ${blurred ? "spoiler-blurred" : ""}" data-ach-key="${esc(key)}">
          <div class="ach-icon">${a.icon_path ? `<img class="ach-icon-img" src="${esc(a.icon_path)}" alt="">` : presetAvatarSvg("trophy")}</div>
          <div class="ach-main">
            <div class="ach-title-row">
              <span class="ach-name ${blurred ? "spoiler-text" : ""}">${esc(a.display_name || a.achievement_id)}</span>
              ${a.hidden ? `<span class="secret-badge">${blurred ? "Hidden Spoiler (Click to Reveal)" : "Secret"}</span>` : ""}
              ${rarityBadgeHtml(a)}
            </div>
            ${a.description ? `<p class="ach-desc ${blurred ? "spoiler-text" : ""}">${esc(a.description)}</p>` : ""}
            <div class="ach-sub"><span>${esc(a.display_game_name)}</span><span class="emu-badge">${esc(a.emulator)}</span></div>
          </div>
          <div class="ach-right">${a.earned ? `<span class="unlock-time">${esc(fmtTime(a.unlocked_at))}</span>` : `<span class="locked-label">Locked</span>`}</div>
        </article>`;
      }).join("") : '<div class="empty-state"><p>No matching achievements in this snapshot.</p></div>';
    };

    root.querySelectorAll(".tab-btn").forEach(btn => btn.addEventListener("click", () => {
      root.querySelectorAll(".tab-btn").forEach(b => b.classList.remove("active"));
      btn.classList.add("active");
      activeStatus = btn.dataset.st;
      renderList();
    }));
    document.getElementById("exp-game-filter").addEventListener("change", (e) => { activeApp = e.target.value; renderList(); });
    document.getElementById("exp-sort").addEventListener("change", (e) => { sortMode = e.target.value; renderList(); });
    document.getElementById("exp-search").addEventListener("input", (e) => { searchQ = e.target.value; renderList(); });
    document.getElementById("exp-spoiler-toggle").addEventListener("click", (e) => {
      revealAllSpoilers = !revealAllSpoilers;
      e.target.textContent = revealAllSpoilers ? "Hide Secret Spoilers" : "Show Secret Spoilers";
      renderList();
    });
    document.getElementById("exp-list").addEventListener("click", (e) => {
      const card = e.target.closest("[data-ach-key]");
      if (!card || !card.classList.contains("spoiler-blurred")) return;
      revealedIds.add(card.dataset.achKey);
      renderList();
    });
    renderList();
  })();
  """
    script_sha256 = base64.b64encode(hashlib.sha256(viewer_script.encode("utf-8")).digest()).decode("ascii")
    csp_policy = (
        "default-src 'none'; "
        "img-src data:; "
        "style-src 'unsafe-inline'; "
        f"script-src 'sha256-{script_sha256}'; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "form-action 'none';"
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta http-equiv="Content-Security-Policy" content="{csp_policy}">
  <title>{player_title}</title>
  <style>
{base_css}
  </style>
  <style id="custom-user-ui-style">
{custom_css}
  </style>
</head>
<body class="watch-body">
  <div class="app-shell">
    <div id="watch-root"></div>
  </div>
  <script id="showcase-data" type="application/json">{snapshot_json}</script>
  <script>{viewer_script}</script>
</body>
</html>
"""


def detect_lan_ipv4() -> str:
    """Return best non-loopback local LAN IPv4 address for sharing links, or 127.0.0.1."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 80))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass
    try:
        host_ip = socket.gethostbyname(socket.gethostname())
        if host_ip and not host_ip.startswith("127."):
            return host_ip
    except OSError:
        pass
    return "127.0.0.1"


def _find_available_port(preferred_port: int) -> int:
    for port in [preferred_port, *range(preferred_port + 1, preferred_port + 6)]:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                # Probing opt-in LAN share port availability
                probe.bind(("0.0.0.0", port))  # nosec B104
                return port
        except OSError:
            continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        # Probing ephemeral opt-in LAN share port
        probe.bind(("0.0.0.0", 0))  # nosec B104
        return int(probe.getsockname()[1])


def resolve_watch_profile(db: TrackerDB, candidate_token: str) -> dict:
    """Resolve client-scoped watch snapshot for token, or fall back to matching profile share_token."""
    token = str(candidate_token or "").strip()
    if not token:
        raise HTTPException(status_code=403, detail="Invalid or expired watch link token.")

    scoped = db.get_watch_share(token)
    if scoped is not None:
        merged = default_client_profile()
        merged.update(scoped)
        return merged

    legacy = db.get_profile()
    expected = str(legacy.get("share_token") or "")
    if expected and secrets.compare_digest(expected, token):
        return legacy

    raise HTTPException(status_code=403, detail="Invalid or expired watch link token.")


def verify_share_token(db: TrackerDB, candidate_token: str) -> None:
    """Validate spectator watch capability token in constant time."""
    resolve_watch_profile(db, candidate_token)


class WatchEventHub:
    """Thread-safe pub/sub broker forwarding unlocks and profile changes to watch streams."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue[dict]] = set()

    def subscribe(self) -> queue.Queue[dict]:
        q: queue.Queue[dict] = queue.Queue(maxsize=64)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def publish(self, payload: dict) -> None:
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(payload)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(payload)
                except queue.Empty:
                    pass


def register_watch_routes(
    app: FastAPI,
    db: TrackerDB,
    *,
    templates: Jinja2Templates,
    watcher: Any = None,
    watch_hub: WatchEventHub | None = None,
    shutdown_flag: dict[str, bool] | None = None,
) -> None:
    """Mount read-only token-gated spectator watch routes onto an app instance."""

    @app.get("/watch/{token}", response_class=HTMLResponse)
    async def watch_page(request: Request, token: str) -> HTMLResponse:
        profile = resolve_watch_profile(db, token)
        response = templates.TemplateResponse(
            request=request,
            name="watch.html",
            context={
                "title": f"{profile.get('display_name', 'Player One')} — Live Watch",
                "token": token,
            },
        )
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "img-src 'self' data:; "
            "style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; "
            "object-src 'none'; "
            "base-uri 'none'; "
            "form-action 'none'; "
            "frame-ancestors 'none'; "
            "connect-src 'self';"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/api/watch/{token}")
    def watch_data(
        token: str,
        status: str = Query(default="unlocked", max_length=32),
        app_id: str | None = Query(default=None, max_length=64),
        emulator: str | None = Query(default=None, max_length=64),
        q: str | None = Query(default=None, max_length=200),
        sort: str = Query(default="recent", max_length=32),
        limit: int = Query(default=250, ge=1, le=500),
    ) -> dict:
        profile = resolve_watch_profile(db, token)
        safe_app_id: str | None = None
        if app_id and app_id.strip().lower() != "all":
            try:
                safe_app_id = sanitize_app_id(app_id)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        norm_status = status.strip().lower()
        if norm_status not in VALID_STATUS_FILTERS:
            raise HTTPException(status_code=400, detail=f"Invalid status filter: {status!r}")
        norm_sort = sort.strip().lower()
        if norm_sort not in VALID_SORT_MODES:
            raise HTTPException(status_code=400, detail=f"Invalid sort mode: {sort!r}")

        return build_showcase_payload(
            db,
            profile_override=profile,
            spectator=True,
            status=norm_status,
            app_id=safe_app_id,
            emulator=emulator,
            query=q,
            sort=norm_sort,
            limit=limit,
        )

    @app.get("/api/watch/{token}/events")
    async def watch_events(request: Request, token: str) -> StreamingResponse:
        verify_share_token(db, token)
        if watcher is None:
            async def static_watch_stream():
                yield f"data: {json.dumps({'type': 'connected', 'watcher_active': False, 'spectator': True})}\n\n"

            return StreamingResponse(static_watch_stream(), media_type="text/event-stream")

        watcher_q = watcher.subscribe()
        hub_q = watch_hub.subscribe() if watch_hub is not None else None

        async def event_generator():
            try:
                yield f"data: {json.dumps({'type': 'connected', 'watcher_active': True, 'spectator': True})}\n\n"
                while not (shutdown_flag and shutdown_flag.get("stopping")):
                    if await request.is_disconnected():
                        break
                    sent_any = False
                    for source_q in (watcher_q, hub_q):
                        if source_q is None:
                            continue
                        try:
                            payload = source_q.get_nowait()
                            target_share = payload.get("share_id")
                            if target_share is not None and not secrets.compare_digest(str(target_share), str(token)):
                                continue
                            safe_payload = dict(payload)
                            safe_payload.pop("source_file", None)
                            safe_payload.pop("share_id", None)
                            yield f"data: {json.dumps(safe_payload)}\n\n"
                            sent_any = True
                        except queue.Empty:
                            pass
                    if not sent_any:
                        await asyncio.sleep(0.5)
                        yield ": keepalive\n\n"
            except asyncio.CancelledError:
                pass
            finally:
                watcher.unsubscribe(watcher_q)
                if watch_hub is not None and hub_q is not None:
                    watch_hub.unsubscribe(hub_q)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )


class _BodyTooLargeError(Exception):
    """Internal sentinel raised when a streamed HTTP request exceeds max_body_bytes."""


class _RequestGuardMiddleware:
    """Enforce global request size limits and trap nested/overflow JSON errors."""

    def __init__(self, app: Any, *, max_body_bytes: int = MAX_REQUEST_BODY_BYTES) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        for header_name, header_val in scope.get("headers") or ():
            if header_name.lower() == b"content-length":
                try:
                    content_length = int(header_val.decode("ascii"))
                except (UnicodeDecodeError, ValueError):
                    resp = JSONResponse({"detail": "Invalid Content-Length header."}, status_code=400)
                    await resp(scope, receive, send)
                    return
                if content_length < 0:
                    resp = JSONResponse({"detail": "Invalid Content-Length header."}, status_code=400)
                    await resp(scope, receive, send)
                    return
                if content_length > self.max_body_bytes:
                    resp = JSONResponse({"detail": "Request body exceeds maximum allowed size."}, status_code=413)
                    await resp(scope, receive, send)
                    return

        received_bytes = 0
        response_started = False

        async def guarded_receive() -> dict[str, Any]:
            nonlocal received_bytes
            message = await receive()
            if message.get("type") == "http.request":
                chunk = message.get("body", b"") or b""
                received_bytes += len(chunk)
                if received_bytes > self.max_body_bytes:
                    raise _BodyTooLargeError()
            return message

        async def tracked_send(message: dict[str, Any]) -> None:
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, guarded_receive, tracked_send)
        except _BodyTooLargeError:
            if not response_started:
                resp = JSONResponse({"detail": "Request body exceeds maximum allowed size."}, status_code=413)
                await resp(scope, receive, send)
                return
            raise
        except (RecursionError, OverflowError):
            if not response_started:
                resp = JSONResponse({"detail": "Invalid or excessively nested request payload."}, status_code=400)
                await resp(scope, receive, send)
                return
            raise


def install_request_guards(app: FastAPI, *, max_body_bytes: int = MAX_REQUEST_BODY_BYTES) -> None:
    """Attach global body size ceiling and overflow/recursion guards cleanly."""
    app.add_middleware(_RequestGuardMiddleware, max_body_bytes=max_body_bytes)


def create_watch_app(
    db: TrackerDB,
    *,
    watcher: Any = None,
    config: TrackerConfig | None = None,
    watch_hub: WatchEventHub | None = None,
) -> FastAPI:
    """Create a strict read-only FastAPI app for optional LAN spectator watch mode."""
    cfg = config or TrackerConfig.load(db_path=db.db_path)
    pkg_dir = get_package_dir()
    templates_dir = pkg_dir / "templates"
    static_dir = pkg_dir / "static"

    covers_dir = (cfg.covers_dir or get_default_covers_dir(db.db_path)).resolve(strict=False)
    icons_dir = (cfg.icons_dir or get_default_icons_dir(db.db_path)).resolve(strict=False)
    profile_dir = (cfg.profile_dir or get_default_profile_dir(db.db_path)).resolve(strict=False)
    covers_dir.mkdir(parents=True, exist_ok=True)
    icons_dir.mkdir(parents=True, exist_ok=True)
    profile_dir.mkdir(parents=True, exist_ok=True)

    app = FastAPI(title="Achievement Tracker — Live Watch", docs_url=None, redoc_url=None)
    templates = Jinja2Templates(directory=str(templates_dir))
    app.mount("/static/covers", StaticFiles(directory=str(covers_dir)), name="watch-covers")
    app.mount("/static/icons", StaticFiles(directory=str(icons_dir)), name="watch-icons")
    app.mount("/static/profile", StaticFiles(directory=str(profile_dir)), name="watch-profile")
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="watch-static")

    register_watch_routes(
        app,
        db,
        templates=templates,
        watcher=watcher,
        watch_hub=watch_hub,
    )
    install_request_guards(app, max_body_bytes=MAX_REQUEST_BODY_BYTES)
    return app


@dataclass(slots=True)
class LiveShareState:
    """Serializable snapshot of the opt-in LAN spectator server."""

    running: bool
    port: int
    lan_ip: str
    lan_url: str
    local_url: str
    token: str


class WatchShareManager:
    """Lifecycle manager for the secondary opt-in read-only LAN spectator server."""

    def __init__(
        self,
        db: TrackerDB,
        *,
        watcher: Any,
        config: TrackerConfig,
        watch_hub: WatchEventHub,
    ) -> None:
        self._db = db
        self._watcher = watcher
        self._config = config
        self._watch_hub = watch_hub
        self._lock = threading.RLock()
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._port: int = config.share_port

    def status(self, share_id: str | None = None) -> LiveShareState:
        with self._lock:
            token = str(share_id or self._db.get_profile().get("share_token") or "")
            running = bool(
                self._server is not None
                and self._thread is not None
                and self._thread.is_alive()
                and not self._server.should_exit
            )
            lan_ip = detect_lan_ipv4()
            local_url = f"http://{self._config.host}:{self._config.port}/watch/{token}"
            lan_url = f"http://{lan_ip}:{self._port}/watch/{token}" if running else ""
            return LiveShareState(
                running=running,
                port=self._port if running else self._config.share_port,
                lan_ip=lan_ip,
                lan_url=lan_url,
                local_url=local_url,
                token=token,
            )

    def start(self, share_id: str | None = None) -> LiveShareState:
        with self._lock:
            current = self.status(share_id=share_id)
            if current.running:
                return current

            chosen_port = _find_available_port(self._config.share_port)
            watch_app = create_watch_app(
                self._db,
                watcher=self._watcher,
                config=self._config,
                watch_hub=self._watch_hub,
            )
            # Explicit opt-in read-only LAN spectator watch server
            uv_cfg = uvicorn.Config(
                watch_app,
                host="0.0.0.0",  # nosec B104
                port=chosen_port,
                log_config=None,
                use_colors=False,
                log_level="warning",
            )
            server = uvicorn.Server(uv_cfg)
            server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
            thread = threading.Thread(target=server.run, name="uvicorn-watch-share", daemon=True)
            self._server = server
            self._thread = thread
            self._port = chosen_port
            thread.start()

            deadline = time.monotonic() + 4.0
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.05)

            if not thread.is_alive() and not server.started:
                self._server = None
                self._thread = None
                raise RuntimeError("Failed to start LAN watch server.")

            return self.status(share_id=share_id)

    def stop(self, share_id: str | None = None) -> LiveShareState:
        with self._lock:
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None

        if server is not None:
            server.should_exit = True
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)
        return self.status(share_id=share_id)
