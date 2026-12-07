"""Parsers for Goldberg/GSE achievements.json and RUNE/CODEX achievements.ini."""

from __future__ import annotations

import configparser
import json
import math
import re
from pathlib import Path
from typing import Any, Sequence

from .models import ParsedAchievement, SchemaEntry, WatchTarget

ACHIEVEMENT_FILENAMES = frozenset({"achievements.json", "achievements.ini"})
IGNORED_DIR_NAMES = frozenset({"settings", "remote", "local", "cache", "temp", "tmp"})
IGNORED_INI_SECTIONS = frozenset(
    {"steamachievements", "achievements", "general", "settings", "steam"}
)
SAFE_APP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_WINDOWS_RESERVED_STEMS = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)


class ParseRetryableError(Exception):
    """Raised when a save file appears transiently locked or mid-write."""


def is_safe_app_id(app_id: str) -> bool:
    """Validate that an AppID folder/route parameter contains no traversal or control chars."""
    if not app_id or "\x00" in app_id or ".." in app_id:
        return False
    if "/" in app_id or "\\" in app_id or ":" in app_id:
        return False
    if app_id.endswith(".") or not SAFE_APP_ID_RE.fullmatch(app_id):
        return False
    stem = app_id.split(".", 1)[0].lower()
    return stem not in _WINDOWS_RESERVED_STEMS


def sanitize_app_id(app_id: str) -> str:
    """Validate and return a clean AppID or raise ValueError on unsafe input."""
    cleaned = app_id.strip()
    if not is_safe_app_id(cleaned):
        raise ValueError(f"Invalid or unsafe AppID: {app_id!r}")
    return cleaned


def _read_text_with_fallback(path: Path) -> str:
    try:
        raw_bytes = path.read_bytes()
    except PermissionError as exc:
        raise ParseRetryableError(f"File locked: {path}") from exc
    except OSError as exc:
        raise ParseRetryableError(f"Unable to read {path}: {exc}") from exc

    if not raw_bytes.strip():
        raise ParseRetryableError(f"Empty achievement file: {path}")

    # Check UTF-16 BOM before UTF-8 so UTF-16LE/BE INI files decode cleanly.
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw_bytes.decode("utf-16")

    for encoding in ("utf-8-sig", "utf-8", "cp1252"):
        try:
            return raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("latin-1", errors="replace")


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _to_int(value: Any, default: int = 0) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return int(value)
    try:
        fval = float(value)
        if not math.isfinite(fval):
            return default
        return int(fval)
    except (OverflowError, TypeError, ValueError):
        return default


def resolve_achievement_target(
    file_path: Path, watch_targets: Sequence[WatchTarget]
) -> tuple[str, str] | None:
    """Return (emulator, app_id) if file_path safely resides inside a watch target."""
    raw_str = str(file_path)
    if "\x00" in raw_str:
        return None

    filename = file_path.name.lower()
    if filename not in ACHIEVEMENT_FILENAMES:
        return None

    try:
        resolved_file = file_path.expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None

    # Sort longest root path first so nested custom folders match most specifically.
    sorted_targets = sorted(
        watch_targets,
        key=lambda item: len(str(item.path)),
        reverse=True,
    )
    for target in sorted_targets:
        resolved_root = target.path.expanduser().resolve(strict=False)
        if not resolved_file.is_relative_to(resolved_root):
            continue

        rel_parts = resolved_file.relative_to(resolved_root).parts
        if len(rel_parts) == 2:
            app_id = rel_parts[0]
        elif len(rel_parts) == 3 and rel_parts[1].lower() == "stats":
            app_id = rel_parts[0]
        else:
            return None

        if app_id.lower() in IGNORED_DIR_NAMES or not is_safe_app_id(app_id):
            return None
        return target.emulator, app_id

    return None


def _parse_goldberg_json(
    text: str, *, emulator: str, app_id: str, source_file: str
) -> list[ParsedAchievement]:
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise ParseRetryableError(f"Incomplete JSON in {source_file}: {exc}") from exc

    records: list[ParsedAchievement] = []

    if isinstance(data, dict):
        for ach_id, entry in data.items():
            if not isinstance(entry, dict):
                continue
            if "earned" not in entry and "achieved" not in entry:
                continue
            earned = _to_bool(entry.get("earned", entry.get("achieved", False)))
            unlocked_at = _to_int(
                entry.get("earned_time", entry.get("unlock_time", entry.get("time", 0)))
            )
            cur_progress = _to_int(
                entry.get("cur_progress", entry.get("progress", 0))
            )
            max_progress = _to_int(entry.get("max_progress", 0))
            records.append(
                ParsedAchievement(
                    app_id=app_id,
                    achievement_id=str(ach_id),
                    emulator=emulator,
                    earned=earned,
                    unlocked_at=unlocked_at if earned else 0,
                    cur_progress=cur_progress,
                    max_progress=max_progress,
                    source_file=source_file,
                )
            )
    elif isinstance(data, list):
        for entry in data:
            if not isinstance(entry, dict):
                continue
            if "earned" not in entry and "achieved" not in entry:
                continue
            ach_id = entry.get("name") or entry.get("id") or entry.get("api_name")
            if not ach_id:
                continue
            earned = _to_bool(entry.get("earned", entry.get("achieved", False)))
            unlocked_at = _to_int(
                entry.get("earned_time", entry.get("unlock_time", entry.get("time", 0)))
            )
            cur_progress = _to_int(
                entry.get("cur_progress", entry.get("progress", 0))
            )
            max_progress = _to_int(entry.get("max_progress", 0))
            records.append(
                ParsedAchievement(
                    app_id=app_id,
                    achievement_id=str(ach_id),
                    emulator=emulator,
                    earned=earned,
                    unlocked_at=unlocked_at if earned else 0,
                    cur_progress=cur_progress,
                    max_progress=max_progress,
                    source_file=source_file,
                )
            )

    return records


