"""Tests for optional Steam Storefront metadata lookup, offline caching, and safety."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from achievement_tracker.config import TrackerConfig
from achievement_tracker.db import TrackerDB
from achievement_tracker.metadata import (
    SteamMetadataService,
    _RedactSteamKeyFilter,
    is_valid_steam_app_id,
    parse_steamcommunity_achievements_html,
    safe_cover_dest,
    safe_icon_dest,
)
from achievement_tracker.models import ParsedAchievement, WatchTarget
from achievement_tracker.watcher import AchievementWatcher
from achievement_tracker.web import create_app


def _seed_game(db: TrackerDB, app_id: str) -> None:
    db.sync_achievements(
        app_id=app_id,
        emulator="RUNE",
        source_file=f"RUNE/{app_id}/achievements.ini",
        parsed=[ParsedAchievement(app_id, "ACH01", "RUNE", True, 1770000000)],
        emit_unlocks=False,
    )


def test_steam_metadata_fetches_caches_and_serves_covers(tmp_path: Path) -> None:
    db = TrackerDB(tmp_path / "tracker.db")
    _seed_game(db, "1245620")
    covers_dir = tmp_path / "static" / "covers"
    fake_jpg = b"\xff\xd8\xff\xe0FAKEJPEGDATA"
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.host == "store.steampowered.com":
            return httpx.Response(
                200,
                json={
                    "1245620": {
                        "success": True,
                        "data": {
                            "name": "ELDEN RING",
                            "header_image": "https://shared.akamai.steamstatic.com/steam/1245620/header.jpg?t=1",
                        },
                    }
                },
            )
        if request.url.host == "shared.akamai.steamstatic.com":
            return httpx.Response(200, content=fake_jpg, headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    service = SteamMetadataService(
        db,
        covers_dir,
        delay_seconds=0.0,
        transport=httpx.MockTransport(handler),
    )

    summary = service.sync_missing_metadata()
    assert summary.checked == 1
    assert summary.updated == 1
    assert summary.updated_app_ids == ["1245620"]
    assert (covers_dir / "1245620.jpg").read_bytes() == fake_jpg

    games = db.list_games()
    assert games[0]["display_name"] == "ELDEN RING"
    assert games[0]["cover_path"] == "/static/covers/1245620.jpg"
    assert games[0]["metadata_fetched"] == 1

    # Second run without force uses cached state and makes zero network requests.
    calls.clear()
    summary2 = service.sync_missing_metadata(force=False)
    assert summary2.checked == 0
    assert calls == []

    # Manual rename remains protected even after forced metadata refresh.
    db.rename_game("1245620", "Elden Ring (Seamless)")
    service.sync_missing_metadata(force=True)
    assert db.list_games()[0]["display_name"] == "Elden Ring (Seamless)"


def test_offline_fallback_and_rate_limit_handling(tmp_path: Path) -> None:
    db = TrackerDB(tmp_path / "tracker.db")
    for app_id in ("1245620", "367520", "814380"):
        _seed_game(db, app_id)

    def offline_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Network unreachable", request=request)

    offline_svc = SteamMetadataService(
        db,
        tmp_path / "covers",
        delay_seconds=0.0,
        transport=httpx.MockTransport(offline_handler),
    )
    summary = offline_svc.sync_missing_metadata()
    # Aborts cleanly after 2 consecutive network failures instead of hanging on all items.
    assert summary.checked == 2
    assert summary.updated == 0
    assert summary.failed_offline == 2
    # Still marked metadata_fetched=0 so it retries automatically when online later.
    assert all(g["metadata_fetched"] == 0 for g in db.list_games())
    assert all(g["display_name"].startswith("App ") for g in db.list_games())

    # Rate limit (429) retries with exponential backoff, then stops cleanly if exhausted.
    sleeps: list[float] = []

    def rate_limit_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429)

    rl_svc = SteamMetadataService(
        db,
        tmp_path / "covers",
        delay_seconds=0.0,
        backoff_base_seconds=2.0,
        max_429_retries=2,
        sleep_fn=sleeps.append,
        transport=httpx.MockTransport(rate_limit_handler),
    )
    rl_summary = rl_svc.sync_missing_metadata()
    assert rl_summary.rate_limited is True
    assert rl_summary.checked == 1
    assert rl_summary.updated == 0
    assert sleeps == [2.0, 4.0]
    assert all(g["metadata_fetched"] == 0 for g in db.list_games())


def test_429_exponential_backoff_recovers_and_resumes_sync(tmp_path: Path) -> None:
    db = TrackerDB(tmp_path / "tracker.db")
    _seed_game(db, "1245620")
    _seed_game(db, "367520")
    covers_dir = tmp_path / "covers"

    attempts = {"1245620": 0}
    state = {"allow_367520": False}
    queried_appids: list[str] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "store.steampowered.com":
            appid = request.url.params["appids"]
            queried_appids.append(appid)
            if appid == "1245620":
                attempts["1245620"] += 1
                if attempts["1245620"] <= 2:
                    return httpx.Response(429)
                return httpx.Response(
                    200,
                    json={
                        "1245620": {
                            "success": True,
                            "data": {
                                "name": "ELDEN RING",
                                "header_image": "https://shared.akamai.steamstatic.com/1245620.jpg",
                            },
                        }
                    },
                )
            # Second game stays rate-limited on first pass, recovers on second pass.
            if not state["allow_367520"]:
                return httpx.Response(429)
            return httpx.Response(
                200,
                json={
                    "367520": {
                        "success": True,
                        "data": {
                            "name": "Hollow Knight",
                            "header_image": "https://shared.akamai.steamstatic.com/367520.jpg",
                        },
                    }
                },
            )
        return httpx.Response(200, content=b"\xff\xd8\xff\xe0JPG")

    svc = SteamMetadataService(
        db,
        covers_dir,
        delay_seconds=1.5,
        backoff_base_seconds=2.0,
        max_429_retries=2,
        sleep_fn=sleeps.append,
        transport=httpx.MockTransport(handler),
    )
    assert svc.delay_seconds == 1.5
    assert TrackerConfig().metadata_delay_seconds == 1.5

    # First pass: 1245620 recovers after 2x 429s; 367520 stops on exhausted 429 -> metadata_fetched stays 0.
    first = svc.sync_missing_metadata(force=True)
    assert first.updated == 1
    assert first.rate_limited is True
    assert sleeps == [2.0, 4.0, 1.5, 2.0, 4.0]

    # Second pass (Sync Metadata resume): ONLY 367520 is queried; 1245620 is already cached!
    queried_appids.clear()
    state["allow_367520"] = True
    second = svc.sync_missing_metadata(force=True)
    assert queried_appids == ["367520"]
    assert second.updated == 1
    assert second.rate_limited is False

    by_id = {g["app_id"]: g for g in db.list_games()}
    assert by_id["1245620"]["display_name"] == "ELDEN RING"
    assert by_id["367520"]["display_name"] == "Hollow Knight"


def test_steam_schema_and_icon_mapping_plus_settings_api(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("STEAM_API_KEY", raising=False)
    db = TrackerDB(tmp_path / "tracker.db")
    db.sync_achievements(
        app_id="1245620",
        emulator="RUNE",
        source_file="RUNE/1245620/achievements.ini",
        parsed=[
            ParsedAchievement("1245620", "ACH10", "RUNE", True, 1770000010),
            ParsedAchievement("1245620", "ACH11", "RUNE", True, 1770000020),
            ParsedAchievement("1245620", "ACH20", "RUNE", False, 0),
        ],
        emit_unlocks=False,
    )
    # Mark title/cover already fetched so test exercises schema enrichment independently.
    db.save_game_metadata(
        "1245620",
        name="ELDEN RING",
        cover_path="/static/covers/1245620.jpg",
        metadata_fetched=1,
    )

    covers_dir = tmp_path / "covers"
    icons_dir = tmp_path / "icons"
    cfg_path = tmp_path / "config.json"
    fake_icon_10 = b"\xff\xd8\xff\xe0ICON10"
    fake_icon_11 = b"\xff\xd8\xff\xe0ICON11"
    fake_icon_20 = b"\xff\xd8\xff\xe0ICON20"
    schema_requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.steampowered.com":
            schema_requests.append(dict(request.url.params))
            assert request.url.params["key"] == "TESTKEY1234ABCD"
            return httpx.Response(
                200,
                json={
                    "game": {
                        "gameName": "ELDEN RING",
                        "availableGameStats": {
                            "achievements": [
                                {
                                    "name": "ACH10",
                                    "displayName": "Shardbearer Radahn",
                                    "description": "Defeated Starscourge Radahn",
                                    "hidden": 0,
                                    "icon": "https://shared.akamai.steamstatic.com/icons/ach10.jpg",
                                },
                                {
                                    "name": "ACH11",
                                    "displayName": "Shardbearer Morgott",
                                    "description": "Defeated Morgott the Omen King",
                                    "hidden": 1,
                                    "icon": "https://shared.akamai.steamstatic.com/icons/ach11.jpg",
                                },
                                {
                                    "name": "ACH20",
                                    "displayName": "Elden Ring",
                                    "description": "Obtained all trophies",
                                    "hidden": 0,
                                    "icon": "https://shared.akamai.steamstatic.com/icons/ach20.jpg",
                                },
                            ]
                        },
                    }
                },
            )
        if str(request.url).endswith("ach10.jpg"):
            return httpx.Response(200, content=fake_icon_10)
        if str(request.url).endswith("ach11.jpg"):
            return httpx.Response(200, content=fake_icon_11)
        if str(request.url).endswith("ach20.jpg"):
            return httpx.Response(200, content=fake_icon_20)
        return httpx.Response(404)

    cfg = TrackerConfig(
        db_path=db.db_path,
        covers_dir=covers_dir,
        icons_dir=icons_dir,
        config_file_path=cfg_path,
        toast_enabled=False,
        metadata_delay_seconds=0.0,
    )
    meta_svc = SteamMetadataService(
        db,
        covers_dir,
        icons_dir=icons_dir,
        steam_api_key="",
        delay_seconds=0.0,
        transport=httpx.MockTransport(handler),
    )
    app = create_app(db, config=cfg, metadata_service=meta_svc)
    client = TestClient(app)

    # Without STEAM_API_KEY, GetSchemaForGame is NOT called; community fallback returns 404 here cleanly.
    assert client.get("/api/settings").json()["has_steam_api_key"] is False
    no_key_sync = client.post("/api/metadata/sync?force=true").json()
    assert no_key_sync["schemas_updated"] == 0
    assert schema_requests == []

    # Invalid API key format returns 400.
    assert client.post("/api/settings", json={"steam_api_key": "bad key\n"}).status_code == 400

    # Save STEAM_API_KEY via Settings API -> stored in local config.json and masked on GET.
    save_resp = client.post("/api/settings", json={"steam_api_key": "TESTKEY1234ABCD"})
    assert save_resp.status_code == 200
    assert save_resp.json()["has_steam_api_key"] is True
    assert save_resp.json()["masked_steam_api_key"] == "****ABCD"
    assert save_resp.json()["steam_api_key_source"] == "config.json"
    assert "TESTKEY1234ABCD" not in json.dumps(client.get("/api/settings").json())
    assert json.loads(cfg_path.read_text(encoding="utf-8"))["steam_api_key"] == "TESTKEY1234ABCD"

    # Sync Metadata now fetches GetSchemaForGame and caches icons locally.
    sync_resp = client.post("/api/metadata/sync?force=true")
    assert sync_resp.status_code == 200
    assert sync_resp.json()["schemas_checked"] == 1
    assert sync_resp.json()["schemas_updated"] == 1
    assert len(schema_requests) == 1

    ach_list = client.get(
        "/api/achievements", params={"app_id": "1245620", "status": "all"}
    ).json()["items"]
    by_ach = {item["achievement_id"]: item for item in ach_list}
    assert by_ach["ACH10"]["display_name"] == "Shardbearer Radahn"
    assert by_ach["ACH11"]["display_name"] == "Shardbearer Morgott"
    assert by_ach["ACH11"]["description"] == "Defeated Morgott the Omen King"
    assert by_ach["ACH11"]["icon_path"] == "/static/icons/1245620/ACH11.jpg"
    assert by_ach["ACH20"]["icon_path"] == "/static/icons/1245620/ACH20.jpg"

    # Cached icon is served cleanly via /static/icons/{app_id}/.
    icon_resp = client.get("/static/icons/1245620/ACH11.jpg")
    assert icon_resp.status_code == 200
    assert icon_resp.content == fake_icon_11

    # Clearing saved key removes it from config.json.
    clear_resp = client.post("/api/settings", json={"steam_api_key": ""})
    assert clear_resp.status_code == 200
    assert clear_resp.json()["has_steam_api_key"] is False
    assert "steam_api_key" not in json.loads(cfg_path.read_text(encoding="utf-8"))


def test_icon_path_safety_and_key_redaction_filter(tmp_path: Path) -> None:
    icons_dir = tmp_path / "icons"
    with pytest.raises(ValueError):
        safe_icon_dest(icons_dir, "../1245620", "ACH01")
    with pytest.raises(ValueError):
        safe_icon_dest(icons_dir, "1245620", "ACH\x0001")

    safe = safe_icon_dest(icons_dir, "1245620", "../weird:ach")
    assert safe.is_relative_to(icons_dir.resolve())
    assert safe.parent.name == "1245620"

    filt = _RedactSteamKeyFilter()
    rec = logging.LogRecord(
        "httpx",
        logging.INFO,
        "",
        0,
        "HTTP Request: GET %s",
        ("https://api.steampowered.com/ISteamUserStats/GetSchemaForGame/v2/?key=SECRET999&appid=1245620",),
        None,
    )
    filt.filter(rec)
    formatted = rec.getMessage()
    assert "SECRET999" not in formatted
    assert "key=***" in formatted


def test_keyless_steamcommunity_schema_and_case_insensitive_match(tmp_path: Path) -> None:
    db = TrackerDB(tmp_path / "tracker.db")
    db.sync_achievements(
        app_id="403640",
        emulator="CODEX",
        source_file="CODEX/403640/achievements.ini",
        parsed=[ParsedAchievement("403640", "ach_27", "CODEX", True, 1770000000)],
        emit_unlocks=False,
    )
    db.save_game_metadata(
        "403640",
        name="Dishonored 2",
        cover_path="/static/covers/403640.jpg",
        metadata_fetched=1,
    )

    inner_json = json.dumps(
        {
            "achievements": [
                {
                    "internal_key": 288,
                    "api_name": "ACH_27",
                    "name": "Clockwork Collector",
                    "description": "Obtained numbered plates for Jindosh",
                    "hidden": True,
                    "icon_achieved": "clockwork_27.jpg",
                }
            ]
        }
    )
    ssr_html = f'<script>window.SSR={{renderContext:JSON.parse({json.dumps(inner_json)})}};</script>'
    assert len(parse_steamcommunity_achievements_html(ssr_html)) == 1

    fake_icon = b"\xff\xd8\xff\xe0CLOCKWORK"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "steamcommunity.com":
            return httpx.Response(200, text=ssr_html)
        if request.url.host == "steamcdn-a.akamaihd.net":
            assert request.url.path.endswith("/403640/clockwork_27.jpg")
            return httpx.Response(200, content=fake_icon)
        return httpx.Response(404)

    icons_dir = tmp_path / "icons"
    svc = SteamMetadataService(
        db,
        tmp_path / "covers",
        icons_dir=icons_dir,
        steam_api_key="",
        delay_seconds=0.0,
        transport=httpx.MockTransport(handler),
    )
    summary = svc.sync_missing_metadata(force=True)
    assert summary.schemas_checked == 1
    assert summary.schemas_updated == 1

    # Lowercase CODEX 'ach_27' matched uppercase Steam 'ACH_27' seamlessly.
    items = db.list_achievements(app_id="403640")["items"]
    assert items[0]["display_name"] == "Clockwork Collector"
    assert items[0]["description"] == "Obtained numbered plates for Jindosh"
    assert items[0]["icon_path"] == "/static/icons/403640/ACH_27.jpg"
    assert (icons_dir / "403640" / "ACH_27.jpg").read_bytes() == fake_icon


def test_unknown_appid_and_unsafe_cover_scheme(tmp_path: Path) -> None:
    db = TrackerDB(tmp_path / "tracker.db")
    _seed_game(db, "99999999")
    _seed_game(db, "400")

    def handler(request: httpx.Request) -> httpx.Response:
        appid = request.url.params.get("appids")
        if appid == "99999999":
            return httpx.Response(200, json={"99999999": {"success": False}})
        return httpx.Response(
            200,
            json={
                "400": {
                    "success": True,
                    "data": {
                        "name": "Portal",
                        "header_image": "file:///C:/Windows/win.ini",
                    },
                }
            },
        )

    service = SteamMetadataService(
        db,
        tmp_path / "covers",
        delay_seconds=0.0,
        transport=httpx.MockTransport(handler),
    )
    summary = service.sync_missing_metadata()
    assert summary.checked == 2
    assert summary.updated == 1

    by_id = {g["app_id"]: g for g in db.list_games()}
    assert by_id["99999999"]["display_name"] == "App 99999999"
    assert by_id["99999999"]["metadata_fetched"] == 1
    assert by_id["400"]["display_name"] == "Portal"
    assert by_id["400"]["cover_path"] == ""  # Unsafe file:// URL rejected


@pytest.mark.parametrize(
    "bad_id",
    ["../1245620", "..\\secret", "abc", "1245620/../../x", ".hidden", "123 456", ""],
)
def test_cover_path_safety_rejects_traversal_and_non_numeric(bad_id: str, tmp_path: Path) -> None:
    assert is_valid_steam_app_id(bad_id) is False
    with pytest.raises(ValueError):
        safe_cover_dest(tmp_path / "covers", bad_id)


def test_legacy_db_schema_migrates_cleanly(tmp_path: Path) -> None:
    legacy_db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(legacy_db_path)
    conn.execute(
        """
        CREATE TABLE games (
            app_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            custom_name TEXT NOT NULL DEFAULT '',
            primary_emulator TEXT NOT NULL DEFAULT '',
            last_source_file TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO games (app_id, name, custom_name, primary_emulator, last_source_file, updated_at) "
        "VALUES ('367520', 'App 367520', '', 'CODEX', 'x', '2026-01-01T00:00:00+00:00')"
    )
    conn.commit()
    conn.close()

    db = TrackerDB(legacy_db_path)
    games = db.list_games()
    assert len(games) == 1
    assert games[0]["cover_url"] == ""
    assert games[0]["cover_path"] == ""
    assert games[0]["metadata_fetched"] == 0


