"""Integration tests for the watchdog watcher and FastAPI dashboard."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from fastapi.testclient import TestClient

from achievement_tracker.config import TrackerConfig
from achievement_tracker.db import TrackerDB
from achievement_tracker.models import UnlockEvent, WatchTarget
from achievement_tracker.watcher import AchievementWatcher
from achievement_tracker.web import create_app


class _RecordingNotifier:
    def __init__(self) -> None:
        self.enabled = True
        self.events: list[UnlockEvent] = []
        self.test_sent = 0

    def notify_unlocks(self, events) -> int:
        self.events.extend(events)
        return len(events)

    def send_test_notification(self) -> bool:
        self.test_sent += 1
        return True


def _wait_until(predicate, timeout: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_watchdog_detects_live_goldberg_and_rune_unlocks(tmp_path: Path) -> None:
    goldberg_dir = tmp_path / "Goldberg"
    rune_dir = tmp_path / "RUNE"
    (goldberg_dir / "1888930").mkdir(parents=True)
    (rune_dir / "1245620").mkdir(parents=True)

    gb_file = goldberg_dir / "1888930" / "achievements.json"
    gb_file.write_text(
        json.dumps({"ACH_START": {"earned": True, "earned_time": 1770000000}}),
        encoding="utf-8",
    )

    cfg = TrackerConfig(
        db_path=tmp_path / "tracker.db",
        watch_targets=[
            WatchTarget("Goldberg", goldberg_dir, exists=True),
            WatchTarget("RUNE", rune_dir, exists=True),
        ],
        debounce_seconds=0.08,
        rescan_interval_seconds=5.0,
        covers_dir=tmp_path / "covers",
        auto_fetch_metadata=False,
    )
    db = TrackerDB(cfg.db_path)
    notifier = _RecordingNotifier()
    watcher = AchievementWatcher(cfg, db, notifier)  # type: ignore[arg-type]

    watcher.start(initial_scan=True, notify_initial=False)
    try:
        # Initial scan must NOT trigger notifications.
        assert notifier.events == []
        assert db.get_stats()["unlocked_achievements"] == 1

        # Simulate unlocking a new achievement via Goldberg atomic write/modification.
        gb_file.write_text(
            json.dumps(
                {
                    "ACH_START": {"earned": True, "earned_time": 1770000000},
                    "ACH_NEW": {"earned": True, "earned_time": 1770001234},
                }
            ),
            encoding="utf-8",
        )
        assert _wait_until(lambda: any(e.achievement_id == "ACH_NEW" for e in notifier.events))

        # Simulate atomic rename/move for RUNE achievements.ini.
        tmp_ini = rune_dir / "1245620" / "achievements.ini.tmp"
        final_ini = rune_dir / "1245620" / "achievements.ini"
        tmp_ini.write_text(
            "[RUNE_ACH_1]\nAchieved=1\nCurProgress=0\nMaxProgress=0\nUnlockTime=1770002222\n",
            encoding="utf-8",
        )
        os.replace(tmp_ini, final_ini)
        assert _wait_until(lambda: any(e.achievement_id == "RUNE_ACH_1" for e in notifier.events))

        stats = db.get_stats()
        assert stats["unlocked_achievements"] == 3
        assert stats["total_games"] == 2
    finally:
        watcher.stop()


def test_fastapi_dashboard_and_api_routes(tmp_path: Path) -> None:
    codex_dir = tmp_path / "CODEX"
    (codex_dir / "814380").mkdir(parents=True)
    (codex_dir / "814380" / "achievements.ini").write_text(
        "[BOSS_1]\nAchieved=1\nCurProgress=0\nMaxProgress=0\nUnlockTime=1765000000\n"
        "[BOSS_2]\nAchieved=0\nCurProgress=1\nMaxProgress=3\nUnlockTime=0\n"
        "[SteamAchievements]\n00000=BOSS_1\n00001=BOSS_2\nCount=2\n",
        encoding="utf-8",
    )

    cfg = TrackerConfig(
        db_path=tmp_path / "tracker.db",
        watch_targets=[WatchTarget("CODEX", codex_dir, exists=True)],
        toast_enabled=False,
        covers_dir=tmp_path / "covers",
        auto_fetch_metadata=False,
    )
    db = TrackerDB(cfg.db_path)
    notifier = _RecordingNotifier()
    watcher = AchievementWatcher(cfg, db, notifier)  # type: ignore[arg-type]
    watcher.scan_all(emit_unlocks=False)

    app = create_app(db, watcher=watcher, config=cfg, notifier=notifier)  # type: ignore[arg-type]
    client = TestClient(app)

    home = client.get("/")
    assert home.status_code == 200
    assert "Offline Achievement Tracker" in home.text

    health = client.get("/api/health").json()
    assert health["status"] == "ok"

    stats = client.get("/api/stats").json()
    assert stats["unlocked_achievements"] == 1
    assert stats["total_achievements"] == 2

    # Rename game
    rename = client.patch("/api/games/814380", json={"name": "Sekiro"})
    assert rename.status_code == 200
    assert rename.json()["game"]["display_name"] == "Sekiro"

    # Import schema metadata
    schema_resp = client.post(
        "/api/games/814380/schema",
        json={
            "schema": [
                {
                    "name": "BOSS_1",
                    "displayName": "Gyoubu Masataka Oniwa",
                    "description": "Defeated Gyoubu Masataka Oniwa",
                }
            ]
        },
    )
    assert schema_resp.status_code == 200
    assert schema_resp.json()["imported"] == 1

    ach_resp = client.get("/api/achievements", params={"app_id": "814380", "status": "unlocked"}).json()
    assert ach_resp["total"] == 1
    assert ach_resp["items"][0]["display_name"] == "Gyoubu Masataka Oniwa"
    assert ach_resp["items"][0]["display_game_name"] == "Sekiro"

    # In-progress filter
    prog_resp = client.get("/api/achievements", params={"status": "in_progress"}).json()
    assert prog_resp["total"] == 1
    assert prog_resp["items"][0]["achievement_id"] == "BOSS_2"

    # Watchers & Test Toast
    watchers_resp = client.get("/api/watchers").json()
    assert len(watchers_resp["targets"]) == 1
    assert watchers_resp["targets"][0]["exists"] is True

    toast_resp = client.post("/api/test-notification").json()
    assert toast_resp["sent"] is True
    assert notifier.test_sent == 1


def test_watcher_sse_unlock_emits_hidden_and_rarity_fields(tmp_path: Path) -> None:
    from achievement_tracker.models import SchemaEntry

    goldberg_dir = tmp_path / "Goldberg"
    save_dir = goldberg_dir / "1245620"
    save_dir.mkdir(parents=True)
    save_file = save_dir / "achievements.json"
    save_file.write_text(
        json.dumps({"ACH_SECRET": {"earned": False, "earned_time": 0}}),
        encoding="utf-8",
    )

    cfg = TrackerConfig(
        db_path=tmp_path / "tracker.db",
        watch_targets=[WatchTarget("Goldberg", goldberg_dir, exists=True)],
        debounce_seconds=0.05,
        rescan_interval_seconds=5.0,
        covers_dir=tmp_path / "covers",
        auto_fetch_metadata=False,
    )
    db = TrackerDB(cfg.db_path)
    notifier = _RecordingNotifier()
    watcher = AchievementWatcher(cfg, db, notifier)  # type: ignore[arg-type]
    event_q = watcher.subscribe()
    emitted_sse: list[dict] = []

    def _drain() -> list[dict]:
        while not event_q.empty():
            emitted_sse.append(event_q.get_nowait())
        return emitted_sse

    watcher.start(initial_scan=True, notify_initial=False)
    try:
        db.import_schema(
            "1245620",
            [SchemaEntry("ACH_SECRET", "Secret Trial", "Finish hidden boss", hidden=True)],
        )
        db.save_game_rarity("1245620", {"ach_secret": 3.4})

        save_file.write_text(
            json.dumps({"ACH_SECRET": {"earned": True, "earned_time": 1770003333}}),
            encoding="utf-8",
        )
        assert _wait_until(lambda: any(e.get("type") == "unlock" for e in _drain()))
        unlock_msg = next(e for e in emitted_sse if e.get("type") == "unlock")
        assert unlock_msg["achievement_id"] == "ACH_SECRET"
        assert unlock_msg["hidden"] is True
        assert unlock_msg["rarity_pct"] == 3.4
        assert unlock_msg["rarity_tier"] == "ultra_rare"
        assert len(notifier.events) == 1
        assert notifier.events[0].hidden is True
        assert notifier.events[0].rarity_pct == 3.4
    finally:
        watcher.unsubscribe(event_q)
        watcher.stop()