def _get_ci(section: configparser.SectionProxy, *keys: str) -> str | None:
    lowered = {k.lower(): v for k, v in section.items()}
    for key in keys:
        if key.lower() in lowered:
            return lowered[key.lower()]
    return None


def _parse_ini_achievements(
    text: str, *, emulator: str, app_id: str, source_file: str
) -> list[ParsedAchievement]:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str  # preserve case of option names
    try:
        parser.read_string(text)
    except configparser.Error as exc:
        raise ParseRetryableError(f"Malformed INI in {source_file}: {exc}") from exc

    records: list[ParsedAchievement] = []
    for section_name in parser.sections():
        if section_name.strip().lower() in IGNORED_INI_SECTIONS:
            continue

        section = parser[section_name]
        achieved_raw = _get_ci(section, "Achieved", "Earned", "Unlocked")
        if achieved_raw is None:
            continue

        earned = _to_bool(achieved_raw)
        unlocked_at = _to_int(
            _get_ci(section, "UnlockTime", "EarnedTime", "Time", "Timestamp")
        )
        cur_progress = _to_int(_get_ci(section, "CurProgress", "Progress"))
        max_progress = _to_int(_get_ci(section, "MaxProgress"))

        records.append(
            ParsedAchievement(
                app_id=app_id,
                achievement_id=section_name,
                emulator=emulator,
                earned=earned,
                unlocked_at=unlocked_at if earned else 0,
                cur_progress=cur_progress,
                max_progress=max_progress,
                source_file=source_file,
            )
        )

    return records


def parse_achievement_file(
    file_path: Path, *, emulator: str, app_id: str
) -> list[ParsedAchievement]:
    """Parse an achievements.json or achievements.ini save file into normalized records."""
    safe_app_id = sanitize_app_id(app_id)
    resolved = file_path.expanduser().resolve(strict=False)
    text = _read_text_with_fallback(resolved)
    source_file = str(resolved)
    suffix = resolved.suffix.lower()

    if suffix == ".json":
        return _parse_goldberg_json(
            text, emulator=emulator, app_id=safe_app_id, source_file=source_file
        )
    if suffix == ".ini":
        return _parse_ini_achievements(
            text, emulator=emulator, app_id=safe_app_id, source_file=source_file
        )
    raise ValueError(f"Unsupported achievement file extension: {resolved}")


def _extract_localized_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for lang in ("english", "en", "default"):
            if isinstance(value.get(lang), str) and value[lang].strip():
                return value[lang].strip()
        for candidate in value.values():
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
    return ""


def parse_schema_json(raw_payload: str | bytes | Any) -> list[SchemaEntry]:
    """Parse Goldberg steam_settings/achievements.json or key-value metadata into SchemaEntry items."""
    if isinstance(raw_payload, (str, bytes)):
        try:
            data = json.loads(raw_payload)
        except RecursionError as exc:
            raise ValueError("Schema JSON nesting depth exceeds safe limit.") from exc
    else:
        data = raw_payload

    if not isinstance(data, (list, dict)):
        raise ValueError("Schema JSON root must be a list or object")

    entries: list[SchemaEntry] = []
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            ach_id = item.get("name") or item.get("id") or item.get("api_name")
            if not ach_id:
                continue
            display_name = _extract_localized_text(
                item.get("displayName") or item.get("display_name") or item.get("title")
            ) or str(ach_id)
            description = _extract_localized_text(item.get("description"))
            hidden = _to_bool(item.get("hidden", False))
            entries.append(
                SchemaEntry(
                    achievement_id=str(ach_id),
                    display_name=display_name,
                    description=description,
                    hidden=hidden,
                )
            )
    else:
        for ach_id, item in data.items():
            if isinstance(item, str):
                entries.append(
                    SchemaEntry(achievement_id=str(ach_id), display_name=item.strip() or str(ach_id))
                )
            elif isinstance(item, dict):
                display_name = _extract_localized_text(
                    item.get("displayName") or item.get("display_name") or item.get("title")
                ) or str(ach_id)
                description = _extract_localized_text(item.get("description"))
                hidden = _to_bool(item.get("hidden", False))
                entries.append(
                    SchemaEntry(
                        achievement_id=str(ach_id),
                        display_name=display_name,
                        description=description,
                        hidden=hidden,
                    )
                )

    return entries
