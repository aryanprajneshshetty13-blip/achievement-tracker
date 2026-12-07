"""Security tests covering localhost binding, SQL injection, and path traversal."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from achievement_tracker.cli import main as cli_main
from achievement_tracker.config import TrackerConfig, validate_localhost_bind
from achievement_tracker.db import TrackerDB
from achievement_tracker.metadata import SteamMetadataService
from achievement_tracker.models import ParsedAchievement, WatchTarget
from achievement_tracker.parsers import parse_achievement_file, resolve_achievement_target, sanitize_app_id
from achievement_tracker.profile import create_watch_app, install_request_guards
from achievement_tracker.web import create_app


def _make_seeded_client(tmp_path: Path) -> tuple[TestClient, TrackerDB]:
    db = TrackerDB(tmp_path / "tracker.db")
    db.sync_achievements(
        app_id="1245620",
        emulator="RUNE",
        source_file="RUNE/1245620/achievements.ini",
        parsed=[
            ParsedAchievement("1245620", "ACH_50_PCT", "RUNE", True, 1770000000),
            ParsedAchievement("1245620", "ACH_NORMAL", "RUNE", True, 1770000100),
        ],
        emit_unlocks=False,
    )
    cfg = TrackerConfig(db_path=db.db_path, toast_enabled=False)
    app = create_app(db, config=cfg)
    return TestClient(app), db


@pytest.mark.parametrize("bad_host", ["0.0.0.0", "::", "*", "192.168.1.10", "example.com"])
def test_non_loopback_hosts_are_rejected(bad_host: str, tmp_path: Path, monkeypatch) -> None:
    with pytest.raises(ValueError):
        validate_localhost_bind(bad_host)

    with pytest.raises(ValueError):
        TrackerConfig.load(db_path=tmp_path / "t.db", host=bad_host)

    monkeypatch.setenv("TRACKER_HOST", bad_host)
    with pytest.raises(ValueError):
        TrackerConfig.load(db_path=tmp_path / "t.db")
    monkeypatch.delenv("TRACKER_HOST", raising=False)

    cfg_file = tmp_path / "bad_config.json"
    cfg_file.write_text(json.dumps({"host": bad_host}), encoding="utf-8")
    with pytest.raises(ValueError):
        TrackerConfig.load(config_file=cfg_file, db_path=tmp_path / "t.db")

    assert cli_main(["web", "--host", bad_host, "--db", str(tmp_path / "t.db")]) == 2


def test_default_bind_is_strictly_localhost(tmp_path: Path) -> None:
    cfg = TrackerConfig.load(db_path=tmp_path / "t.db")
    assert cfg.host == "127.0.0.1"
    assert validate_localhost_bind("localhost") == "127.0.0.1"
    assert validate_localhost_bind("::1") == "::1"


@pytest.mark.parametrize(
    "malicious_app_id",
    [
        "..\\secret",
        "1245620..345",
        "1245620; DROP TABLE games;--",
        "1245620' OR '1'='1",
        ".hidden",
        "foo bar",
    ],
)
def test_malicious_app_id_rejected_with_400(malicious_app_id: str, tmp_path: Path) -> None:
    client, db = _make_seeded_client(tmp_path)

    r_patch = client.patch(f"/api/games/{malicious_app_id}", json={"name": "Exploit"})
    assert r_patch.status_code == 400

    r_schema = client.post(
        f"/api/games/{malicious_app_id}/schema",
        json={"schema": [{"name": "ACH", "displayName": "Test"}]},
    )
    assert r_schema.status_code == 400

    r_ach = client.get("/api/achievements", params={"app_id": malicious_app_id})
    assert r_ach.status_code == 400

    # Database remains completely intact.
    assert db.get_stats()["total_games"] == 1
    assert db.get_stats()["unlocked_achievements"] == 2


@pytest.mark.parametrize("traversal_id", ["..", "../etc/passwd", "..%2F..%2Fetc"])
def test_dot_segment_traversal_blocked_cleanly(traversal_id: str, tmp_path: Path) -> None:
    client, db = _make_seeded_client(tmp_path)

    # Path routes reject with 400 (handler) or 404 (RFC 3986 router normalization).
    assert client.patch(f"/api/games/{traversal_id}", json={"name": "X"}).status_code in {400, 404}
    assert (
        client.post(
            f"/api/games/{traversal_id}/schema",
            json={"schema": [{"name": "ACH", "displayName": "Test"}]},
        ).status_code
        in {400, 404}
    )
    # Query param passes raw string directly to validator -> strict 400.
    assert client.get("/api/achievements", params={"app_id": traversal_id}).status_code == 400
    assert db.get_stats()["total_games"] == 1


def test_unknown_valid_app_id_returns_404(tmp_path: Path) -> None:
    client, _ = _make_seeded_client(tmp_path)

    r_patch = client.patch("/api/games/99999999", json={"name": "Unknown Game"})
    assert r_patch.status_code == 404

    r_schema = client.post(
        "/api/games/99999999/schema",
        json={"schema": [{"name": "ACH01", "displayName": "Valid"}]},
    )
    assert r_schema.status_code == 404


def test_sql_injection_payloads_and_invalid_params_are_safe(tmp_path: Path) -> None:
    client, db = _make_seeded_client(tmp_path)

    # SQL injection inside rename and schema text is safely parameterized, never executed.
    sqli_name = "Game'; DROP TABLE achievements; --"
    r_rename = client.patch("/api/games/1245620", json={"name": sqli_name})
    assert r_rename.status_code == 200
    assert r_rename.json()["game"]["display_name"] == sqli_name

    r_schema = client.post(
        "/api/games/1245620/schema",
        json={
            "schema": [
                {
                    "name": "ACH_NORMAL",
                    "displayName": "Title'); DELETE FROM games; --",
                    "description": "100% safe",
                }
            ]
        },
    )
    assert r_schema.status_code == 200
    assert db.get_stats()["total_games"] == 1
    assert db.get_stats()["unlocked_achievements"] == 2

    # LIKE wildcard escaping: searching literal '%' matches only ACH_NORMAL ('100% safe'), not ACH_50_PCT.
    r_like = client.get("/api/achievements", params={"q": "%"})
    assert r_like.status_code == 200
    assert r_like.json()["total"] == 1
    assert r_like.json()["items"][0]["achievement_id"] == "ACH_NORMAL"

    r_underscore = client.get("/api/achievements", params={"q": "50_PCT"})
    assert r_underscore.status_code == 200
    assert r_underscore.json()["total"] == 1
    assert r_underscore.json()["items"][0]["achievement_id"] == "ACH_50_PCT"

    # Malformed schema JSON / unsupported status or sort return clean 400.
    assert client.post("/api/games/1245620/schema", json={"raw": "{broken"}).status_code == 400
    assert client.post("/api/games/1245620/schema", json={"raw": "123"}).status_code == 400
    assert client.get("/api/achievements", params={"status": "all;DROP"}).status_code == 400
    assert client.get("/api/achievements", params={"sort": "id DESC; --"}).status_code == 400


def test_path_traversal_on_static_and_watch_targets_blocked(tmp_path: Path) -> None:
    client, _ = _make_seeded_client(tmp_path)

    for probe in ("/static/..%2Fweb.py", "/static/..%5Cdb.py", "/static/%2e%2e/config.py"):
        resp = client.get(probe)
        assert resp.status_code in {400, 404}

    watch_root = tmp_path / "RUNE"
    watch_root.mkdir()
    outside = tmp_path / "outside" / "achievements.ini"
    outside.parent.mkdir()
    outside.write_text("[ACH]\nAchieved=1\n", encoding="utf-8")

    targets = [WatchTarget("RUNE", watch_root, exists=True)]
    assert resolve_achievement_target(watch_root / ".." / "outside" / "achievements.ini", targets) is None
    assert resolve_achievement_target(watch_root / ".hidden" / "achievements.ini", targets) is None


@pytest.mark.parametrize(
    "bad_app_id",
    ["CON", "nul", "AUX", "PRN", "COM1", "LPT9", "CON.txt", "1245620."],
)
def test_windows_reserved_and_trailing_dot_app_ids_rejected(
    bad_app_id: str, tmp_path: Path
) -> None:
    with pytest.raises(ValueError):
        sanitize_app_id(bad_app_id)
    client, _ = _make_seeded_client(tmp_path)
    assert client.get("/api/achievements", params={"app_id": bad_app_id}).status_code == 400


def test_nonfinite_profile_numbers_return_400_across_all_endpoints(tmp_path: Path) -> None:
    client, _ = _make_seeded_client(tmp_path)
    headers = {"content-type": "application/json"}

    for token in (b"Infinity", b"-Infinity", b"1e400", b"NaN", b"true"):
        r_put = client.put(
            "/api/profile",
            content=b'{"background_blur": ' + token + b"}",
            headers=headers,
        )
        assert r_put.status_code == 400

        for path in (
            "/api/profile/preview",
            "/api/share/publish",
            "/api/share/rotate",
            "/api/share/export.html",
        ):
            r_post = client.post(
                path,
                content=b'{"profile": {"background_blur": ' + token + b"}}",
                headers=headers,
            )
            assert r_post.status_code == 400, f"{path} returned {r_post.status_code} for {token!r}"


def test_deeply_nested_json_recursion_returns_400_never_500(tmp_path: Path) -> None:
    client, _ = _make_seeded_client(tmp_path)
    deep = "[" * 60000 + "1" + "]" * 60000

    r_schema = client.post(
        "/api/games/1245620/schema",
        json={"raw": deep},
    )
    assert r_schema.status_code == 400

    r_prof = client.put(
        "/api/profile",
        content=f'{{"x": {deep}}}'.encode("utf-8"),
        headers={"content-type": "application/json"},
    )
    assert r_prof.status_code == 400

    r_pub = client.post(
        "/api/share/publish",
        content=f'{{"profile": {{"display_name": "X"}}, "extra": {deep}}}'.encode("utf-8"),
        headers={"content-type": "application/json"},
    )
    assert r_pub.status_code in {400, 422}


def test_overflow_in_save_file_does_not_drop_achievements(tmp_path: Path) -> None:
    save_file = tmp_path / "achievements.json"
    save_file.write_text(
        json.dumps(
            {
                "ACH_OVERFLOW": {
                    "earned": True,
                    "earned_time": 1e400,
                    "cur_progress": 1e400,
                    "max_progress": None,
                },
                "ACH_VALID": {
                    "earned": True,
                    "earned_time": 1770000100,
                    "cur_progress": 5,
                    "max_progress": 10,
                },
            }
        ),
        encoding="utf-8",
    )
    records = parse_achievement_file(save_file, emulator="Goldberg", app_id="1245620")
    assert len(records) == 2
    by_id = {r.achievement_id: r for r in records}
    assert by_id["ACH_OVERFLOW"].earned is True
    assert by_id["ACH_OVERFLOW"].unlocked_at == 0
    assert by_id["ACH_OVERFLOW"].cur_progress == 0
    assert by_id["ACH_VALID"].unlocked_at == 1770000100


@pytest.mark.parametrize(
    "cfg_content",
    [
        '{"port": []}',
        '{"port": true}',
        '{"debounce_seconds": NaN}',
        '{"share_port": 1e400}',
        "{not valid json",
    ],
)
def test_malformed_config_exits_cleanly_with_code_2(cfg_content: str, tmp_path: Path) -> None:
    cfg_file = tmp_path / "bad.json"
    cfg_file.write_text(cfg_content, encoding="utf-8")
    rc = cli_main(["web", "--config", str(cfg_file), "--db", str(tmp_path / "t.db")])
    assert rc == 2


def test_save_game_rarity_ignores_none_bool_and_nonfinite(tmp_path: Path) -> None:
    _, db = _make_seeded_client(tmp_path)
    changed = db.save_game_rarity(
        "1245620",
        {
            "ACH_NORMAL": None,  # type: ignore[dict-item]
            "ACH_50_PCT": float("inf"),
            "ACH_NAN": float("nan"),
            "ACH_BOOL": True,  # type: ignore[dict-item]
        },
    )
    assert changed == 0


def test_metadata_ssrf_and_redirect_hosts_blocked(tmp_path: Path) -> None:
    fetched: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        fetched.append(str(request.url))
        if request.url.path == "/redir.jpg":
            return httpx.Response(302, headers={"location": "https://127.0.0.1/secret.jpg"})
        return httpx.Response(200, content=b"\xff\xd8\xff\xe0OK")

    db = TrackerDB(tmp_path / "t.db")
    svc = SteamMetadataService(
        db,
        tmp_path / "covers",
        delay_seconds=0.0,
        transport=httpx.MockTransport(handler),
    )
    dest = tmp_path / "covers" / "1245620.jpg"
    with httpx.Client(transport=svc._transport) as client:
        for unsafe in (
            "http://shared.akamai.steamstatic.com/a.jpg",
            "https://127.0.0.1/a.jpg",
            "https://169.254.169.254/latest/meta-data",
            "https://evil.example.com/a.jpg",
            "https://user:pass@shared.akamai.steamstatic.com/a.jpg",
        ):
            assert svc._download_image(client, unsafe, dest, 4096) is False
        assert fetched == []

        # 302 redirect off Steam CDN to loopback must be blocked cleanly.
        assert (
            svc._download_image(
                client, "https://shared.akamai.steamstatic.com/redir.jpg", dest, 4096
            )
            is False
        )
        assert fetched == ["https://shared.akamai.steamstatic.com/redir.jpg"]


def test_global_request_body_size_limit_returns_413(tmp_path: Path) -> None:
    db = TrackerDB(tmp_path / "t.db")
    watch_app = create_watch_app(db, config=TrackerConfig(db_path=db.db_path, toast_enabled=False))
    watch_client = TestClient(watch_app)
    r_big_header = watch_client.get(
        "/api/watch/nope",
        headers={"Content-Length": str(30 * 1024 * 1024)},
    )
    assert r_big_header.status_code == 413

    client, _ = _make_seeded_client(tmp_path)
    install_request_guards(client.app, max_body_bytes=128)  # type: ignore[arg-type]
    r_stream_big = client.put("/api/profile", json={"bio": "A" * 512})
    assert r_stream_big.status_code == 413