def test_web_metadata_sync_endpoint_and_watcher_auto_enrichment(tmp_path: Path) -> None:
    rune_dir = tmp_path / "RUNE"
    (rune_dir / "367520").mkdir(parents=True)
    (rune_dir / "367520" / "achievements.ini").write_text(
        "[VOID]\nAchieved=1\nCurProgress=0\nMaxProgress=0\nUnlockTime=1767555435\n",
        encoding="utf-8",
    )
    covers_dir = tmp_path / "covers"
    fake_jpg = b"\xff\xd8\xff\xe0HOLLOWKNIGHT"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "store.steampowered.com":
            return httpx.Response(
                200,
                json={
                    "367520": {
                        "success": True,
                        "data": {
                            "name": "Hollow Knight",
                            "header_image": "https://shared.akamai.steamstatic.com/367520.jpg",
                        },
                    }
                },
            )
        return httpx.Response(200, content=fake_jpg)

    cfg = TrackerConfig(
        db_path=tmp_path / "tracker.db",
        watch_targets=[WatchTarget("RUNE", rune_dir, exists=True)],
        covers_dir=covers_dir,
        auto_fetch_metadata=True,
        toast_enabled=False,
    )
    db = TrackerDB(cfg.db_path)
    meta_svc = SteamMetadataService(
        db, covers_dir, delay_seconds=0.0, transport=httpx.MockTransport(handler)
    )
    watcher = AchievementWatcher(cfg, db, metadata_service=meta_svc)
    watcher.start(initial_scan=True, notify_initial=False)
    try:
        # Wait briefly for async startup metadata sync thread to finish.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if db.list_games()[0]["display_name"] == "Hollow Knight":
                break
            time.sleep(0.05)

        app = create_app(db, watcher=watcher, config=cfg, metadata_service=meta_svc)
        client = TestClient(app)

        games = client.get("/api/games").json()["games"]
        assert games[0]["display_name"] == "Hollow Knight"
        assert games[0]["cover_path"] == "/static/covers/367520.jpg"

        cover_resp = client.get("/static/covers/367520.jpg")
        assert cover_resp.status_code == 200
        assert cover_resp.content == fake_jpg

        sync_resp = client.post("/api/metadata/sync?force=false")
        assert sync_resp.status_code == 200
        assert sync_resp.json()["checked"] == 0
    finally:
        watcher.stop()


