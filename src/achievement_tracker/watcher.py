"""Background filesystem watcher using watchdog for Goldberg/RUNE/CODEX saves."""

from __future__ import annotations

import logging
import queue
import threading
import time
from pathlib import Path
from typing import Callable, Iterable

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from .config import TrackerConfig
from .db import TrackerDB, compute_rarity_tier
from .live_sentinel import LiveSentinel, detect_anti_cheat, discover_hidden_ini_paths
from .metadata import SteamMetadataService, is_valid_steam_app_id
from .models import MetadataSyncSummary, ScanResult, UnlockEvent, WatchTarget
from .notifier import AchievementNotifier
from .parsers import (
    ACHIEVEMENT_FILENAMES,
    IGNORED_DIR_NAMES,
    ParseRetryableError,
    parse_achievement_file,
    resolve_achievement_target,
)

logger = logging.getLogger(__name__)


class _AchievementEventHandler(FileSystemEventHandler):
    """Forwards created, modified, and moved achievement save files to the watcher."""

    def __init__(self, on_candidate: Callable[[Path], None]) -> None:
        super().__init__()
        self._on_candidate = on_candidate

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._on_candidate(Path(event.src_path))

    def on_modified(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._on_candidate(Path(event.src_path))

    def on_moved(self, event: FileSystemEvent) -> None:
        if not event.is_directory and getattr(event, "dest_path", None):
            self._on_candidate(Path(event.dest_path))


class AchievementWatcher:
    """Monitors emulator save directories, syncs tracker.db, and emits Windows toasts."""

    def __init__(
        self,
        config: TrackerConfig,
        db: TrackerDB,
        notifier: AchievementNotifier | None = None,
        metadata_service: SteamMetadataService | None = None,
    ) -> None:
        self.config = config
        self.db = db
        covers_dir = config.covers_dir or (config.db_path.parent / "covers")
        icons_dir = config.icons_dir or (config.db_path.parent / "icons")
        self.notifier = notifier or AchievementNotifier(
            enabled=config.toast_enabled,
            app_id=config.toast_app_id,
            icons_dir=icons_dir,
        )
        self.metadata_service = metadata_service or (
            SteamMetadataService(
                db,
                covers_dir,
                icons_dir=icons_dir,
                steam_api_key=config.steam_api_key,
                timeout_seconds=config.metadata_timeout_seconds,
                delay_seconds=config.metadata_delay_seconds,
                backoff_base_seconds=config.metadata_backoff_seconds,
            )
            if config.auto_fetch_metadata
            else None
        )

        self._observer: Observer | None = None
        self._handler = _AchievementEventHandler(self._schedule_candidate)
        self._watched_roots: set[str] = set()
        self._timers: dict[str, threading.Timer] = {}
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._discovery_thread: threading.Thread | None = None

        self._subscribers: set[queue.Queue[dict]] = set()
        self._sub_lock = threading.Lock()
        self.live_sentinel = LiveSentinel(self._handle_live_sentinel_unlock)
        self.last_scan_summary: dict = {"files": 0, "unlocked": 0, "new_unlocks": 0}

    def _handle_live_sentinel_unlock(self, app_id: str, achievement_id: str) -> None:
        """Persist and broadcast a Tier 2 Frida memory-hook unlock event."""
        event = self.db.record_live_unlock(app_id, achievement_id)
        if event is None:
            return
        self.notifier.notify_unlocks([event])
        self._broadcast_unlocks([event])

    def register_watch_path(self, emulator: str, folder: Path) -> bool:
        """Register a newly discovered save root into config.watch_targets if valid and new."""
        resolved = folder.expanduser().resolve(strict=False)
        if not resolved.is_dir():
            return False
        key = str(resolved).lower()
        for existing in self.config.watch_targets:
            if str(existing.path.expanduser().resolve(strict=False)).lower() == key:
                return False
        self.config.watch_targets.append(
            WatchTarget(emulator=emulator, path=resolved, exists=True)
        )
        return True

    def run_tier1_discovery(self) -> int:
        """Scan tracked games with install_dir for anti-cheat markers and hidden INI save paths."""
        added = 0
        for game in self.db.list_games():
            raw_dir = str(game.get("install_dir") or "").strip()
            if not raw_dir:
                continue
            install_path = Path(raw_dir)
            if not install_path.is_dir():
                continue
            app_id = str(game["app_id"])
            has_ac, ac_name = detect_anti_cheat(install_path)
            self.db.update_game_anti_cheat(app_id, protected=has_ac, anti_cheat_name=ac_name)

            emu = str(game.get("emulator") or "Custom")
            for hidden_dir in discover_hidden_ini_paths(install_path, app_id):
                # If hidden_dir is .../AppID or .../steam_settings, register parent so <parent>/<AppID>/achievements.* resolves.
                candidate_root = (
                    hidden_dir.parent
                    if hidden_dir.name == app_id or hidden_dir.name.lower() == "steam_settings"
                    else hidden_dir
                )
                if self.register_watch_path(emu, candidate_root):
                    added += 1
        return added

    def subscribe(self) -> queue.Queue[dict]:
        """Subscribe to live unlock and scan events for SSE streaming."""
        q: queue.Queue[dict] = queue.Queue(maxsize=64)
        with self._sub_lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict]) -> None:
        with self._sub_lock:
            self._subscribers.discard(q)

    def _publish_event(self, payload: dict) -> None:
        with self._sub_lock:
            subscribers = list(self._subscribers)
        for q in subscribers:
            try:
                q.put_nowait(payload)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(payload)
                except queue.Empty:
                    pass

    def publish_metadata_update(self, summary: MetadataSyncSummary) -> None:
        """Notify SSE clients that game titles or covers were enriched."""
        self._publish_event(
            {
                "type": "metadata_updated",
                "updated": summary.updated,
                "app_ids": summary.updated_app_ids,
            }
        )

    def trigger_metadata_sync_async(
        self, *, app_ids: list[str] | None = None, force: bool = False
    ) -> None:
        """Run optional online Steam metadata lookup in the background without blocking."""
        if self.metadata_service is None:
            return

        service = self.metadata_service

        def _worker() -> None:
            try:
                summary = service.sync_missing_metadata(app_ids=app_ids, force=force)
                rarity_summary = service.sync_rarity_percentages(app_ids=app_ids, force=False)
                if summary.updated > 0 or summary.schemas_updated > 0 or rarity_summary.updated > 0:
                    logger.info(
                        "Enriched %d title(s)/cover(s), %d achievement schema(s), and %d rarity table(s)",
                        summary.updated,
                        summary.schemas_updated,
                        rarity_summary.updated,
                    )
                    combined = MetadataSyncSummary(
                        checked=summary.checked,
                        updated=summary.updated + rarity_summary.updated,
                        schemas_checked=summary.schemas_checked,
                        schemas_updated=summary.schemas_updated,
                        failed_offline=summary.failed_offline,
                        rate_limited=summary.rate_limited or rarity_summary.rate_limited,
                        updated_app_ids=list(
                            dict.fromkeys([*summary.updated_app_ids, *rarity_summary.updated_app_ids])
                        ),
                    )
                    self.publish_metadata_update(combined)
            except Exception as exc:
                logger.debug("Background metadata sync skipped: %s", exc)

        thread = threading.Thread(
            target=_worker, name="steam-metadata-sync", daemon=True
        )
        thread.start()

    def _discover_files_in_target(self, target: WatchTarget) -> list[tuple[Path, str]]:
        """Find candidate achievement files under a watch root without walking savegame blobs."""
        if not target.path.is_dir():
            return []

        found: list[tuple[Path, str]] = []
        try:
            subdirs = list(target.path.iterdir())
        except OSError as exc:
            logger.warning("Cannot list watch folder %s: %s", target.path, exc)
            return []

        for app_dir in subdirs:
            if not app_dir.is_dir():
                continue
            app_id = app_dir.name
            if app_id.lower() in IGNORED_DIR_NAMES:
                continue

            for candidate_dir in (app_dir, app_dir / "stats"):
                if not candidate_dir.is_dir():
                    continue
                for filename in ("achievements.json", "achievements.ini"):
                    candidate = candidate_dir / filename
                    if candidate.is_file():
                        found.append((candidate, app_id))
        return found

    def scan_all(self, *, emit_unlocks: bool = False) -> dict:
        """Scan all existing watch targets and persist achievements into SQLite."""
        self.run_tier1_discovery()
        targets = self.config.refresh_target_existence()
        files_scanned = 0
        total_unlocked = 0
        all_new_unlocks: list[UnlockEvent] = []

        for target in targets:
            if not target.exists:
                continue
            for file_path, app_id in self._discover_files_in_target(target):
                result = self._sync_single_file(
                    file_path,
                    emulator=target.emulator,
                    app_id=app_id,
                    emit_unlocks=emit_unlocks,
                    retries=1,
                )
                if result is not None:
                    files_scanned += 1
                    total_unlocked += result.unlocked_count
                    all_new_unlocks.extend(result.new_unlocks)

        if emit_unlocks and all_new_unlocks:
            self.notifier.notify_unlocks(all_new_unlocks)
            self._broadcast_unlocks(all_new_unlocks)

        summary = {
            "files": files_scanned,
            "unlocked": total_unlocked,
            "new_unlocks": len(all_new_unlocks),
        }
        self.last_scan_summary = summary
        self._publish_event({"type": "scan_complete", **summary})
        return summary

    def _schedule_candidate(self, path: Path) -> None:
        if path.name.lower() not in ACHIEVEMENT_FILENAMES:
            return

        resolved_target = resolve_achievement_target(path, self.config.watch_targets)
        if resolved_target is None:
            return

        emulator, app_id = resolved_target
        norm_key = str(path.expanduser().resolve(strict=False)).lower()

        with self._lock:
            existing = self._timers.pop(norm_key, None)
            if existing is not None:
                existing.cancel()

            timer = threading.Timer(
                self.config.debounce_seconds,
                self._process_debounced,
                args=(norm_key, path, emulator, app_id),
            )
            timer.daemon = True
            self._timers[norm_key] = timer
            timer.start()

    def _process_debounced(
        self, norm_key: str, path: Path, emulator: str, app_id: str
    ) -> None:
        with self._lock:
            self._timers.pop(norm_key, None)

        if not path.is_file():
            return

        result = self._sync_single_file(
            path,
            emulator=emulator,
            app_id=app_id,
            emit_unlocks=True,
            retries=3,
        )
        if result is not None:
            needs_store = app_id in self.db.list_games_needing_metadata(force=False)
            needs_schema = app_id in self.db.list_games_needing_schema(force=False)
            unlocks = result.new_unlocks

            if (
                self.config.auto_fetch_metadata
                and self.metadata_service is not None
                and is_valid_steam_app_id(app_id)
                and (needs_store or needs_schema)
            ):
                if unlocks:
                    # Enrich brand-new games inline before firing the first-unlock toast.
                    try:
                        summary = self.metadata_service.sync_missing_metadata(
                            app_ids=[app_id], force=False
                        )
                        if summary.updated > 0 or summary.schemas_updated > 0:
                            self.publish_metadata_update(summary)
                            unlocks = self._refresh_unlock_events(app_id, unlocks)
                    except Exception as exc:
                        logger.debug("Pre-toast metadata enrich skipped for %s: %s", app_id, exc)
                else:
                    self.trigger_metadata_sync_async(app_ids=[app_id])

            if unlocks:
                logger.info(
                    "Detected %d new achievement unlock(s) in %s (%s)",
                    len(unlocks),
                    app_id,
                    emulator,
                )
                self.notifier.notify_unlocks(unlocks)
                self._broadcast_unlocks(unlocks)

    def _refresh_unlock_events(
        self, app_id: str, unlocks: list[UnlockEvent]
    ) -> list[UnlockEvent]:
        rows = self.db.list_achievements(app_id=app_id, status="all", limit=1000)["items"]
        by_id = {str(r["achievement_id"]): r for r in rows}
        refreshed: list[UnlockEvent] = []
        for ev in unlocks:
            row = by_id.get(ev.achievement_id)
            if row is None:
                refreshed.append(ev)
                continue
            refreshed.append(
                UnlockEvent(
                    app_id=ev.app_id,
                    game_name=str(row.get("display_game_name") or ev.game_name),
                    achievement_id=ev.achievement_id,
                    display_name=str(row.get("display_name") or ev.display_name),
                    description=str(row.get("description") or ev.description),
                    emulator=ev.emulator,
                    unlocked_at=ev.unlocked_at,
                    source_file=ev.source_file,
                    icon_path=str(row.get("icon_path") or ev.icon_path),
                    hidden=bool(row.get("hidden", ev.hidden)),
                    rarity_pct=row.get("rarity_pct", ev.rarity_pct),
                )
            )
        return refreshed

    def _broadcast_unlocks(self, unlocks: Iterable[UnlockEvent]) -> None:
        for ev in unlocks:
            self._publish_event(
                {
                    "type": "unlock",
                    "app_id": ev.app_id,
                    "game_name": ev.game_name,
                    "achievement_id": ev.achievement_id,
                    "display_name": ev.display_name,
                    "description": ev.description,
                    "emulator": ev.emulator,
                    "unlocked_at": ev.unlocked_at,
                    "icon_path": ev.icon_path,
                    "hidden": bool(ev.hidden),
                    "rarity_pct": ev.rarity_pct,
                    "rarity_tier": compute_rarity_tier(ev.rarity_pct),
                }
            )

    def _sync_single_file(
        self,
        path: Path,
        *,
        emulator: str,
        app_id: str,
        emit_unlocks: bool,
        retries: int,
    ) -> ScanResult | None:
        for attempt in range(retries + 1):
            try:
                parsed = parse_achievement_file(path, emulator=emulator, app_id=app_id)
                return self.db.sync_achievements(
                    app_id=app_id,
                    emulator=emulator,
                    source_file=str(path.expanduser().resolve(strict=False)),
                    parsed=parsed,
                    emit_unlocks=emit_unlocks,
                )
            except ParseRetryableError as exc:
                if attempt < retries:
                    time.sleep(0.15 * (2**attempt))
                    continue
                logger.warning("Skipping %s after retries: %s", path, exc)
                return None
            except Exception as exc:
                logger.exception("Unexpected error syncing %s: %s", path, exc)
                return None
        return None

    def _attach_missing_watches(self, *, scan_newly_found: bool) -> list[WatchTarget]:
        attached: list[WatchTarget] = []
        if self._observer is None:
            return attached

        targets = self.config.refresh_target_existence()
        for target in targets:
            key = str(target.path).lower()
            if target.exists and key not in self._watched_roots:
                try:
                    self._observer.schedule(self._handler, str(target.path), recursive=True)
                    self._watched_roots.add(key)
                    attached.append(target)
                    logger.info("Watching %s saves: %s", target.emulator, target.path)
                except OSError as exc:
                    logger.warning("Could not watch %s: %s", target.path, exc)

        if scan_newly_found and attached:
            new_unlocks: list[UnlockEvent] = []
            for target in attached:
                for file_path, app_id in self._discover_files_in_target(target):
                    res = self._sync_single_file(
                        file_path,
                        emulator=target.emulator,
                        app_id=app_id,
                        emit_unlocks=True,
                        retries=2,
                    )
                    if res is not None:
                        new_unlocks.extend(res.new_unlocks)
            if new_unlocks:
                self.notifier.notify_unlocks(new_unlocks)
                self._broadcast_unlocks(new_unlocks)

        return attached

    def _discovery_loop(self) -> None:
        while not self._stop_event.wait(self.config.rescan_interval_seconds):
            self._attach_missing_watches(scan_newly_found=True)

    def start(self, *, initial_scan: bool = True, notify_initial: bool = False) -> None:
        """Run initial sync and start the background watchdog Observer."""
        if self._observer is not None:
            return

        if initial_scan:
            summary = self.scan_all(emit_unlocks=notify_initial)
            logger.info(
                "Initial scan complete: %d files synced, %d unlocked achievements",
                summary["files"],
                summary["unlocked"],
            )

        self._stop_event.clear()
        self._observer = Observer()
        self._attach_missing_watches(scan_newly_found=False)
        self._observer.start()

        self._discovery_thread = threading.Thread(
            target=self._discovery_loop,
            name="watch-target-discovery",
            daemon=True,
        )
        self._discovery_thread.start()

        if self.config.auto_fetch_metadata and self.metadata_service is not None:
            self.trigger_metadata_sync_async()

    def stop(self) -> None:
        """Stop timers, discovery thread, and the watchdog Observer cleanly."""
        self._stop_event.set()
        with self._lock:
            for timer in self._timers.values():
                timer.cancel()
            self._timers.clear()

        if self._observer is not None:
            self._observer.stop()
            self._observer.join(timeout=5.0)
            self._observer = None

        if self._discovery_thread is not None and self._discovery_thread.is_alive():
            self._discovery_thread.join(timeout=2.0)
            self._discovery_thread = None

        self._watched_roots.clear()
        self.live_sentinel.stop_all()

    def watcher_status(self) -> list[dict]:
        """Return configured watch folders and whether they exist and are watched."""
        targets = self.config.refresh_target_existence()
        return [
            {
                "emulator": t.emulator,
                "path": str(t.path),
                "exists": t.exists,
                "watching": str(t.path).lower() in self._watched_roots,
            }
            for t in targets
        ]
