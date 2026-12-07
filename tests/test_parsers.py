"""Tests for Goldberg/GSE JSON and RUNE/CODEX INI achievement parsers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from achievement_tracker.models import WatchTarget
from achievement_tracker.parsers import (
    ParseRetryableError,
    parse_achievement_file,
    parse_schema_json,
    resolve_achievement_target,
)


def test_parse_goldberg_dict_json(tmp_path: Path) -> None:
    ach_file = tmp_path / "1888930" / "achievements.json"
    ach_file.parent.mkdir(parents=True)
    ach_file.write_text(
        json.dumps(
            {
                "0461a39547e3a2a3": {"earned": False, "earned_time": 0},
                "2143304396bed9b2": {"earned": True, "earned_time": 1776865214},
            }
        ),
        encoding="utf-8",
    )

    records = parse_achievement_file(ach_file, emulator="Goldberg", app_id="1888930")
    assert len(records) == 2
    by_id = {r.achievement_id: r for r in records}
    assert by_id["0461a39547e3a2a3"].earned is False
    assert by_id["0461a39547e3a2a3"].unlocked_at == 0
    assert by_id["2143304396bed9b2"].earned is True
    assert by_id["2143304396bed9b2"].unlocked_at == 1776865214


def test_parse_gse_list_json_with_progress(tmp_path: Path) -> None:
    ach_file = tmp_path / "2638890" / "achievements.json"
    ach_file.parent.mkdir(parents=True)
    ach_file.write_text(
        json.dumps(
            [
                {
                    "name": "ACH_ONE",
                    "earned": True,
                    "earned_time": 1794703936,
                    "cur_progress": 10,
                    "max_progress": 10,
                },
                {
                    "name": "ACH_TWO",
                    "earned": False,
                    "earned_time": 0,
                    "progress": 3,
                    "max_progress": 15,
                },
            ]
        ),
        encoding="utf-8",
    )

    records = parse_achievement_file(ach_file, emulator="GSE", app_id="2638890")
    assert len(records) == 2
    assert records[0].achievement_id == "ACH_ONE"
    assert records[0].earned is True
    assert records[1].cur_progress == 3
    assert records[1].max_progress == 15


def test_parse_codex_ini_ignores_steam_achievements_anywhere(tmp_path: Path) -> None:
    ach_file = tmp_path / "367520" / "achievements.ini"
    ach_file.parent.mkdir(parents=True)
    ach_file.write_text(
        "[ACH_20]\n"
        "Achieved=0\n"
        "CurProgress=1\n"
        "MaxProgress=17\n"
        "UnlockTime=0\n\n"
        "[SteamAchievements]\n"
        "00000=ACH_20\n"
        "00001=VOID\n"
        "Count=2\n\n"
        "[VOID]\n"
        "Achieved=1\n"
        "CurProgress=0\n"
        "MaxProgress=0\n"
        "UnlockTime=1767555435\n",
        encoding="utf-8",
    )

    records = parse_achievement_file(ach_file, emulator="CODEX", app_id="367520")
    assert len(records) == 2
    by_id = {r.achievement_id: r for r in records}
    assert "SteamAchievements" not in by_id
    assert by_id["ACH_20"].earned is False
    assert by_id["ACH_20"].cur_progress == 1
    assert by_id["ACH_20"].max_progress == 17
    assert by_id["VOID"].earned is True
    assert by_id["VOID"].unlocked_at == 1767555435


def test_parse_empty_rune_ini_returns_empty_list(tmp_path: Path) -> None:
    ach_file = tmp_path / "1627720" / "achievements.ini"
    ach_file.parent.mkdir(parents=True)
    ach_file.write_text("[SteamAchievements]\nCount=0\n", encoding="utf-8")

    records = parse_achievement_file(ach_file, emulator="RUNE", app_id="1627720")
    assert records == []


def test_partial_json_raises_retryable_error(tmp_path: Path) -> None:
    ach_file = tmp_path / "1234" / "achievements.json"
    ach_file.parent.mkdir(parents=True)
    ach_file.write_text('{"ACH_1": {"earned": tru', encoding="utf-8")

    with pytest.raises(ParseRetryableError):
        parse_achievement_file(ach_file, emulator="Goldberg", app_id="1234")


def test_resolve_achievement_target_paths(tmp_path: Path) -> None:
    goldberg_root = tmp_path / "Goldberg"
    rune_root = tmp_path / "RUNE"
    targets = [
        WatchTarget("Goldberg", goldberg_root, exists=True),
        WatchTarget("RUNE", rune_root, exists=True),
    ]

    assert resolve_achievement_target(
        goldberg_root / "1888930" / "achievements.json", targets
    ) == ("Goldberg", "1888930")
    assert resolve_achievement_target(
        goldberg_root / "1888930" / "stats" / "achievements.json", targets
    ) == ("Goldberg", "1888930")
    assert resolve_achievement_target(
        rune_root / "1245620" / "achievements.ini", targets
    ) == ("RUNE", "1245620")

    # Ignored files and folders
    assert (
        resolve_achievement_target(
            goldberg_root / "settings" / "achievements.json", targets
        )
        is None
    )
    assert (
        resolve_achievement_target(
            rune_root / "1245620" / "leaderboards.ini", targets
        )
        is None
    )
    assert (
        resolve_achievement_target(
            rune_root / "1245620" / "remote" / "achievements.json", targets
        )
        is None
    )


def test_parse_schema_json_list_and_localized() -> None:
    raw = json.dumps(
        [
            {
                "name": "ACH04",
                "displayName": {"english": "Elden Lord", "french": "Seigneur"},
                "description": {"english": "Achieved the Elden Lord ending"},
                "hidden": 1,
            },
            {
                "name": "ACH05",
                "displayName": "Shardbearer Godrick",
                "description": "Defeated Shardbearer Godrick",
                "hidden": 0,
            },
        ]
    )
    entries = parse_schema_json(raw)
    assert len(entries) == 2
    assert entries[0].achievement_id == "ACH04"
    assert entries[0].display_name == "Elden Lord"
    assert entries[0].description == "Achieved the Elden Lord ending"
    assert entries[0].hidden is True
    assert entries[1].display_name == "Shardbearer Godrick"
