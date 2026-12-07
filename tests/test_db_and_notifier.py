"""Tests for SQLite TrackerDB and winotify AchievementNotifier."""

from __future__ import annotations

import sys
from pathlib import Path

from achievement_tracker.db import TrackerDB
from achievement_tracker.models import ParsedAchievement, SchemaEntry, UnlockEvent
from achievement_tracker.notifier import (
    AchievementNotifier,
    _ensure_toast_app_id,
    ensure_trophy_icon,
)


class _FakeToast:
    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.audio_args = None
        self.shown = False

    def set_audio(self, sound, loop: bool = False) -> None:
        self.audio_args = (sound, loop)

    def show(self) -> None:
        self.shown = True


def test_db_tracks_initial_and_incremental_unlocks(tmp_path: Path) -> None:
    db = TrackerDB(tmp_path / "tracker.db")

    # Initial scan silently stores one unlocked and one locked achievement.
    res1 = db.sync_achievements(
        app_id="1245620",
        emulator="RUNE",
        source_file="C:/Public/Documents/Steam/RUNE/1245620/achievements.ini",
        parsed=[
            ParsedAchievement("1245620", "ACH01", "RUNE", True, 1770000000),
            ParsedAchievement("1245620", "ACH02", "RUNE", False, 0, cur_progress=2, max_progress=5),
        ],
        emit_unlocks=False,
    )
    assert res1.unlocked_count == 1
    assert res1.new_unlocks == []

    # Subsequent live update unlocks ACH02 -> should emit 1 UnlockEvent.
    res2 = db.sync_achievements(
        app_id="1245620",
        emulator="RUNE",
        source_file="C:/Public/Documents/Steam/RUNE/1245620/achievements.ini",
        parsed=[
            ParsedAchievement("1245620", "ACH01", "RUNE", True, 1770000000),
            ParsedAchievement("1245620", "ACH02", "RUNE", True, 1770005000, cur_progress=5, max_progress=5),
        ],
        emit_unlocks=True,
    )
    assert len(res2.new_unlocks) == 1
    assert res2.new_unlocks[0].achievement_id == "ACH02"
    assert res2.new_unlocks[0].unlocked_at == 1770005000

    # Re-syncing the same file produces zero duplicate unlock events.
    res3 = db.sync_achievements(
        app_id="1245620",
        emulator="RUNE",
        source_file="C:/Public/Documents/Steam/RUNE/1245620/achievements.ini",
        parsed=[
            ParsedAchievement("1245620", "ACH01", "RUNE", True, 1770000000),
            ParsedAchievement("1245620", "ACH02", "RUNE", True, 1770005000),
        ],
        emit_unlocks=True,
    )
    assert res3.new_unlocks == []

    # A separate empty save folder should NOT downgrade already-unlocked ACH01.
    db.sync_achievements(
        app_id="1245620",
        emulator="Goldberg",
        source_file="C:/AppData/Goldberg/1245620/achievements.json",
        parsed=[ParsedAchievement("1245620", "ACH01", "Goldberg", False, 0)],
        emit_unlocks=True,
    )
    stats = db.get_stats()
    assert stats["unlocked_achievements"] == 2
    assert stats["total_achievements"] == 2


def test_db_rename_and_schema_import(tmp_path: Path) -> None:
    db = TrackerDB(tmp_path / "tracker.db")
    db.sync_achievements(
        app_id="367520",
        emulator="CODEX",
        source_file="codex/367520/achievements.ini",
        parsed=[ParsedAchievement("367520", "VOID", "CODEX", True, 1767555435)],
        emit_unlocks=False,
    )

    renamed = db.rename_game("367520", "Hollow Knight")
    assert renamed is not None
    assert renamed["display_name"] == "Hollow Knight"

    imported = db.import_schema(
        "367520",
        [SchemaEntry("VOID", "Dream No More", "Defeat the Radiance")],
    )
    assert imported == 1

    listing = db.list_achievements(app_id="367520", query="Radiance")
    assert listing["total"] == 1
    assert listing["items"][0]["display_name"] == "Dream No More"
    assert listing["items"][0]["display_game_name"] == "Hollow Knight"


def test_notifier_creates_icon_and_batches_toasts(tmp_path: Path) -> None:
    icon = ensure_trophy_icon(tmp_path / "assets")
    assert icon.is_file()
    assert icon.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

    created: list[_FakeToast] = []

    def factory(**kwargs) -> _FakeToast:
        t = _FakeToast(**kwargs)
        created.append(t)
        return t

    notifier = AchievementNotifier(enabled=True, icon_path=icon, toast_factory=factory)
    events = [
        UnlockEvent("1", "Test Game", f"ACH_{i}", f"Trophy {i}", "Desc", "RUNE", 1770000000 + i, "f")
        for i in range(5)
    ]
    sent = notifier.notify_unlocks(events)
    assert sent == 3
    assert len(created) == 3
    assert all(t.shown for t in created)
    assert "Multiple Achievements Unlocked!" in created[-1].kwargs["title"]
    assert "+3 more achievements unlocked" in created[-1].kwargs["msg"]


