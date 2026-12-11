"""Tests for Two-Tiered Achievement Engine, Anti-Cheat Shield, and SQLite Union Sync."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from achievement_tracker.config import TrackerConfig
from achievement_tracker.db import TrackerDB
from achievement_tracker.live_sentinel import (
    LiveSentinel,
    detect_anti_cheat,
    discover_hidden_ini_paths,
    parse_emulator_config,
)
from achievement_tracker.models import ParsedAchievement
from achievement_tracker.web import create_app


def test_anti_cheat_detector_covers_all_required_signatures(tmp_path: Path) -> None:
    markers = [
        ("EasyAntiCheat_EOS.dll", "EasyAntiCheat"),
        ("BEService_x64.exe", "BattlEye"),
        ("vgk.sys", "Riot Vanguard"),
        ("GameGuard.des", "nProtect GameGuard"),
        ("PnkBstrA.exe", "PunkBuster"),
        ("xhunter1.sys", "XIGNCODE3"),
        ("mhyprot2.sys", "Ricochet / FACEIT / Kernel AC"),
        ("faceit_ac.sys", "Ricochet / FACEIT / Kernel AC"),
        ("ricochet_driver.sys", "Ricochet / FACEIT / Kernel AC"),
    ]
    for idx, (filename, expected_group) in enumerate(markers):
        gdir = tmp_path / f"game_{idx}"
        (gdir / "Binaries").mkdir(parents=True)
        (gdir / "Binaries" / filename).write_text("stub", encoding="utf-8")
        has_ac, ac_name = detect_anti_cheat(gdir)
        assert has_ac is True
        assert ac_name == expected_group

    clean_dir = tmp_path / "offline_singleplayer"
    (clean_dir / "Binaries" / "Win64").mkdir(parents=True)
    (clean_dir / "Binaries" / "Win64" / "Game.exe").write_text("clean", encoding="utf-8")
    has_ac, ac_name = detect_anti_cheat(clean_dir)
    assert has_ac is False
    assert ac_name is None


def test_tier1_ini_seeker_parses_storage_path_and_steam_settings(tmp_path: Path) -> None:
    game_dir = tmp_path / "Expedition33"
    emu_dir = game_dir / "Engine" / "Binaries" / "Win64"
    emu_dir.mkdir(parents=True)
    steam_settings = game_dir / "steam_settings"
    steam_settings.mkdir()
    hidden_save = tmp_path / "HiddenRuneStorage" / "1903340"
    hidden_save.mkdir(parents=True)

    ini_file = emu_dir / "steam_emu.ini"
    ini_file.write_text(
        f"[Settings]\nAppId=1903340\nAccountId=76561197960271872\nStoragePath={hidden_save}\n",
        encoding="utf-8",
    )

    parsed_ini = parse_emulator_config(ini_file)
    assert parsed_ini["app_id"] == "1903340"
    assert parsed_ini["account_id"] == "76561197960271872"
    assert hidden_save.resolve() in parsed_ini["paths"]

    discovered = discover_hidden_ini_paths(game_dir, "1903340")
    assert hidden_save.resolve() in discovered
    assert steam_settings.resolve() in discovered


def test_sqlite_union_sync_preserves_live_hook_unlocks_on_empty_disk(tmp_path: Path) -> None:
    db = TrackerDB(tmp_path / "tracker.db")

    # 1. Initial empty disk scan (Count=0) registers locked entries
    db.sync_achievements(
        app_id="1903340",
        emulator="RUNE",
        source_file="RUNE/1903340/achievements.ini",
        parsed=[ParsedAchievement("1903340", "ACH_FIRST", "RUNE", False, 0)],
        emit_unlocks=False,
    )

    # 2. Tier 2 Live Sentinel records an unlock with source='live_hook'
    event = db.record_live_unlock("1903340", "ACH_FIRST", unlocked_at=1790000123)
    assert event is not None
    assert event.achievement_id == "ACH_FIRST"

    # 3. Subsequent empty disk scan (both Count=0 list and locked item) must NOT overwrite live_hook
    db.sync_achievements(
        app_id="1903340",
        emulator="RUNE",
        source_file="RUNE/1903340/achievements.ini",
        parsed=[],
        emit_unlocks=False,
    )
    db.sync_achievements(
        app_id="1903340",
        emulator="RUNE",
        source_file="RUNE/1903340/achievements.ini",
        parsed=[ParsedAchievement("1903340", "ACH_FIRST", "RUNE", False, 0)],
        emit_unlocks=False,
    )

    items = db.list_achievements(app_id="1903340", status="all")["items"]
    assert len(items) == 1
    assert items[0]["earned"] == 1
    assert items[0]["unlocked_at"] == 1790000123

    # Verify raw SQLite source column & uniqueness directly
    with db._connect() as conn:
        row = conn.execute(
            "SELECT source, COUNT(*) AS cnt FROM achievements WHERE app_id = '1903340' AND achievement_id = 'ACH_FIRST'"
        ).fetchone()
        assert row["source"] == "live_hook"
        assert row["cnt"] == 1


def test_live_sentinel_enforces_three_conditions_and_api_hard_blocks_anticheat(
    tmp_path: Path,
) -> None:
    db = TrackerDB(tmp_path / "tracker.db")
    db.sync_achievements(
        app_id="1903340",
        emulator="RUNE",
        source_file="RUNE/1903340/achievements.ini",
        parsed=[ParsedAchievement("1903340", "ACH_1", "RUNE", False, 0)],
        emit_unlocks=False,
    )

    ac_dir = tmp_path / "EACGame"
    (ac_dir / "EasyAntiCheat").mkdir(parents=True)
    (ac_dir / "EasyAntiCheat" / "EasyAntiCheat_EOS.dll").write_text("x", encoding="utf-8")

    sentinel = LiveSentinel(lambda _a, _id: None)
    assert sentinel.attach_to_game("1903340", "Game.exe", ac_dir, live_hook_enabled=False)["status"] == "blocked"
    assert (
        sentinel.attach_to_game("1903340", "Game.exe", ac_dir, live_hook_enabled=True)["status"]
        == "blocked_anticheat"
    )
    assert (
        sentinel.attach_to_game(
            "1903340", "Game.exe", tmp_path / "Clean", live_hook_enabled=True, disk_unlocked_count=3
        )["status"]
        == "skipped"
    )

    cfg = TrackerConfig(
        db_path=db.db_path,
        covers_dir=tmp_path / "covers",
        icons_dir=tmp_path / "icons",
        profile_dir=tmp_path / "profile",
        watch_targets=[],
        toast_enabled=False,
        auto_fetch_metadata=False,
    )
    client = TestClient(create_app(db, config=cfg))

    # Hard block at FastAPI backend when anti-cheat is detected in install_dir
    blocked = client.post(
        "/api/games/1903340/live-hook",
        json={"enabled": True, "install_dir": str(ac_dir), "exe_name": "Game.exe"},
    )
    assert blocked.status_code == 403
    assert "Anti-Cheat Protected Game" in blocked.json()["detail"]

    games = client.get("/api/games").json()["games"]
    assert games[0]["anti_cheat_protected"] is True
    assert games[0]["anti_cheat_name"] == "EasyAntiCheat"
    assert games[0]["live_hook_enabled"] is False
