"""SQLite database layer (tracker.db) for offline achievement tracking."""

from __future__ import annotations

import json
import math
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Sequence

from .models import ParsedAchievement, ScanResult, SchemaEntry, UnlockEvent

VALID_STATUS_FILTERS = frozenset({"all", "unlocked", "locked", "in_progress"})
VALID_SORT_MODES = frozenset({"recent", "oldest", "game", "name", "rarest"})
_HEX16_RE = re.compile(r"^[0-9a-fA-F]{16}$")


def compute_rarity_tier(rarity_pct: float | None) -> str:
    """Map global Steam unlock percentage into a human-friendly rarity tier."""
    if rarity_pct is None:
        return "unknown"
    val = float(rarity_pct)
    if val < 5.0:
        return "ultra_rare"
    if val < 15.0:
        return "very_rare"
    if val < 35.0:
        return "rare"
    if val < 65.0:
        return "uncommon"
    return "common"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class TrackerDB:
    """Thread-safe SQLite repository storing games, achievements, schemas, and scan logs."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000;")
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._write_lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS games (
                    app_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    custom_name TEXT NOT NULL DEFAULT '',
                    primary_emulator TEXT NOT NULL DEFAULT '',
                    last_source_file TEXT NOT NULL DEFAULT '',
                    cover_url TEXT NOT NULL DEFAULT '',
                    cover_path TEXT NOT NULL DEFAULT '',
                    metadata_fetched INTEGER NOT NULL DEFAULT 0,
                    schema_fetched INTEGER NOT NULL DEFAULT 0,
                    rarity_fetched INTEGER NOT NULL DEFAULT 0,
                    install_dir TEXT NOT NULL DEFAULT '',
                    exe_name TEXT NOT NULL DEFAULT '',
                    live_hook_enabled INTEGER NOT NULL DEFAULT 0,
                    anti_cheat_protected INTEGER NOT NULL DEFAULT 0,
                    anti_cheat_name TEXT DEFAULT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS schema_definitions (
                    app_id TEXT NOT NULL,
                    achievement_id TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    hidden INTEGER NOT NULL DEFAULT 0,
                    icon_path TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (app_id, achievement_id)
                );

                CREATE TABLE IF NOT EXISTS achievements (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    app_id TEXT NOT NULL,
                    achievement_id TEXT NOT NULL,
                    emulator TEXT NOT NULL,
                    display_name TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '',
                    icon_path TEXT NOT NULL DEFAULT '',
                    hidden INTEGER NOT NULL DEFAULT 0,
                    rarity_pct REAL DEFAULT NULL,
                    earned INTEGER NOT NULL DEFAULT 0,
                    unlocked_at INTEGER NOT NULL DEFAULT 0,
                    cur_progress INTEGER NOT NULL DEFAULT 0,
                    max_progress INTEGER NOT NULL DEFAULT 0,
                    source TEXT NOT NULL DEFAULT 'disk',
                    source_file TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (app_id, achievement_id)
                );

                CREATE TABLE IF NOT EXISTS scan_history (
                    source_file TEXT PRIMARY KEY,
                    app_id TEXT NOT NULL,
                    emulator TEXT NOT NULL,
                    total_count INTEGER NOT NULL DEFAULT 0,
                    unlocked_count INTEGER NOT NULL DEFAULT 0,
                    last_scanned_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS player_profile (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    display_name TEXT NOT NULL DEFAULT 'Player One',
                    handle TEXT NOT NULL DEFAULT '#TROPHY',
                    title TEXT NOT NULL DEFAULT 'Achievement Hunter',
                    bio TEXT NOT NULL DEFAULT 'Tracking offline & DRM-free PC game unlocks.',
                    status_text TEXT NOT NULL DEFAULT 'Hunting Achievements',
                    avatar_path TEXT NOT NULL DEFAULT '',
                    background_path TEXT NOT NULL DEFAULT '',
                    avatar_preset TEXT NOT NULL DEFAULT 'trophy',
                    background_preset TEXT NOT NULL DEFAULT 'nebula',
                    accent_color TEXT NOT NULL DEFAULT '#f5b942',
                    avatar_frame TEXT NOT NULL DEFAULT 'gold',
                    background_mode TEXT NOT NULL DEFAULT 'cover',
                    background_blur INTEGER NOT NULL DEFAULT 2,
                    background_dim INTEGER NOT NULL DEFAULT 58,
                    card_opacity INTEGER NOT NULL DEFAULT 88,
                    pinned_app_ids TEXT NOT NULL DEFAULT '[]',
                    custom_css TEXT NOT NULL DEFAULT '',
                    custom_html TEXT NOT NULL DEFAULT '',
                    ui_code_enabled INTEGER NOT NULL DEFAULT 1,
                    apply_ui_to_dashboard INTEGER NOT NULL DEFAULT 1,
                    apply_ui_to_watch INTEGER NOT NULL DEFAULT 1,
                    share_token TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS watch_shares (
                    share_id TEXT PRIMARY KEY,
                    manage_secret TEXT NOT NULL,
                    profile_json TEXT NOT NULL,
                    owner_user_id INTEGER DEFAULT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS auth_secrets (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT NOT NULL UNIQUE,
                    display_name TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'player',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_login_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS chat_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL DEFAULT 'global',
                    sender_user_id INTEGER DEFAULT NULL,
                    sender_name TEXT NOT NULL,
                    body TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_achievements_app
                    ON achievements(app_id);
                CREATE INDEX IF NOT EXISTS idx_achievements_earned_time
                    ON achievements(earned, unlocked_at DESC);
                CREATE INDEX IF NOT EXISTS idx_achievements_emulator
                    ON achievements(emulator);
                CREATE INDEX IF NOT EXISTS idx_sessions_user_exp
                    ON sessions(user_id, expires_at);
                CREATE INDEX IF NOT EXISTS idx_chat_room_id
                    ON chat_messages(room_id, id DESC);
                """
            )
            existing_cols = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(games)").fetchall()
            }
            if "cover_url" not in existing_cols:
                conn.execute(
                    "ALTER TABLE games ADD COLUMN cover_url TEXT NOT NULL DEFAULT ''"
                )
            if "cover_path" not in existing_cols:
                conn.execute(
                    "ALTER TABLE games ADD COLUMN cover_path TEXT NOT NULL DEFAULT ''"
                )
            if "metadata_fetched" not in existing_cols:
                conn.execute(
                    "ALTER TABLE games ADD COLUMN metadata_fetched INTEGER NOT NULL DEFAULT 0"
                )
            if "schema_fetched" not in existing_cols:
                conn.execute(
                    "ALTER TABLE games ADD COLUMN schema_fetched INTEGER NOT NULL DEFAULT 0"
                )
            if "rarity_fetched" not in existing_cols:
                conn.execute(
                    "ALTER TABLE games ADD COLUMN rarity_fetched INTEGER NOT NULL DEFAULT 0"
                )
            if "install_dir" not in existing_cols:
                conn.execute(
                    "ALTER TABLE games ADD COLUMN install_dir TEXT NOT NULL DEFAULT ''"
                )
            if "exe_name" not in existing_cols:
                conn.execute(
                    "ALTER TABLE games ADD COLUMN exe_name TEXT NOT NULL DEFAULT ''"
                )
            if "live_hook_enabled" not in existing_cols:
                conn.execute(
                    "ALTER TABLE games ADD COLUMN live_hook_enabled INTEGER NOT NULL DEFAULT 0"
                )
            if "anti_cheat_protected" not in existing_cols:
                conn.execute(
                    "ALTER TABLE games ADD COLUMN anti_cheat_protected INTEGER NOT NULL DEFAULT 0"
                )
            if "anti_cheat_name" not in existing_cols:
                conn.execute(
                    "ALTER TABLE games ADD COLUMN anti_cheat_name TEXT DEFAULT NULL"
                )

            schema_cols = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(schema_definitions)").fetchall()
            }
            if "icon_path" not in schema_cols:
                conn.execute(
                    "ALTER TABLE schema_definitions ADD COLUMN icon_path TEXT NOT NULL DEFAULT ''"
                )

            ach_cols = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(achievements)").fetchall()
            }
            if "icon_path" not in ach_cols:
                conn.execute(
                    "ALTER TABLE achievements ADD COLUMN icon_path TEXT NOT NULL DEFAULT ''"
                )
            if "hidden" not in ach_cols:
                conn.execute(
                    "ALTER TABLE achievements ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0"
                )
            if "rarity_pct" not in ach_cols:
                conn.execute(
                    "ALTER TABLE achievements ADD COLUMN rarity_pct REAL DEFAULT NULL"
                )
            if "source" not in ach_cols:
                conn.execute(
                    "ALTER TABLE achievements ADD COLUMN source TEXT NOT NULL DEFAULT 'disk'"
                )

            share_cols = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(watch_shares)").fetchall()
            }
            if "owner_user_id" not in share_cols:
                conn.execute(
                    "ALTER TABLE watch_shares ADD COLUMN owner_user_id INTEGER DEFAULT NULL"
                )

            user_cols = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(users)").fetchall()
            }
            if "role" not in user_cols:
                conn.execute(
                    "ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'player'"
                )
            admin_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM users WHERE role = 'admin'"
            ).fetchone()
            if admin_row is not None and int(admin_row["cnt"] or 0) == 0:
                conn.execute(
                    "UPDATE users SET role = 'admin' WHERE id = (SELECT MIN(id) FROM users)"
                )

            # Backfill achievements.hidden from already-cached schema_definitions safely.
            conn.execute(
                """
                UPDATE achievements
                SET hidden = 1
                WHERE hidden = 0
                  AND EXISTS (
                      SELECT 1 FROM schema_definitions s
                      WHERE s.app_id = achievements.app_id
                        AND LOWER(s.achievement_id) = LOWER(achievements.achievement_id)
                        AND s.hidden = 1
                  )
                """
            )

            now_iso = _utc_now_iso()
            conn.execute(
                """
                INSERT OR IGNORE INTO player_profile (id, share_token, updated_at)
                VALUES (1, ?, ?)
                """,
                (secrets.token_urlsafe(12), now_iso),
            )
            token_row = conn.execute(
                "SELECT share_token FROM player_profile WHERE id = 1"
            ).fetchone()
            if token_row is not None and not str(token_row["share_token"] or "").strip():
                conn.execute(
                    "UPDATE player_profile SET share_token = ?, updated_at = ? WHERE id = 1",
                    (secrets.token_urlsafe(12), now_iso),
                )

    def game_exists(self, app_id: str) -> bool:
        """Return True if app_id exists in the tracked games table."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM games WHERE app_id = ?", (app_id,)
            ).fetchone()
            return row is not None

    def list_games_needing_metadata(self, *, force: bool = False) -> list[str]:
        """Return AppIDs missing Storefront titles/covers or marked metadata_fetched = 0."""
        with self._connect() as conn:
            if force:
                rows = conn.execute(
                    """
                    SELECT app_id FROM games
                    WHERE (metadata_fetched = 0 OR name = 'App ' || app_id OR cover_path = '')
                    ORDER BY updated_at DESC, app_id ASC
                    """
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT app_id FROM games
                    WHERE metadata_fetched = 0
                    ORDER BY updated_at DESC, app_id ASC
                    """
                ).fetchall()
        return [str(r["app_id"]) for r in rows if str(r["app_id"]).isdigit()]

    def list_games_needing_schema(self, *, force: bool = False) -> list[str]:
        """Return AppIDs for games needing Steam achievement schema or icon metadata."""
        with self._connect() as conn:
            if force:
                rows = conn.execute(
                    """
                    SELECT DISTINCT g.app_id
                    FROM games g
                    LEFT JOIN achievements a ON a.app_id = g.app_id
                    WHERE g.schema_fetched = 0
                       OR a.app_id IS NULL
                       OR a.display_name = a.achievement_id
                       OR a.icon_path = ''
                    ORDER BY g.updated_at DESC, g.app_id ASC
                    """
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT app_id
                    FROM games
                    WHERE schema_fetched = 0
                    ORDER BY updated_at DESC, app_id ASC
                    """
                ).fetchall()
        return [str(r["app_id"]) for r in rows if str(r["app_id"]).isdigit()]

    def mark_schema_fetched(self, app_id: str, schema_fetched: int = 1) -> None:
        """Record whether Steam Web API achievement schema lookup completed for app_id."""
        now_iso = _utc_now_iso()
        with self._write_lock, self._connect() as conn:
            conn.execute(
                "UPDATE games SET schema_fetched = ?, updated_at = ? WHERE app_id = ?",
                (schema_fetched, now_iso, app_id),
            )

    def list_games_needing_rarity(self, *, force: bool = False) -> list[str]:
        """Return numeric AppIDs missing Steam global rarity percentages."""
        with self._connect() as conn:
            if force:
                rows = conn.execute(
                    """
                    SELECT DISTINCT g.app_id
                    FROM games g
                    LEFT JOIN achievements a ON a.app_id = g.app_id
                    WHERE g.rarity_fetched = 0
                       OR a.rarity_pct IS NULL
                    ORDER BY g.updated_at DESC, g.app_id ASC
                    """
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT app_id
                    FROM games
                    WHERE rarity_fetched = 0
                    ORDER BY updated_at DESC, app_id ASC
                    """
                ).fetchall()
        return [str(r["app_id"]) for r in rows if str(r["app_id"]).isdigit()]

    def save_game_rarity(
        self,
        app_id: str,
        percentages: dict[str, float],
        *,
        rarity_fetched: int = 1,
    ) -> int:
        """Update achievements.rarity_pct case-insensitively and record rarity_fetched."""
        now_iso = _utc_now_iso()
        norm_pcts: dict[str, float] = {}
        for ach_id, val in (percentages or {}).items():
            key = str(ach_id or "").strip().lower()
            if not key or val is None or isinstance(val, bool):
                continue
            try:
                fval = float(val)
            except (OverflowError, TypeError, ValueError):
                continue
            if not math.isfinite(fval):
                continue
            clamped = round(max(0.0, min(100.0, fval)), 2)
            norm_pcts[key] = clamped

        updated_rows = 0
        with self._write_lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT id, achievement_id FROM achievements WHERE app_id = ?",
                (app_id,),
            ).fetchall()
            for row in existing:
                pct = norm_pcts.get(str(row["achievement_id"]).lower())
                if pct is None:
                    continue
                conn.execute(
                    "UPDATE achievements SET rarity_pct = ?, updated_at = ? WHERE id = ?",
                    (pct, now_iso, int(row["id"])),
                )
                updated_rows += 1
            conn.execute(
                "UPDATE games SET rarity_fetched = ?, updated_at = ? WHERE app_id = ?",
                (rarity_fetched, now_iso, app_id),
            )
        return updated_rows

    def save_game_metadata(
        self,
        app_id: str,
        *,
        name: str | None = None,
        cover_url: str = "",
        cover_path: str = "",
        metadata_fetched: int = 1,
    ) -> None:
        """Persist Steam Storefront metadata without overwriting manual custom_name."""
        now_iso = _utc_now_iso()
        clean_name = name.strip() if name else ""
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE games
                SET name = CASE WHEN ? != '' THEN ? ELSE name END,
                    cover_url = CASE WHEN ? != '' THEN ? ELSE cover_url END,
                    cover_path = CASE WHEN ? != '' THEN ? ELSE cover_path END,
                    metadata_fetched = ?,
                    updated_at = ?
                WHERE app_id = ?
                """,
                (
                    clean_name,
                    clean_name,
                    cover_url,
                    cover_url,
                    cover_path,
                    cover_path,
                    metadata_fetched,
                    now_iso,
                    app_id,
                ),
            )

    def sync_achievements(
        self,
        *,
        app_id: str,
        emulator: str,
        source_file: str,
        parsed: Sequence[ParsedAchievement],
        emit_unlocks: bool = True,
    ) -> ScanResult:
        """Upsert parsed achievements and return newly unlocked events."""
        now_iso = _utc_now_iso()
        now_epoch = int(time.time())
        new_unlocks: list[UnlockEvent] = []
        unlocked_in_file = sum(1 for item in parsed if item.earned)

        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO games (app_id, name, custom_name, primary_emulator, last_source_file, updated_at)
                VALUES (?, ?, '', ?, ?, ?)
                ON CONFLICT(app_id) DO UPDATE SET
                    primary_emulator = excluded.primary_emulator,
                    last_source_file = excluded.last_source_file,
                    updated_at = excluded.updated_at
                """,
                (app_id, f"App {app_id}", emulator, source_file, now_iso),
            )

            game_row = conn.execute(
                "SELECT CASE WHEN custom_name != '' THEN custom_name ELSE name END AS effective_name "
                "FROM games WHERE app_id = ?",
                (app_id,),
            ).fetchone()
            game_name = str(game_row["effective_name"]) if game_row else f"App {app_id}"

            schema_rows = conn.execute(
                "SELECT achievement_id, display_name, description, icon_path, hidden "
                "FROM schema_definitions WHERE app_id = ?",
                (app_id,),
            ).fetchall()
            schema_map = {
                str(r["achievement_id"]): (
                    str(r["display_name"]),
                    str(r["description"]),
                    str(r["icon_path"] or ""),
                    bool(r["hidden"]),
                )
                for r in schema_rows
            }
            schema_map_lower = {k.lower(): v for k, v in schema_map.items()}

            existing_rows = conn.execute(
                "SELECT achievement_id, emulator, earned, unlocked_at, display_name, description, "
                "icon_path, hidden, rarity_pct, cur_progress, max_progress, source, source_file "
                "FROM achievements WHERE app_id = ?",
                (app_id,),
            ).fetchall()
            existing_map = {str(r["achievement_id"]): r for r in existing_rows}
            existing_map_lower = {k.lower(): r for k, r in existing_map.items()}

            for item in parsed:
                schema_name, schema_desc, schema_icon, schema_hidden = schema_map.get(
                    item.achievement_id
                ) or schema_map_lower.get(item.achievement_id.lower(), ("", "", "", False))
                existing = existing_map.get(item.achievement_id)
                if existing is None:
                    existing = existing_map_lower.get(item.achievement_id.lower())
                incoming_time = (
                    item.unlocked_at
                    if item.unlocked_at > 0
                    else (now_epoch if item.earned else 0)
                )

                if existing is None:
                    display_name = schema_name or item.achievement_id
                    conn.execute(
                        """
                        INSERT INTO achievements (
                            app_id, achievement_id, emulator, display_name, description,
                            icon_path, hidden, earned, unlocked_at, cur_progress, max_progress,
                            source_file, first_seen_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            item.app_id,
                            item.achievement_id,
                            item.emulator,
                            display_name,
                            schema_desc,
                            schema_icon,
                            1 if schema_hidden else 0,
                            1 if item.earned else 0,
                            incoming_time if item.earned else 0,
                            item.cur_progress,
                            item.max_progress,
                            source_file,
                            now_iso,
                            now_iso,
                        ),
                    )
                    if item.earned and emit_unlocks:
                        new_unlocks.append(
                            UnlockEvent(
                                app_id=app_id,
                                game_name=game_name,
                                achievement_id=item.achievement_id,
                                display_name=display_name,
                                description=schema_desc,
                                emulator=item.emulator,
                                unlocked_at=incoming_time,
                                source_file=source_file,
                                icon_path=schema_icon,
                                hidden=schema_hidden,
                                rarity_pct=None,
                            )
                        )
                    continue

                target_ach_id = str(existing["achievement_id"])
                prev_earned = bool(existing["earned"])
                prev_source = str(existing["source"] or "disk")
                prev_time = int(existing["unlocked_at"] or 0)
                display_name = schema_name or str(existing["display_name"] or item.achievement_id)
                description = schema_desc or str(existing["description"] or "")
                icon_path = schema_icon or str(existing["icon_path"] or "")
                final_hidden = bool(existing["hidden"]) or schema_hidden
                rarity_val = (
                    round(float(existing["rarity_pct"]), 1)
                    if existing["rarity_pct"] is not None
                    else None
                )

                # Never downgrade an already-unlocked achievement from a different/empty file.
                final_earned = prev_earned or item.earned
                if not prev_earned and item.earned:
                    final_time = incoming_time
                elif prev_earned:
                    final_time = prev_time if prev_time > 0 else incoming_time
                else:
                    final_time = 0

                final_cur_prog = (
                    item.cur_progress
                    if item.cur_progress > 0 or not prev_earned
                    else int(existing["cur_progress"] or 0)
                )
                final_max_prog = max(item.max_progress, int(existing["max_progress"] or 0))
                final_emulator = (
                    item.emulator
                    if (item.earned or not prev_earned) and prev_source != "live_hook"
                    else str(existing["emulator"])
                )
                final_source_type = (
                    "live_hook"
                    if (prev_earned and prev_source == "live_hook")
                    else "disk"
                )
                final_source = (
                    source_file
                    if (item.earned or not prev_earned) and prev_source != "live_hook"
                    else str(existing["source_file"])
                )

                conn.execute(
                    """
                    UPDATE achievements
                    SET emulator = ?,
                        display_name = ?,
                        description = ?,
                        icon_path = ?,
                        hidden = ?,
                        earned = ?,
                        unlocked_at = ?,
                        cur_progress = ?,
                        max_progress = ?,
                        source = ?,
                        source_file = ?,
                        updated_at = ?
                    WHERE app_id = ? AND achievement_id = ?
                    """,
                    (
                        final_emulator,
                        display_name,
                        description,
                        icon_path,
                        1 if final_hidden else 0,
                        1 if final_earned else 0,
                        final_time,
                        final_cur_prog,
                        final_max_prog,
                        final_source_type,
                        final_source,
                        now_iso,
                        app_id,
                        target_ach_id,
                    ),
                )

                if not prev_earned and item.earned and emit_unlocks:
                    new_unlocks.append(
                        UnlockEvent(
                            app_id=app_id,
                            game_name=game_name,
                            achievement_id=target_ach_id,
                            display_name=display_name,
                            description=description,
                            emulator=item.emulator,
                            unlocked_at=final_time,
                            source_file=source_file,
                            icon_path=icon_path,
                            hidden=final_hidden,
                            rarity_pct=rarity_val,
                        )
                    )

            conn.execute(
                """
                INSERT INTO scan_history (source_file, app_id, emulator, total_count, unlocked_count, last_scanned_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_file) DO UPDATE SET
                    app_id = excluded.app_id,
                    emulator = excluded.emulator,
                    total_count = excluded.total_count,
                    unlocked_count = excluded.unlocked_count,
                    last_scanned_at = excluded.last_scanned_at
                """,
                (source_file, app_id, emulator, len(parsed), unlocked_in_file, now_iso),
            )

        return ScanResult(
            file_path=source_file,
            app_id=app_id,
            emulator=emulator,
            total_count=len(parsed),
            unlocked_count=unlocked_in_file,
            new_unlocks=new_unlocks,
        )

    def update_game_anti_cheat(
        self,
        app_id: str,
        *,
        protected: bool,
        anti_cheat_name: str | None = None,
        install_dir: str | None = None,
    ) -> None:
        """Persist anti-cheat detection status and disable live_hook_enabled if protected."""
        now_iso = _utc_now_iso()
        with self._write_lock, self._connect() as conn:
            if install_dir is not None:
                conn.execute(
                    """
                    UPDATE games
                    SET anti_cheat_protected = ?,
                        anti_cheat_name = ?,
                        install_dir = ?,
                        live_hook_enabled = CASE WHEN ? = 1 THEN 0 ELSE live_hook_enabled END,
                        updated_at = ?
                    WHERE app_id = ?
                    """,
                    (
                        1 if protected else 0,
                        anti_cheat_name if protected else None,
                        install_dir.strip(),
                        1 if protected else 0,
                        now_iso,
                        app_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE games
                    SET anti_cheat_protected = ?,
                        anti_cheat_name = ?,
                        live_hook_enabled = CASE WHEN ? = 1 THEN 0 ELSE live_hook_enabled END,
                        updated_at = ?
                    WHERE app_id = ?
                    """,
                    (
                        1 if protected else 0,
                        anti_cheat_name if protected else None,
                        1 if protected else 0,
                        now_iso,
                        app_id,
                    ),
                )

    def set_game_live_hook(
        self,
        app_id: str,
        *,
        enabled: bool,
        install_dir: str | None = None,
        exe_name: str | None = None,
    ) -> dict | None:
        """Enable or disable opt-in Tier 2 live sentinel for a game, refusing anti-cheat games."""
        now_iso = _utc_now_iso()
        with self._write_lock, self._connect() as conn:
            row = conn.execute(
                "SELECT app_id, anti_cheat_protected, anti_cheat_name FROM games WHERE app_id = ?",
                (app_id,),
            ).fetchone()
            if row is None:
                return None
            if enabled and bool(row["anti_cheat_protected"]):
                raise PermissionError(
                    f"Anti-Cheat Protected Game ({row['anti_cheat_name'] or 'Anti-Cheat'}): "
                    "Live hooking is strictly blocked."
                )
            conn.execute(
                """
                UPDATE games
                SET live_hook_enabled = ?,
                    install_dir = COALESCE(?, install_dir),
                    exe_name = COALESCE(?, exe_name),
                    updated_at = ?
                WHERE app_id = ?
                """,
                (
                    1 if enabled else 0,
                    install_dir.strip() if install_dir is not None else None,
                    exe_name.strip() if exe_name is not None else None,
                    now_iso,
                    app_id,
                ),
            )
        for g in self.list_games():
            if g["app_id"] == app_id:
                return g
        return None

    def record_live_unlock(
        self,
        app_id: str,
        achievement_id: str,
        *,
        emulator: str = "LiveHook",
        unlocked_at: int | None = None,
    ) -> UnlockEvent | None:
        """Persist a Tier 2 Frida memory-hook achievement unlock using union merge semantics."""
        clean_id = str(achievement_id or "").strip()
        if not clean_id:
            return None

        now_iso = _utc_now_iso()
        unlock_ts = int(unlocked_at) if unlocked_at and int(unlocked_at) > 0 else int(time.time())

        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO games (app_id, name, custom_name, primary_emulator, last_source_file, updated_at)
                VALUES (?, ?, '', ?, 'live_sentinel://frida', ?)
                ON CONFLICT(app_id) DO NOTHING
                """,
                (app_id, f"App {app_id}", emulator, now_iso),
            )
            game_row = conn.execute(
                "SELECT CASE WHEN custom_name != '' THEN custom_name ELSE name END AS effective_name, "
                "anti_cheat_protected FROM games WHERE app_id = ?",
                (app_id,),
            ).fetchone()
            if game_row is not None and bool(game_row["anti_cheat_protected"]):
                return None
            game_name = str(game_row["effective_name"]) if game_row else f"App {app_id}"

            schema_row = conn.execute(
                "SELECT display_name, description, icon_path, hidden "
                "FROM schema_definitions WHERE app_id = ? AND LOWER(achievement_id) = LOWER(?)",
                (app_id, clean_id),
            ).fetchone()
            s_name = str(schema_row["display_name"]) if schema_row else ""
            s_desc = str(schema_row["description"]) if schema_row else ""
            s_icon = str(schema_row["icon_path"] or "") if schema_row else ""
            s_hidden = bool(schema_row["hidden"]) if schema_row else False

            existing = conn.execute(
                "SELECT achievement_id, earned, unlocked_at, display_name, description, icon_path, hidden, rarity_pct "
                "FROM achievements WHERE app_id = ? AND LOWER(achievement_id) = LOWER(?)",
                (app_id, clean_id),
            ).fetchone()

            if existing is None:
                display_name = s_name or clean_id
                conn.execute(
                    """
                    INSERT INTO achievements (
                        app_id, achievement_id, emulator, display_name, description,
                        icon_path, hidden, earned, unlocked_at, cur_progress, max_progress,
                        source, source_file, first_seen_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, 1, 1, 'live_hook', 'live_sentinel://frida', ?, ?)
                    """,
                    (
                        app_id,
                        clean_id,
                        emulator,
                        display_name,
                        s_desc,
                        s_icon,
                        1 if s_hidden else 0,
                        unlock_ts,
                        now_iso,
                        now_iso,
                    ),
                )
                return UnlockEvent(
                    app_id=app_id,
                    game_name=game_name,
                    achievement_id=clean_id,
                    display_name=display_name,
                    description=s_desc,
                    emulator=emulator,
                    unlocked_at=unlock_ts,
                    source_file="live_sentinel://frida",
                    icon_path=s_icon,
                    hidden=s_hidden,
                    rarity_pct=None,
                )

            target_ach_id = str(existing["achievement_id"])
            was_earned = bool(existing["earned"])
            prev_time = int(existing["unlocked_at"] or 0)
            final_time = prev_time if (was_earned and prev_time > 0) else unlock_ts
            display_name = s_name or str(existing["display_name"] or target_ach_id)
            description = s_desc or str(existing["description"] or "")
            icon_path = s_icon or str(existing["icon_path"] or "")
            final_hidden = bool(existing["hidden"]) or s_hidden
            rarity_val = (
                round(float(existing["rarity_pct"]), 1)
                if existing["rarity_pct"] is not None
                else None
            )

            conn.execute(
                """
                UPDATE achievements
                SET earned = 1,
                    unlocked_at = ?,
                    display_name = ?,
                    description = ?,
                    icon_path = ?,
                    hidden = ?,
                    source = 'live_hook',
                    source_file = 'live_sentinel://frida',
                    updated_at = ?
                WHERE app_id = ? AND achievement_id = ?
                """,
                (
                    final_time,
                    display_name,
                    description,
                    icon_path,
                    1 if final_hidden else 0,
                    now_iso,
                    app_id,
                    target_ach_id,
                ),
            )
            if was_earned:
                return None
            return UnlockEvent(
                app_id=app_id,
                game_name=game_name,
                achievement_id=target_ach_id,
                display_name=display_name,
                description=description,
                emulator=emulator,
                unlocked_at=final_time,
                source_file="live_sentinel://frida",
                icon_path=icon_path,
                hidden=final_hidden,
                rarity_pct=rarity_val,
            )

    def rename_game(self, app_id: str, name: str) -> dict | None:
        """Assign or clear a human-readable custom name for an AppID."""
        cleaned = name.strip()
        now_iso = _utc_now_iso()
        with self._write_lock, self._connect() as conn:
            row = conn.execute(
                "SELECT app_id FROM games WHERE app_id = ?", (app_id,)
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE games SET custom_name = ?, updated_at = ? WHERE app_id = ?",
                (cleaned, now_iso, app_id),
            )
        games = [g for g in self.list_games() if g["app_id"] == app_id]
        return games[0] if games else None

    def import_schema(self, app_id: str, entries: Sequence[SchemaEntry]) -> int:
        """Store human-readable achievement metadata, backfill existing rows, and seed locked rows."""
        now_iso = _utc_now_iso()
        count = 0
        with self._write_lock, self._connect() as conn:
            game_row = conn.execute(
                "SELECT primary_emulator FROM games WHERE app_id = ?",
                (app_id,),
            ).fetchone()
            default_emulator = (
                str(game_row["primary_emulator"] or "").strip() if game_row else ""
            ) or "Steam"
            existing_rows = conn.execute(
                "SELECT achievement_id FROM achievements WHERE app_id = ?",
                (app_id,),
            ).fetchall()
            existing_ids = {str(r["achievement_id"]) for r in existing_rows}
            existing_lower = {aid.lower() for aid in existing_ids}
            entry_lower = {entry.achievement_id.lower() for entry in entries}
            # Older Goldberg binary/v2 saves use 16-char hex IDs that cannot be paired 1:1
            # with Steam API names; skip seeding locked rows so counts do not double.
            should_seed_locked = not any(
                _HEX16_RE.match(aid) and aid.lower() not in entry_lower for aid in existing_ids
            )

            for entry in entries:
                conn.execute(
                    """
                    INSERT INTO schema_definitions (app_id, achievement_id, display_name, description, hidden, icon_path)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(app_id, achievement_id) DO UPDATE SET
                        display_name = excluded.display_name,
                        description = excluded.description,
                        hidden = excluded.hidden,
                        icon_path = CASE WHEN excluded.icon_path != '' THEN excluded.icon_path ELSE schema_definitions.icon_path END
                    """,
                    (
                        app_id,
                        entry.achievement_id,
                        entry.display_name,
                        entry.description,
                        1 if entry.hidden else 0,
                        entry.icon_path,
                    ),
                )
                conn.execute(
                    """
                    UPDATE achievements
                    SET display_name = ?,
                        description = ?,
                        icon_path = CASE WHEN ? != '' THEN ? ELSE icon_path END,
                        hidden = ?,
                        updated_at = ?
                    WHERE app_id = ?
                      AND (achievement_id = ? OR LOWER(achievement_id) = LOWER(?))
                    """,
                    (
                        entry.display_name,
                        entry.description,
                        entry.icon_path,
                        entry.icon_path,
                        1 if entry.hidden else 0,
                        now_iso,
                        app_id,
                        entry.achievement_id,
                        entry.achievement_id,
                    ),
                )
                if (
                    should_seed_locked
                    and game_row is not None
                    and entry.achievement_id.lower() not in existing_lower
                ):
                    conn.execute(
                        """
                        INSERT INTO achievements (
                            app_id, achievement_id, emulator, display_name, description,
                            icon_path, hidden, earned, unlocked_at, cur_progress, max_progress,
                            source_file, first_seen_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, '', ?, ?)
                        ON CONFLICT(app_id, achievement_id) DO NOTHING
                        """,
                        (
                            app_id,
                            entry.achievement_id,
                            default_emulator,
                            entry.display_name or entry.achievement_id,
                            entry.description,
                            entry.icon_path,
                            1 if entry.hidden else 0,
                            now_iso,
                            now_iso,
                        ),
                    )
                    existing_lower.add(entry.achievement_id.lower())
                count += 1
        return count

    def get_stats(self) -> dict:
        """Return overall achievement counts, completion ratio, and emulator breakdown."""
        with self._connect() as conn:
            totals = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_achievements,
                    COALESCE(SUM(CASE WHEN earned = 1 THEN 1 ELSE 0 END), 0) AS unlocked_achievements,
                    COALESCE(SUM(CASE WHEN hidden = 1 THEN 1 ELSE 0 END), 0) AS hidden_achievements,
                    COALESCE(SUM(CASE WHEN earned = 1 AND rarity_pct IS NOT NULL AND rarity_pct < 5.0 THEN 1 ELSE 0 END), 0) AS ultra_rare_unlocked,
                    COALESCE(SUM(CASE WHEN earned = 1 AND rarity_pct IS NOT NULL AND rarity_pct < 35.0 THEN 1 ELSE 0 END), 0) AS rare_unlocked,
                    COUNT(DISTINCT app_id) AS games_with_achievements,
                    MAX(CASE WHEN earned = 1 THEN unlocked_at ELSE 0 END) AS latest_unlock_at
                FROM achievements
                """
            ).fetchone()
            games_total = conn.execute("SELECT COUNT(*) AS cnt FROM games").fetchone()
            emu_rows = conn.execute(
                """
                SELECT
                    emulator,
                    COUNT(*) AS total,
                    COALESCE(SUM(CASE WHEN earned = 1 THEN 1 ELSE 0 END), 0) AS unlocked,
                    COUNT(DISTINCT app_id) AS games
                FROM achievements
                GROUP BY emulator
                ORDER BY unlocked DESC, total DESC
                """
            ).fetchall()

        total_ach = int(totals["total_achievements"] or 0)
        unlocked_ach = int(totals["unlocked_achievements"] or 0)
        completion_pct = round((unlocked_ach / total_ach) * 100.0, 1) if total_ach > 0 else 0.0

        return {
            "total_games": int(games_total["cnt"] or 0),
            "games_with_achievements": int(totals["games_with_achievements"] or 0),
            "total_achievements": total_ach,
            "unlocked_achievements": unlocked_ach,
            "locked_achievements": max(0, total_ach - unlocked_ach),
            "hidden_achievements": int(totals["hidden_achievements"] or 0),
            "ultra_rare_unlocked": int(totals["ultra_rare_unlocked"] or 0),
            "rare_unlocked": int(totals["rare_unlocked"] or 0),
            "completion_pct": completion_pct,
            "latest_unlock_at": int(totals["latest_unlock_at"] or 0),
            "emulators": [dict(row) for row in emu_rows],
        }

    def list_games(self, emulator: str | None = None) -> list[dict]:
        """Return tracked games with unlock progress and emulator tags."""
        emu_filter = (
            emulator.strip()
            if emulator and emulator.strip() and emulator.strip().lower() != "all"
            else None
        )

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    g.app_id,
                    CASE WHEN g.custom_name != '' THEN g.custom_name ELSE g.name END AS display_name,
                    g.custom_name,
                    g.primary_emulator AS emulator,
                    g.last_source_file,
                    g.cover_url,
                    g.cover_path,
                    g.metadata_fetched,
                    g.schema_fetched,
                    g.rarity_fetched,
                    g.install_dir,
                    g.exe_name,
                    g.live_hook_enabled,
                    g.anti_cheat_protected,
                    g.anti_cheat_name,
                    g.updated_at,
                    COUNT(a.id) AS total_count,
                    COALESCE(SUM(CASE WHEN a.earned = 1 THEN 1 ELSE 0 END), 0) AS unlocked_count,
                    COALESCE(SUM(CASE WHEN a.earned = 1 AND a.source = 'disk' THEN 1 ELSE 0 END), 0) AS disk_unlocked_count,
                    COALESCE(MAX(CASE WHEN a.earned = 1 THEN a.unlocked_at ELSE 0 END), 0) AS latest_unlock_at
                FROM games g
                LEFT JOIN achievements a ON a.app_id = g.app_id
                WHERE (? IS NULL OR UPPER(g.primary_emulator) = UPPER(?))
                GROUP BY g.app_id
                ORDER BY unlocked_count DESC, latest_unlock_at DESC, g.app_id ASC
                """,
                (emu_filter, emu_filter),
            ).fetchall()

        games: list[dict] = []
        for row in rows:
            total = int(row["total_count"] or 0)
            unlocked = int(row["unlocked_count"] or 0)
            pct = round((unlocked / total) * 100.0, 1) if total > 0 else 0.0
            item = dict(row)
            item["live_hook_enabled"] = bool(item.get("live_hook_enabled", 0))
            item["anti_cheat_protected"] = bool(item.get("anti_cheat_protected", 0))
            item["completion_pct"] = pct
            games.append(item)
        return games

    def list_achievements(
        self,
        *,
        app_id: str | None = None,
        emulator: str | None = None,
        status: str = "unlocked",
        query: str | None = None,
        sort: str = "recent",
        limit: int = 250,
        offset: int = 0,
    ) -> dict:
        """Query achievements with parameterized filtering, LIKE escaping, sorting, and pagination."""
        app_filter = (
            app_id.strip()
            if app_id and app_id.strip() and app_id.strip().lower() != "all"
            else None
        )
        emu_filter = (
            emulator.strip()
            if emulator and emulator.strip() and emulator.strip().lower() != "all"
            else None
        )
        norm_status = status.strip().lower()
        if norm_status not in VALID_STATUS_FILTERS:
            norm_status = "unlocked"

        norm_sort = sort.strip().lower()
        if norm_sort not in VALID_SORT_MODES:
            norm_sort = "recent"

        like_pattern = (
            f"%{_escape_like(query.strip())}%" if query and query.strip() else None
        )

        bounded_limit = max(1, min(limit, 1000))
        bounded_offset = max(0, offset)

        filter_params = (
            app_filter,
            app_filter,
            emu_filter,
            emu_filter,
            norm_status,
            norm_status,
            norm_status,
            norm_status,
            like_pattern,
            like_pattern,
            like_pattern,
            like_pattern,
            like_pattern,
            like_pattern,
            like_pattern,
        )

        with self._connect() as conn:
            count_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM achievements a
                LEFT JOIN games g ON g.app_id = a.app_id
                WHERE (? IS NULL OR a.app_id = ?)
                  AND (? IS NULL OR UPPER(a.emulator) = UPPER(?))
                  AND (
                        ? = 'all'
                     OR (? = 'unlocked' AND a.earned = 1)
                     OR (? = 'locked' AND a.earned = 0)
                     OR (? = 'in_progress' AND a.earned = 0 AND a.cur_progress > 0)
                  )
                  AND (
                        ? IS NULL
                     OR a.achievement_id LIKE ? ESCAPE '\\'
                     OR a.display_name LIKE ? ESCAPE '\\'
                     OR a.description LIKE ? ESCAPE '\\'
                     OR a.app_id LIKE ? ESCAPE '\\'
                     OR g.custom_name LIKE ? ESCAPE '\\'
                     OR g.name LIKE ? ESCAPE '\\'
                  )
                """,
                filter_params,
            ).fetchone()
            total_matching = int(count_row["cnt"] or 0)

            rows = conn.execute(
                """
                SELECT
                    a.id,
                    a.app_id,
                    CASE
                        WHEN g.custom_name IS NOT NULL AND g.custom_name != '' THEN g.custom_name
                        WHEN g.name IS NOT NULL AND g.name != '' THEN g.name
                        ELSE 'App ' || a.app_id
                    END AS display_game_name,
                    COALESCE(g.cover_path, '') AS cover_path,
                    a.achievement_id,
                    a.emulator,
                    a.display_name,
                    a.description,
                    COALESCE(a.icon_path, '') AS icon_path,
                    COALESCE(a.hidden, 0) AS hidden,
                    a.rarity_pct,
                    a.earned,
                    a.unlocked_at,
                    a.cur_progress,
                    a.max_progress,
                    a.source_file,
                    a.first_seen_at,
                    a.updated_at
                FROM achievements a
                LEFT JOIN games g ON g.app_id = a.app_id
                WHERE (? IS NULL OR a.app_id = ?)
                  AND (? IS NULL OR UPPER(a.emulator) = UPPER(?))
                  AND (
                        ? = 'all'
                     OR (? = 'unlocked' AND a.earned = 1)
                     OR (? = 'locked' AND a.earned = 0)
                     OR (? = 'in_progress' AND a.earned = 0 AND a.cur_progress > 0)
                  )
                  AND (
                        ? IS NULL
                     OR a.achievement_id LIKE ? ESCAPE '\\'
                     OR a.display_name LIKE ? ESCAPE '\\'
                     OR a.description LIKE ? ESCAPE '\\'
                     OR a.app_id LIKE ? ESCAPE '\\'
                     OR g.custom_name LIKE ? ESCAPE '\\'
                     OR g.name LIKE ? ESCAPE '\\'
                  )
                ORDER BY
                    CASE WHEN ? = 'rarest' THEN CASE WHEN a.rarity_pct IS NULL THEN 1 ELSE 0 END END ASC,
                    CASE WHEN ? = 'rarest' THEN a.rarity_pct END ASC,
                    CASE WHEN ? = 'rarest' THEN a.earned END DESC,
                    CASE WHEN ? = 'game' THEN display_game_name END ASC,
                    CASE WHEN ? = 'name' THEN LOWER(a.display_name) END ASC,
                    CASE WHEN ? = 'oldest' THEN a.earned END DESC,
                    CASE
                        WHEN ? = 'oldest' THEN
                            CASE WHEN a.unlocked_at = 0 THEN 9999999999 ELSE a.unlocked_at END
                    END ASC,
                    CASE WHEN ? IN ('recent', 'game') THEN a.earned END DESC,
                    CASE WHEN ? IN ('recent', 'game') THEN a.unlocked_at END DESC,
                    a.app_id ASC,
                    a.achievement_id ASC
                LIMIT ? OFFSET ?
                """,
                (
                    *filter_params,
                    norm_sort,
                    norm_sort,
                    norm_sort,
                    norm_sort,
                    norm_sort,
                    norm_sort,
                    norm_sort,
                    norm_sort,
                    norm_sort,
                    bounded_limit,
                    bounded_offset,
                ),
            ).fetchall()

        items = []
        for row in rows:
            item = dict(row)
            item["earned"] = bool(item["earned"])
            item["hidden"] = bool(item.get("hidden", 0))
            raw_rarity = item.get("rarity_pct")
            item["rarity_pct"] = round(float(raw_rarity), 1) if raw_rarity is not None else None
            item["rarity_tier"] = compute_rarity_tier(item["rarity_pct"])
            items.append(item)

        return {
            "total": total_matching,
            "limit": bounded_limit,
            "offset": bounded_offset,
            "items": items,
        }

    @staticmethod
    def _serialize_profile_row(row: sqlite3.Row) -> dict:
        data = dict(row)
        raw_pins = data.get("pinned_app_ids") or "[]"
        try:
            parsed_pins = json.loads(raw_pins)
            if not isinstance(parsed_pins, list):
                parsed_pins = []
        except (ValueError, TypeError):
            parsed_pins = []
        data["pinned_app_ids"] = [str(p) for p in parsed_pins[:4] if str(p).strip()]
        data["ui_code_enabled"] = bool(data.get("ui_code_enabled", 1))
        data["apply_ui_to_dashboard"] = bool(data.get("apply_ui_to_dashboard", 1))
        data["apply_ui_to_watch"] = bool(data.get("apply_ui_to_watch", 1))
        data["background_blur"] = int(data.get("background_blur", 2) or 0)
        data["background_dim"] = int(data.get("background_dim", 58) or 0)
        data["card_opacity"] = int(data.get("card_opacity", 88) or 88)
        return data

    def get_profile(self) -> dict:
        """Return the singleton customizable player profile."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM player_profile WHERE id = 1"
            ).fetchone()
            if row is not None:
                return self._serialize_profile_row(row)

        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO player_profile (id, share_token, updated_at)
                VALUES (1, ?, ?)
                """,
                (secrets.token_urlsafe(12), _utc_now_iso()),
            )
            row = conn.execute(
                "SELECT * FROM player_profile WHERE id = 1"
            ).fetchone()
            return self._serialize_profile_row(row)  # type: ignore[arg-type]

    def update_profile(self, updates: dict) -> dict:
        """Persist validated profile, theme, media path, and custom UI code updates."""
        if not updates:
            return self.get_profile()

        with self._write_lock, self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO player_profile (id, share_token, updated_at) VALUES (1, ?, ?)",
                (secrets.token_urlsafe(12), _utc_now_iso()),
            )
            current_row = conn.execute(
                "SELECT * FROM player_profile WHERE id = 1"
            ).fetchone()
            merged = self._serialize_profile_row(current_row)  # type: ignore[arg-type]

            for key in (
                "display_name",
                "handle",
                "title",
                "bio",
                "status_text",
                "avatar_path",
                "background_path",
                "avatar_preset",
                "background_preset",
                "accent_color",
                "avatar_frame",
                "background_mode",
                "custom_css",
                "custom_html",
            ):
                if key in updates:
                    val = updates[key]
                    merged[key] = str(val if val is not None else "")

            for key in ("background_blur", "background_dim", "card_opacity"):
                if key in updates:
                    merged[key] = int(updates[key])

            for key in ("ui_code_enabled", "apply_ui_to_dashboard", "apply_ui_to_watch"):
                if key in updates:
                    merged[key] = bool(updates[key])

            if "pinned_app_ids" in updates:
                merged["pinned_app_ids"] = [
                    str(item).strip()
                    for item in (updates["pinned_app_ids"] or [])
                    if str(item).strip()
                ][:4]

            conn.execute(
                """
                UPDATE player_profile
                SET display_name = ?,
                    handle = ?,
                    title = ?,
                    bio = ?,
                    status_text = ?,
                    avatar_path = ?,
                    background_path = ?,
                    avatar_preset = ?,
                    background_preset = ?,
                    accent_color = ?,
                    avatar_frame = ?,
                    background_mode = ?,
                    background_blur = ?,
                    background_dim = ?,
                    card_opacity = ?,
                    pinned_app_ids = ?,
                    custom_css = ?,
                    custom_html = ?,
                    ui_code_enabled = ?,
                    apply_ui_to_dashboard = ?,
                    apply_ui_to_watch = ?,
                    updated_at = ?
                WHERE id = 1
                """,
                (
                    merged["display_name"],
                    merged["handle"],
                    merged["title"],
                    merged["bio"],
                    merged["status_text"],
                    merged["avatar_path"],
                    merged["background_path"],
                    merged["avatar_preset"],
                    merged["background_preset"],
                    merged["accent_color"],
                    merged["avatar_frame"],
                    merged["background_mode"],
                    int(merged["background_blur"]),
                    int(merged["background_dim"]),
                    int(merged["card_opacity"]),
                    json.dumps(merged["pinned_app_ids"]),
                    merged["custom_css"],
                    merged["custom_html"],
                    1 if merged["ui_code_enabled"] else 0,
                    1 if merged["apply_ui_to_dashboard"] else 0,
                    1 if merged["apply_ui_to_watch"] else 0,
                    _utc_now_iso(),
                ),
            )
            row = conn.execute(
                "SELECT * FROM player_profile WHERE id = 1"
            ).fetchone()
            return self._serialize_profile_row(row)  # type: ignore[arg-type]

    def rotate_share_token(self) -> dict:
        """Replace the player's share_token cleanly, revoking prior watch URLs."""
        new_token = secrets.token_urlsafe(12)
        with self._write_lock, self._connect() as conn:
            conn.execute(
                "UPDATE player_profile SET share_token = ?, updated_at = ? WHERE id = 1",
                (new_token, _utc_now_iso()),
            )
            row = conn.execute(
                "SELECT * FROM player_profile WHERE id = 1"
            ).fetchone()
            return self._serialize_profile_row(row)  # type: ignore[arg-type]

    def reset_profile(self, *, clear_media: bool = True) -> dict:
        """Reset player profile styling and custom UI code to clean factory defaults."""
        current = self.get_profile()
        updates: dict[str, object] = {
            "display_name": "Player One",
            "handle": "#TROPHY",
            "title": "Achievement Hunter",
            "bio": "Tracking offline & DRM-free PC game unlocks.",
            "status_text": "Hunting Achievements",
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
        }
        if clear_media:
            updates["avatar_path"] = ""
            updates["background_path"] = ""
        else:
            updates["avatar_path"] = current.get("avatar_path", "")
            updates["background_path"] = current.get("background_path", "")
        return self.update_profile(updates)

    def create_or_update_watch_share(
        self,
        profile_payload: dict,
        *,
        share_id: str | None = None,
        manage_secret: str | None = None,
        owner_user_id: int | None = None,
    ) -> tuple[str, str, dict]:
        """Persist a client-scoped watch snapshot without mutating the shared default UI."""
        now_iso = _utc_now_iso()
        serialized = json.dumps(profile_payload, ensure_ascii=False)

        with self._write_lock, self._connect() as conn:
            if share_id:
                existing = conn.execute(
                    "SELECT share_id, manage_secret, owner_user_id FROM watch_shares WHERE share_id = ?",
                    (share_id,),
                ).fetchone()
                if existing is not None:
                    expected_secret = str(existing["manage_secret"] or "")
                    if not manage_secret or not secrets.compare_digest(expected_secret, str(manage_secret)):
                        raise PermissionError("Invalid manage_secret for this watch share.")
                    existing_owner = existing["owner_user_id"]
                    if existing_owner is not None and (owner_user_id is None or int(existing_owner) != int(owner_user_id)):
                        raise PermissionError("You do not own this watch share link.")
                    next_owner = existing_owner if existing_owner is not None else owner_user_id
                    conn.execute(
                        """
                        UPDATE watch_shares
                        SET profile_json = ?,
                            owner_user_id = ?,
                            updated_at = ?
                        WHERE share_id = ?
                        """,
                        (serialized, next_owner, now_iso, share_id),
                    )
                    return str(share_id), expected_secret, dict(profile_payload)

            new_share_id = secrets.token_urlsafe(12)
            new_secret = secrets.token_urlsafe(18)
            conn.execute(
                """
                INSERT INTO watch_shares (share_id, manage_secret, profile_json, owner_user_id, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (new_share_id, new_secret, serialized, owner_user_id, now_iso),
            )
            return new_share_id, new_secret, dict(profile_payload)

    def get_watch_share(self, share_id: str) -> dict | None:
        """Load a client-scoped watch profile snapshot by share_id, or None if missing."""
        if not share_id:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT share_id, profile_json, updated_at FROM watch_shares WHERE share_id = ?",
                (share_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            loaded = json.loads(str(row["profile_json"] or "{}"))
            return loaded if isinstance(loaded, dict) else {}
        except (ValueError, TypeError):
            return {}

    def delete_watch_share(
        self,
        share_id: str,
        *,
        manage_secret: str,
        owner_user_id: int | None = None,
    ) -> bool:
        """Delete a watch share after verifying its client manage_secret and owner."""
        with self._write_lock, self._connect() as conn:
            row = conn.execute(
                "SELECT manage_secret, owner_user_id FROM watch_shares WHERE share_id = ?",
                (share_id,),
            ).fetchone()
            if row is None:
                return False
            expected = str(row["manage_secret"] or "")
            if not manage_secret or not secrets.compare_digest(expected, str(manage_secret)):
                raise PermissionError("Invalid manage_secret for this watch share.")
            existing_owner = row["owner_user_id"]
            if existing_owner is not None and (owner_user_id is None or int(existing_owner) != int(owner_user_id)):
                raise PermissionError("You do not own this watch share link.")
            conn.execute("DELETE FROM watch_shares WHERE share_id = ?", (share_id,))
            return True

    def get_or_create_hmac_key(self) -> bytes:
        """Return persistent per-vault 256-bit HMAC key stored cleanly inside SQLite."""
        with self._write_lock, self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM auth_secrets WHERE key = 'session_hmac_key'"
            ).fetchone()
            if row is not None and row["value"]:
                try:
                    raw = bytes.fromhex(str(row["value"]))
                    if len(raw) >= 32:
                        return raw
                except ValueError:
                    pass
            secret_bytes = secrets.token_bytes(32)
            conn.execute(
                """
                INSERT INTO auth_secrets (key, value)
                VALUES ('session_hmac_key', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (secret_bytes.hex(),),
            )
            return secret_bytes

    def count_users(self) -> int:
        """Return total number of registered player accounts in SQLite."""
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
            return int(row["cnt"] or 0) if row is not None else 0

    def create_user(
        self,
        *,
        email: str,
        display_name: str,
        password_hash: str,
        role: str | None = None,
    ) -> dict:
        """Create a new player account cleanly, rejecting duplicate canonical emails."""
        now_iso = _utc_now_iso()
        with self._write_lock, self._connect() as conn:
            assigned_role = role
            if assigned_role is None:
                cnt_row = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
                assigned_role = "admin" if (cnt_row is None or int(cnt_row["cnt"] or 0) == 0) else "player"
            try:
                cur = conn.execute(
                    """
                    INSERT INTO users (email, display_name, password_hash, role, created_at, updated_at, last_login_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (email, display_name, password_hash, assigned_role, now_iso, now_iso, now_iso),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("An account with that email already exists.") from exc
            user_id = int(cur.lastrowid)
            row = conn.execute(
                "SELECT id, email, display_name, role, created_at, updated_at, last_login_at FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            return dict(row) if row is not None else {}

    def get_user_by_email(self, email: str) -> dict | None:
        """Fetch user record including password_hash for internal authentication only."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, email, display_name, password_hash, role, created_at, updated_at, last_login_at
                FROM users
                WHERE email = ?
                """,
                (email,),
            ).fetchone()
            return dict(row) if row is not None else None

    def get_user_by_id(self, user_id: int) -> dict | None:
        """Fetch public user record without password_hash."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, email, display_name, role, created_at, updated_at, last_login_at
                FROM users
                WHERE id = ?
                """,
                (int(user_id),),
            ).fetchone()
            return dict(row) if row is not None else None

    def update_last_login(self, user_id: int) -> None:
        """Record latest successful authentication timestamp."""
        now_iso = _utc_now_iso()
        with self._write_lock, self._connect() as conn:
            conn.execute(
                "UPDATE users SET last_login_at = ?, updated_at = ? WHERE id = ?",
                (now_iso, now_iso, int(user_id)),
            )

    def create_session(self, user_id: int, *, ttl_seconds: int) -> str:
        """Mint a server-side revocable session ID and prune expired rows."""
        now_epoch = int(time.time())
        expires_at = now_epoch + max(60, int(ttl_seconds))
        session_id = secrets.token_urlsafe(24)
        with self._write_lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM sessions WHERE expires_at <= ? OR revoked = 1",
                (now_epoch,),
            )
            conn.execute(
                """
                INSERT INTO sessions (session_id, user_id, created_at, expires_at, revoked)
                VALUES (?, ?, ?, ?, 0)
                """,
                (session_id, int(user_id), now_epoch, expires_at),
            )
        return session_id

    def get_session_user(self, session_id: str) -> dict | None:
        """Look up an active, non-expired, non-revoked session and return its public user."""
        if not session_id:
            return None
        now_epoch = int(time.time())
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT u.id, u.email, u.display_name, u.role, u.created_at, u.last_login_at
                FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.session_id = ?
                  AND s.revoked = 0
                  AND s.expires_at > ?
                """,
                (session_id, now_epoch),
            ).fetchone()
            return dict(row) if row is not None else None

    def revoke_session(self, session_id: str) -> None:
        """Invalidate a session server-side cleanly."""
        if not session_id:
            return
        with self._write_lock, self._connect() as conn:
            conn.execute(
                "UPDATE sessions SET revoked = 1 WHERE session_id = ?",
                (session_id,),
            )

    def list_user_watch_shares(self, user_id: int) -> list[str]:
        """Return share_ids owned by user_id."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT share_id FROM watch_shares WHERE owner_user_id = ? ORDER BY updated_at DESC",
                (int(user_id),),
            ).fetchall()
        return [str(r["share_id"]) for r in rows]

    def add_chat_message(
        self,
        *,
        room_id: str = "global",
        sender_user_id: int | None = None,
        sender_name: str,
        body: str,
    ) -> dict:
        """Persist a sanitized chat message and keep room history bounded."""
        now_iso = _utc_now_iso()
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO chat_messages (room_id, sender_user_id, sender_name, body, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (room_id, sender_user_id, sender_name, body, now_iso),
            )
            msg_id = int(cur.lastrowid)
            conn.execute(
                """
                DELETE FROM chat_messages
                WHERE room_id = ?
                  AND id NOT IN (
                      SELECT id FROM chat_messages WHERE room_id = ? ORDER BY id DESC LIMIT 200
                  )
                """,
                (room_id, room_id),
            )
            return {
                "id": msg_id,
                "room_id": room_id,
                "sender_user_id": sender_user_id,
                "sender_name": sender_name,
                "body": body,
                "created_at": now_iso,
            }

    def list_chat_messages(self, room_id: str = "global", limit: int = 60) -> list[dict]:
        """Return recent chat messages in chronological order."""
        safe_limit = max(1, min(200, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, room_id, sender_user_id, sender_name, body, created_at
                FROM chat_messages
                WHERE room_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (room_id, safe_limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]