def test_notifier_uses_cached_achievement_icon_and_falls_back_safely(tmp_path: Path) -> None:
    fallback_icon = ensure_trophy_icon(tmp_path / "assets")
    icons_dir = tmp_path / "icons"
    ach_icon = icons_dir / "403640" / "ACH_1.jpg"
    ach_icon.parent.mkdir(parents=True)
    ach_icon.write_bytes(b"\xff\xd8\xff\xe0ICON")

    created: list[_FakeToast] = []

    def factory(**kwargs) -> _FakeToast:
        t = _FakeToast(**kwargs)
        created.append(t)
        return t

    notifier = AchievementNotifier(
        enabled=True,
        icon_path=fallback_icon,
        icons_dir=icons_dir,
        toast_factory=factory,
    )

    # Cached achievement icon is resolved and passed to winotify.Notification.
    notifier.notify_unlocks(
        [
            UnlockEvent(
                "403640",
                "Dishonored 2",
                "ACH_1",
                "Imperial Seal",
                "Recovered your signet ring",
                "CODEX",
                1770000000,
                "f",
                icon_path="/static/icons/403640/ACH_1.jpg",
            )
        ]
    )
    assert Path(created[0].kwargs["icon"]) == ach_icon.resolve()

    # Traversal or missing icon falls back cleanly to trophy.png.
    notifier.notify_unlocks(
        [
            UnlockEvent(
                "403640",
                "Dishonored 2",
                "ACH_2",
                "Missing",
                "",
                "CODEX",
                1770000001,
                "f",
                icon_path="/static/icons/../../secret.jpg",
            )
        ]
    )
    assert Path(created[1].kwargs["icon"]) == fallback_icon


def test_empty_ini_game_needs_schema_seeds_locked_and_unlocks_case_insensitively(tmp_path: Path) -> None:
    db = TrackerDB(tmp_path / "tracker.db")
    db.sync_achievements(
        app_id="1627720",
        emulator="RUNE",
        source_file="C:/Public/Documents/Steam/RUNE/1627720/achievements.ini",
        parsed=[],
        emit_unlocks=False,
    )

    assert db.list_games_needing_schema() == ["1627720"]
    assert db.list_games_needing_schema(force=True) == ["1627720"]

    imported = db.import_schema(
        "1627720",
        [
            SchemaEntry("ACH_1", "Puppet's Cradle", "Wake up", icon_path="/static/icons/1627720/ACH_1.jpg"),
            SchemaEntry("ACH_2", "Collector", "Find all records", icon_path="/static/icons/1627720/ACH_2.jpg"),
        ],
    )
    assert imported == 2
    db.mark_schema_fetched("1627720", 1)

    locked = db.list_achievements(app_id="1627720", status="locked")
    assert locked["total"] == 2
    assert {item["display_name"] for item in locked["items"]} == {"Puppet's Cradle", "Collector"}
    assert all(item["emulator"] == "RUNE" for item in locked["items"])

    # Unlock arrives with lowercase achievement ID from emulator INI -> matches schema-seeded ACH_2 cleanly.
    res = db.sync_achievements(
        app_id="1627720",
        emulator="RUNE",
        source_file="C:/Public/Documents/Steam/RUNE/1627720/achievements.ini",
        parsed=[ParsedAchievement("1627720", "ach_2", "RUNE", True, 1790000000)],
        emit_unlocks=True,
    )
    assert len(res.new_unlocks) == 1
    assert res.new_unlocks[0].achievement_id == "ACH_2"
    assert res.new_unlocks[0].display_name == "Collector"
    assert res.new_unlocks[0].icon_path == "/static/icons/1627720/ACH_2.jpg"

    assert db.list_achievements(app_id="1627720", status="all")["total"] == 2
    assert db.list_achievements(app_id="1627720", status="unlocked")["total"] == 1
    assert db.list_achievements(app_id="1627720", status="locked")["total"] == 1


def test_import_schema_skips_seeding_for_legacy_hex_hashed_saves(tmp_path: Path) -> None:
    db = TrackerDB(tmp_path / "tracker.db")
    db.sync_achievements(
        app_id="1888930",
        emulator="Goldberg",
        source_file="C:/Users/Test/AppData/Roaming/GSE Saves/1888930/achievements.json",
        parsed=[ParsedAchievement("1888930", "a1b2c3d4e5f60718", "Goldberg", True, 1770000000)],
        emit_unlocks=False,
    )

    db.import_schema(
        "1888930",
        [SchemaEntry("ENDURE_AND_SURVIVE", "Endure and Survive", "Collect all comics")],
    )

    listing = db.list_achievements(app_id="1888930", status="all")
    assert listing["total"] == 1
    assert listing["items"][0]["achievement_id"] == "a1b2c3d4e5f60718"


def test_ensure_toast_app_id_registers_hkcu_values(tmp_path: Path, monkeypatch) -> None:
    icon = ensure_trophy_icon(tmp_path / "assets")
    recorded: list[tuple[str, str, object]] = []

    class _FakeKey:
        def __init__(self, subkey: str) -> None:
            self.subkey = subkey

        def __enter__(self) -> _FakeKey:
            return self

        def __exit__(self, *_args) -> None:
            return None

    class _FakeWinreg:
        HKEY_CURRENT_USER = 1
        KEY_SET_VALUE = 2
        REG_SZ = 3

        def CreateKeyEx(self, root, subkey, reserved, access):  # noqa: N802
            assert root == self.HKEY_CURRENT_USER
            return _FakeKey(subkey)

        def SetValueEx(self, key, name, reserved, reg_type, value):  # noqa: N802
            recorded.append((key.subkey, name, value))

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "winreg", _FakeWinreg())

    # Invalid IDs with path separators are ignored silently.
    _ensure_toast_app_id("bad\\id", icon)
    assert recorded == []

    _ensure_toast_app_id("Test Tracker", icon)
    assert recorded == [
        ("SOFTWARE\\Classes\\AppUserModelId\\Test Tracker", "DisplayName", "Test Tracker"),
        ("SOFTWARE\\Classes\\AppUserModelId\\Test Tracker", "IconUri", str(icon.resolve(strict=False))),
    ]
