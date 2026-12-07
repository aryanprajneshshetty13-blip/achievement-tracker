"""Concurrency & SQLite WAL stress tests under simultaneous watcher writes and HTTP bursts."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path

import httpx

from achievement_tracker.config import TrackerConfig
from achievement_tracker.db import TrackerDB
from achievement_tracker.models import WatchTarget
from achievement_tracker.watcher import AchievementWatcher
from achievement_tracker.web import create_app


class _SilentNotifier:
    enabled = False

    def notify_unlocks(self, events) -> int:
        return len(events)

    def send_test_notification(self) -> bool:
        return True


def test_high_concurrency_reads_and_watcher_writes_no_db_locked(tmp_path: Path) -> None:
    goldberg_dir = tmp_path / "Goldberg"
    rune_dir = tmp_path / "RUNE"
    (goldberg_dir / "1888930").mkdir(parents=True)
    (rune_dir / "1245620").mkdir(parents=True)

    gb_file = goldberg_dir / "1888930" / "achievements.json"
    rune_file = rune_dir / "1245620" / "achievements.ini"

    gb_file.write_text(
        json.dumps({"GB_0": {"earned": True, "earned_time": 1770000000}}),
        encoding="utf-8",
    )
    rune_file.write_text(
        "[RUNE_0]\nAchieved=1\nCurProgress=0\nMaxProgress=0\nUnlockTime=1770000000\n",
        encoding="utf-8",
    )

    cfg = TrackerConfig(
        db_path=tmp_path / "tracker.db",
        watch_targets=[
            WatchTarget("Goldberg", goldberg_dir, exists=True),
            WatchTarget("RUNE", rune_dir, exists=True),
        ],
        debounce_seconds=0.05,
        rescan_interval_seconds=10.0,
        toast_enabled=False,
        covers_dir=tmp_path / "covers",
        auto_fetch_metadata=False,
    )
    db = TrackerDB(cfg.db_path)
    watcher = AchievementWatcher(cfg, db, _SilentNotifier())  # type: ignore[arg-type]
    watcher.start(initial_scan=True, notify_initial=False)
    app = create_app(db, watcher=watcher, config=cfg, notifier=_SilentNotifier())  # type: ignore[arg-type]

    writer_errors: list[Exception] = []
    stop_writers = threading.Event()

    def background_file_mutator() -> None:
        try:
            for idx in range(1, 31):
                if stop_writers.is_set():
                    break
                payload = {
                    f"GB_{i}": {"earned": True, "earned_time": 1770000000 + i}
                    for i in range(idx + 1)
                }
                gb_file.write_text(json.dumps(payload), encoding="utf-8")

                ini_lines = [
                    f"[RUNE_{i}]\nAchieved=1\nCurProgress=0\nMaxProgress=0\nUnlockTime={1770000000 + i}\n"
                    for i in range(idx + 1)
                ]
                rune_file.write_text("\n".join(ini_lines), encoding="utf-8")
                time.sleep(0.015)
        except Exception as exc:
            writer_errors.append(exc)

    def direct_db_writer() -> None:
        try:
            for idx in range(30):
                if stop_writers.is_set():
                    break
                db.rename_game("1888930", f"Stress Game {idx}")
                time.sleep(0.01)
        except Exception as exc:
            writer_errors.append(exc)

    async def burst_requests() -> list[int]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            tasks = []
            for i in range(150):
                mod = i % 5
                if mod == 0:
                    tasks.append(client.get("/api/stats"))
                elif mod == 1:
                    tasks.append(client.get("/api/games"))
                elif mod == 2:
                    tasks.append(client.get("/api/achievements", params={"status": "all"}))
                elif mod == 3:
                    tasks.append(client.patch("/api/games/1245620", json={"name": f"Elden {i}"}))
                else:
                    tasks.append(client.post("/api/scan"))
            responses = await asyncio.gather(*tasks)
            return [resp.status_code for resp in responses]

    t1 = threading.Thread(target=background_file_mutator, daemon=True)
    t2 = threading.Thread(target=direct_db_writer, daemon=True)
    t1.start()
    t2.start()

    try:
        statuses = asyncio.run(burst_requests())
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        # Allow final debounced watcher pass to settle.
        time.sleep(0.25)
        watcher.scan_all(emit_unlocks=False)
    finally:
        stop_writers.set()
        watcher.stop()

    assert writer_errors == []
    assert len(statuses) == 150
    assert all(code == 200 for code in statuses)

    final_stats = db.get_stats()
    assert final_stats["unlocked_achievements"] == 62
    assert final_stats["total_games"] == 2