def test_download_image_survives_windows_permission_error(tmp_path: Path, monkeypatch) -> None:
    db = TrackerDB(tmp_path / "tracker.db")
    service = SteamMetadataService(
        db,
        tmp_path / "covers",
        icons_dir=tmp_path / "icons",
        delay_seconds=0.0,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=b"\xff\xd8\xff\xe0OK")),
    )
    dest = tmp_path / "icons" / "1091500" / "Denied.jpg"

    def _raise_perm(*_args, **_kwargs) -> None:
        raise PermissionError("locked by another reader")

    monkeypatch.setattr("achievement_tracker.metadata.os.replace", _raise_perm)
    with httpx.Client(transport=service._transport) as client:
        # When dest does not exist, returns False cleanly instead of crashing metadata sync.
        assert service._download_image(client, "https://shared.akamai.steamstatic.com/a.jpg", dest, 1024) is False

        # When dest was already created by another writer, PermissionError resolves as True.
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"\xff\xd8\xff\xe0EXISTING")
        assert service._download_image(client, "https://shared.akamai.steamstatic.com/a.jpg", dest, 1024) is True


def test_legacy_schema_hidden_backfill_and_rarity_tiers(tmp_path: Path) -> None:
    from achievement_tracker.db import compute_rarity_tier

    db_path = tmp_path / "legacy_hidden.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE games (
            app_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            custom_name TEXT NOT NULL DEFAULT '',
            primary_emulator TEXT NOT NULL DEFAULT '',
            last_source_file TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        );
        CREATE TABLE schema_definitions (
            app_id TEXT NOT NULL,
            achievement_id TEXT NOT NULL,
            display_name TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            hidden INTEGER NOT NULL DEFAULT 0,
            icon_path TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (app_id, achievement_id)
        );
        CREATE TABLE achievements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            app_id TEXT NOT NULL,
            achievement_id TEXT NOT NULL,
            emulator TEXT NOT NULL,
            display_name TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            icon_path TEXT NOT NULL DEFAULT '',
            earned INTEGER NOT NULL DEFAULT 0,
            unlocked_at INTEGER NOT NULL DEFAULT 0,
            cur_progress INTEGER NOT NULL DEFAULT 0,
            max_progress INTEGER NOT NULL DEFAULT 0,
            source_file TEXT NOT NULL,
            first_seen_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (app_id, achievement_id)
        );
        INSERT INTO games(app_id, name, custom_name, primary_emulator, last_source_file, updated_at)
        VALUES ('2379780', 'Blasphemous 2', '', 'RUNE', 'x', '2026-01-01T00:00:00+00:00');
        INSERT INTO schema_definitions(app_id, achievement_id, display_name, description, hidden, icon_path)
        VALUES ('2379780', 'ACH_SECRET', 'Hidden Penitence', 'Secret boss', 1, '');
        INSERT INTO achievements(app_id, achievement_id, emulator, display_name, description, icon_path, earned, unlocked_at, cur_progress, max_progress, source_file, first_seen_at, updated_at)
        VALUES ('2379780', 'ACH_SECRET', 'RUNE', 'Hidden Penitence', 'Secret boss', '', 0, 0, 0, 0, 'x', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        """
    )
    conn.commit()
    conn.close()

    db = TrackerDB(db_path)
    ach = db.list_achievements(app_id="2379780", status="all")
    assert ach["total"] == 1
    assert ach["items"][0]["hidden"] is True
    assert ach["items"][0]["rarity_pct"] is None
    assert ach["items"][0]["rarity_tier"] == "unknown"

    assert compute_rarity_tier(None) == "unknown"
    assert compute_rarity_tier(3.2) == "ultra_rare"
    assert compute_rarity_tier(12.5) == "very_rare"
    assert compute_rarity_tier(24.0) == "rare"
    assert compute_rarity_tier(50.0) == "uncommon"
    assert compute_rarity_tier(82.0) == "common"


def test_global_rarity_sync_keyless_sort_and_offline_429(tmp_path: Path) -> None:
    from achievement_tracker.models import SchemaEntry

    db = TrackerDB(tmp_path / "tracker.db")
    db.sync_achievements(
        app_id="1245620",
        emulator="RUNE",
        source_file="RUNE/1245620/achievements.ini",
        parsed=[
            ParsedAchievement("1245620", "ACH_ULTRA", "RUNE", True, 1770000100),
            ParsedAchievement("1245620", "ACH_RARE_EARNED", "RUNE", True, 1770000075),
            ParsedAchievement("1245620", "ACH_COMMON", "RUNE", True, 1770000050),
        ],
        emit_unlocks=False,
    )
    db.import_schema(
        "1245620",
        [
            SchemaEntry("ACH_ULTRA", "True End", "Finish secret ending", hidden=True),
            SchemaEntry("ACH_LOCKED_RARE", "Secret Relic", "Find relic", hidden=True),
            SchemaEntry("ACH_RARE_EARNED", "Silent Blade", "Win without alerts", hidden=False),
            SchemaEntry("ACH_COMMON", "First Step", "Begin journey", hidden=False),
        ],
    )

    rarity_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        rarity_calls.append(str(request.url))
        if "GetGlobalAchievementPercentagesForApp" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "achievementpercentages": {
                        "achievements": [
                            {"name": "ach_ultra", "percent": "2.4"},
                            {"name": "ACH_LOCKED_RARE", "percent": 9.1},
                            {"name": "ACH_RARE_EARNED", "percent": "22.5"},
                            {"name": "ACH_COMMON", "percent": "78.5"},
                        ]
                    }
                },
            )
        return httpx.Response(404)

    covers_dir = tmp_path / "covers"
    cfg = TrackerConfig(db_path=tmp_path / "tracker.db", covers_dir=covers_dir, auto_fetch_metadata=False, toast_enabled=False)
    meta_svc = SteamMetadataService(db, covers_dir, delay_seconds=0.0, transport=httpx.MockTransport(handler))
    app = create_app(db, config=cfg, metadata_service=meta_svc)
    client = TestClient(app)

    resp = client.post("/api/metadata/rarity?force=true")
    assert resp.status_code == 200
    data = resp.json()
    assert data["checked"] == 1
    assert data["updated"] == 1
    assert data["achievements_updated"] == 4
    assert data["failed_offline"] == 0
    assert data["rate_limited"] is False
    assert len(rarity_calls) == 1

    rarest = client.get("/api/achievements", params={"status": "all", "sort": "rarest"}).json()
    ids = [item["achievement_id"] for item in rarest["items"]]
    assert ids == ["ACH_ULTRA", "ACH_LOCKED_RARE", "ACH_RARE_EARNED", "ACH_COMMON"]
    assert rarest["items"][0]["rarity_tier"] == "ultra_rare"
    assert rarest["items"][0]["hidden"] is True
    assert rarest["items"][1]["rarity_tier"] == "very_rare"
    assert rarest["items"][2]["rarity_tier"] == "rare"
    assert rarest["items"][3]["rarity_tier"] == "common"

    stats = client.get("/api/stats").json()
    assert stats["hidden_achievements"] == 2
    assert stats["ultra_rare_unlocked"] == 1
    assert stats["rare_unlocked"] == 2

    # Offline error leaves existing rarity intact cleanly
    offline_svc = SteamMetadataService(
        db,
        covers_dir,
        delay_seconds=0.0,
        transport=httpx.MockTransport(lambda _r: (_ for _ in ()).throw(httpx.ConnectError("offline"))),
    )
    off_summary = offline_svc.sync_rarity_percentages(app_ids=["1245620"], force=True)
    assert off_summary.failed_offline >= 1
    assert db.list_achievements(status="all", sort="rarest")["items"][0]["rarity_pct"] == pytest.approx(2.4)

    # HTTP 429 aborts cleanly with rate_limited=True
    rl_svc = SteamMetadataService(
        db,
        covers_dir,
        delay_seconds=0.0,
        max_429_retries=0,
        transport=httpx.MockTransport(lambda _r: httpx.Response(429)),
    )
    rl_summary = rl_svc.sync_rarity_percentages(app_ids=["1245620"], force=True)
    assert rl_summary.rate_limited is True

