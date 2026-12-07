"""Tests for admin vs player role isolation, Shift+Tab social chat, call signaling, and music UI."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from achievement_tracker.config import TrackerConfig
from achievement_tracker.db import TrackerDB
from achievement_tracker.web import create_app


def _make_social_app(tmp_path: Path) -> TestClient:
    db = TrackerDB(tmp_path / "tracker.db")
    cfg = TrackerConfig(
        db_path=db.db_path,
        covers_dir=tmp_path / "covers",
        icons_dir=tmp_path / "icons",
        profile_dir=tmp_path / "profile",
        toast_enabled=False,
        auto_fetch_metadata=False,
    )
    return TestClient(create_app(db, config=cfg))


def test_admin_vs_player_role_isolation(tmp_path: Path) -> None:
    db = TrackerDB(tmp_path / "tracker.db")
    cfg = TrackerConfig(db_path=db.db_path, toast_enabled=False, auto_fetch_metadata=False)
    app = create_app(db, config=cfg)

    admin_c = TestClient(app)
    player_c = TestClient(app)

    r1 = admin_c.post(
        "/api/auth/register",
        json={"email": "admin@example.com", "display_name": "OwnerAdmin", "password": "AdminPassword!9"},
    )
    assert r1.status_code == 201
    assert r1.json()["user"]["role"] == "admin"

    r2 = player_c.post(
        "/api/auth/register",
        json={"email": "player2@example.com", "display_name": "PlayerTwo", "password": "PlayerPassword!9"},
    )
    assert r2.status_code == 201
    assert r2.json()["user"]["role"] == "player"

    # Admin can access settings, watchers, and scans
    assert admin_c.get("/api/watchers").status_code == 200
    assert admin_c.post("/api/settings", json={"steam_api_key": ""}).status_code == 200
    assert admin_c.post("/api/scan").status_code == 200

    # Non-admin player is blocked cleanly with 403
    assert player_c.get("/api/watchers").status_code == 403
    assert player_c.post("/api/settings", json={"steam_api_key": "ABCD1234"}).status_code == 403
    assert player_c.post("/api/scan").status_code == 403
    assert player_c.post("/api/metadata/sync?force=false").status_code == 403
    assert player_c.post("/api/metadata/rarity?force=false").status_code == 403


def test_chat_sanitization_and_spoof_prevention(tmp_path: Path) -> None:
    client = _make_social_app(tmp_path)
    # Guests cannot read or post chat without an account
    assert client.get("/api/chat/messages?room_id=global").status_code == 401
    assert client.post("/api/chat/messages", json={"room_id": "global", "body": "hi"}).status_code == 401

    client.post(
        "/api/auth/register",
        json={"email": "alice@example.com", "display_name": "AliceReal", "password": "AlicePassword!9"},
    )

    posted = client.post(
        "/api/chat/messages",
        json={"room_id": "global", "body": "Hello\x00 World!", "guest_name": "SpoofedAdmin"},
    )
    assert posted.status_code == 200
    msg = posted.json()["message"]
    assert msg["sender_name"] == "AliceReal"
    assert msg["body"] == "Hello World!"

    assert client.post("/api/chat/messages", json={"room_id": "global", "body": "   "}).status_code == 400
    assert client.post("/api/chat/messages", json={"room_id": "../bad", "body": "hi"}).status_code == 400

    history = client.get("/api/chat/messages?room_id=global").json()
    assert len(history["messages"]) == 1
    assert history["messages"][0]["body"] == "Hello World!"


def test_call_signaling_and_shift_tab_music_ui(tmp_path: Path) -> None:
    client = _make_social_app(tmp_path)

    # Guests cannot send call signals without an account
    assert (
        client.post(
            "/api/call/signal",
            json={"room_id": "global", "kind": "join", "sender_id": "peer_1234"},
        ).status_code
        == 401
    )

    client.post(
        "/api/auth/register",
        json={"email": "caller@example.com", "display_name": "Caller", "password": "CallerPassword!9"},
    )

    assert (
        client.post(
            "/api/call/signal",
            json={"room_id": "global", "kind": "join", "sender_id": "peer_1234"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/call/signal",
            json={"room_id": "global", "kind": "invalid_kind", "sender_id": "peer_1234"},
        ).status_code
        == 400
    )

    html = client.get("/").text
    assert 'id="social-overlay"' in html
    assert 'id="chat-form"' in html
    assert 'id="btn-call-join"' in html
    assert 'id="music-track-select"' in html

    js = client.get("/static/app.js").text
    assert 'e.shiftKey && e.key === "Tab"' in js
