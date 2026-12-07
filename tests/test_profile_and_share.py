"""Tests for customizable player profiles, UI code sanitization, showcase exports, and LAN watch mode."""

from __future__ import annotations

import io
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from achievement_tracker.config import TrackerConfig
from achievement_tracker.db import TrackerDB
from achievement_tracker.models import ParsedAchievement
from achievement_tracker.profile import sanitize_custom_css, sanitize_custom_html
from achievement_tracker.web import create_app


def _make_png_bytes(color: tuple[int, int, int] = (240, 180, 60), size: tuple[int, int] = (64, 64)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", size, color=color)
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_seeded_app(tmp_path: Path) -> tuple[TestClient, TrackerDB, Path]:
    db_path = tmp_path / "tracker.db"
    covers_dir = tmp_path / "covers"
    icons_dir = tmp_path / "icons"
    profile_dir = tmp_path / "profile"
    covers_dir.mkdir(parents=True, exist_ok=True)
    icons_dir.mkdir(parents=True, exist_ok=True)
    profile_dir.mkdir(parents=True, exist_ok=True)

    (covers_dir / "1245620.jpg").write_bytes(_make_png_bytes((20, 40, 90), (120, 60)))

    db = TrackerDB(db_path)
    db.sync_achievements(
        app_id="1245620",
        emulator="RUNE",
        source_file=r"C:\Users\SecretUser\Documents\RUNE\1245620\achievements.ini",
        parsed=[
            ParsedAchievement("1245620", "ACH_FIRST", "RUNE", True, 1770000100),
            ParsedAchievement("1245620", "ACH_SECOND", "RUNE", False, 0, cur_progress=2, max_progress=5),
        ],
        emit_unlocks=False,
    )
    db.rename_game("1245620", "Elden Ring")
    with db._write_lock, db._connect() as conn:  # noqa: SLF001 - seed local cover asset
        conn.execute(
            "UPDATE games SET cover_path = '/static/covers/1245620.jpg' WHERE app_id = '1245620'"
        )

    cfg = TrackerConfig(
        db_path=db_path,
        covers_dir=covers_dir,
        icons_dir=icons_dir,
        profile_dir=profile_dir,
        toast_enabled=False,
        auto_fetch_metadata=False,
    )
    app = create_app(db, config=cfg)
    return TestClient(app), db, profile_dir


def test_profile_customization_and_validation(tmp_path: Path) -> None:
    client, _, _ = _make_seeded_app(tmp_path)

    initial = client.get("/api/profile")
    assert initial.status_code == 200
    body = initial.json()
    assert body["profile"]["display_name"] == "Player One"
    assert len(body["profile"]["share_token"]) >= 12

    updated = client.put(
        "/api/profile",
        json={
            "display_name": "Aryan",
            "handle": "#ASHEN",
            "title": "Trophy Lord",
            "bio": "100% completion hunter.",
            "status_text": "Playing Elden Ring",
            "avatar_preset": "knight",
            "background_preset": "cyber",
            "avatar_frame": "neon",
            "background_mode": "contain",
            "background_blur": 99,
            "background_dim": 45,
            "card_opacity": 92,
            "accent_color": "#22D3EE",
            "pinned_app_ids": ["1245620"],
        },
    )
    assert updated.status_code == 200
    prof = updated.json()["profile"]
    assert prof["display_name"] == "Aryan"
    assert prof["handle"] == "#ASHEN"
    assert prof["avatar_frame"] == "neon"
    assert prof["background_blur"] == 20
    assert prof["accent_color"] == "#22d3ee"
    assert prof["pinned_app_ids"] == ["1245620"]
    assert updated.json()["pinned_games"][0]["display_name"] == "Elden Ring"

    assert client.put("/api/profile", json={"accent_color": "red"}).status_code == 400
    assert client.put("/api/profile", json={"avatar_frame": "hacked"}).status_code == 400
    assert client.put("/api/profile", json={"pinned_app_ids": ["../secret"]}).status_code == 400


def test_avatar_and_background_upload_and_cleanup(tmp_path: Path) -> None:
    client, _, profile_dir = _make_seeded_app(tmp_path)

    avatar_resp = client.post(
        "/api/profile/media/avatar",
        files={"file": ("avatar.png", _make_png_bytes((255, 80, 80), (128, 128)), "image/png")},
    )
    assert avatar_resp.status_code == 200
    avatar_url = avatar_resp.json()["url"]
    assert avatar_url.startswith("/static/profile/avatar_")
    assert client.get(avatar_url).status_code == 200

    # Replace avatar -> old file is cleaned up cleanly.
    avatar_resp_2 = client.post(
        "/api/profile/media/avatar",
        files={"file": ("avatar2.png", _make_png_bytes((40, 220, 120), (128, 128)), "image/png")},
    )
    assert avatar_resp_2.status_code == 200
    avatar_url_2 = avatar_resp_2.json()["url"]
    assert avatar_url_2 != avatar_url
    assert len(list(profile_dir.glob("avatar_*"))) == 1

    # Background upload
    bg_resp = client.post(
        "/api/profile/media/background",
        files={"file": ("bg.png", _make_png_bytes((15, 25, 45), (320, 180)), "image/png")},
    )
    assert bg_resp.status_code == 200
    bg_url = bg_resp.json()["url"]
    assert bg_url.startswith("/static/profile/background_")
    assert client.get(bg_url).status_code == 200

    # Invalid file or kind blocked cleanly.
    bad_img = client.post(
        "/api/profile/media/avatar",
        files={"file": ("evil.png", b"<script>alert(1)</script>", "image/png")},
    )
    assert bad_img.status_code == 400
    assert client.post(
        "/api/profile/media/other",
        files={"file": ("a.png", _make_png_bytes(), "image/png")},
    ).status_code == 400

    # Clear avatar removes disk asset & profile field.
    cleared = client.delete("/api/profile/media/avatar")
    assert cleared.status_code == 200
    assert cleared.json()["profile"]["avatar_path"] == ""
    assert list(profile_dir.glob("avatar_*")) == []


def test_custom_ui_code_sanitization_and_template_tokens(tmp_path: Path) -> None:
    client, _, _ = _make_seeded_app(tmp_path)

    dirty_css = r"""
    @import url("https://evil.example/a.css");
    @/**/import url("https://evil.example/split.css");
    \75rl("https://evil.example/hex.png");
    .profile-hero { border-color: #22d3ee; background: linear-gradient(135deg, #111, #222); }
    .evil { width: e/*x*/xpression(alert(1)); background: url(javascript:alert(1)); }
    </style><script>alert(2)</script>
    """
    clean_css = sanitize_custom_css(dirty_css)
    assert "@import" not in clean_css.lower()
    assert "url(" not in clean_css.lower()
    assert "expression(" not in clean_css.lower()
    assert "javascript:" not in clean_css.lower()
    assert "</style>" not in clean_css.lower()
    assert ".profile-hero { border-color: #22d3ee; background: linear-gradient(135deg, #111, #222); }" in clean_css

    dirty_html = """
    <div id="watch-root" class="custom-card" onclick="evil()">
      <strong>{{player_name}}</strong> unlocked {{unlocked_count}} of {{total_achievements}} ({{completion_pct}}%) in {{latest_game}}
    </div>
    <script>fetch("https://evil.example")</script>
    <svg onload="alert(1)"><circle cx="5" cy="5" r="5"/></svg>
    <iframe src="https://evil.example"></iframe>
    <img src="https://evil.example/pixel.png" onerror="alert(1)" alt="tracker">
    <img src="/static/profile/a.webp" onerror="alert(1)" alt="avatar">
    <a href="javascript:alert(2)">Bad</a>
    """
    clean_html = sanitize_custom_html(dirty_html)
    assert "watch-root" not in clean_html.lower()
    assert "onclick" not in clean_html.lower()
    assert "<script" not in clean_html.lower()
    assert "<svg" not in clean_html.lower()
    assert "<iframe" not in clean_html.lower()
    assert "pixel.png" not in clean_html.lower()
    assert "onerror" not in clean_html.lower()
    assert "javascript:" not in clean_html.lower()
    assert 'src="/static/profile/a.webp"' in clean_html

    client.put("/api/profile", json={"display_name": "<Blaze>"})
    preview = client.post(
        "/api/profile/preview",
        json={"custom_css": dirty_css, "custom_html": dirty_html, "profile": {"display_name": "<Blaze>"}},
    )
    assert preview.status_code == 200
    rendered = preview.json()["rendered_html"]
    assert "&lt;Blaze&gt;" in rendered
    assert "unlocked 1 of 2 (50.0%) in Elden Ring" in rendered
    assert "<script" not in rendered.lower()


def test_client_side_isolation_suggestions_and_scoped_watch_shares(tmp_path: Path) -> None:
    import base64

    client, _, profile_dir = _make_seeded_app(tmp_path)

    # 1. Server defaults start cleanly with Normal Default UI & expose curated UI suggestions.
    defaults = client.get("/api/profile/defaults").json()
    assert defaults["profile"]["display_name"] == "Player One"
    assert defaults["profile"]["custom_css"] == ""
    assert defaults["profile"]["custom_html"] == ""
    assert defaults["profile"]["avatar_path"] == ""
    assert len(defaults["ui_suggestions"]) >= 5

    # 2. Client-side media sanitize returns clean data URI without writing shared server files.
    san_av = client.post(
        "/api/profile/media/sanitize/avatar",
        files={"file": ("av.png", _make_png_bytes((220, 70, 90), (128, 128)), "image/png")},
    )
    assert san_av.status_code == 200
    avatar_uri = san_av.json()["data_uri"]
    assert avatar_uri.startswith("data:image/webp;base64,")
    assert list(profile_dir.glob("avatar_*")) == []

    # 3. Client A publishes its own scoped watch share; other clients still see clean defaults.
    pub_a = client.post(
        "/api/share/publish",
        json={
            "profile": {
                "display_name": "ClientAlpha",
                "custom_css": ".profile-hero { border-color: #22d3ee; } @import url('https://evil.example/x.css');",
                "custom_html": "<div class='hud' onclick='evil()'>{{player_name}} · {{unlocked_count}}</div><script>alert(1)</script>",
                "avatar_data": avatar_uri,
            }
        },
    )
    assert pub_a.status_code == 200
    share_a = pub_a.json()["share"]["token"]
    secret_a = pub_a.json()["manage_secret"]

    # Defaults endpoint remains 100% untouched for Client B!
    defaults_after = client.get("/api/profile/defaults").json()
    assert defaults_after["profile"]["display_name"] == "Player One"
    assert defaults_after["profile"]["custom_css"] == ""
    assert defaults_after["profile"]["avatar_path"] == ""

    # Wrong manage_secret cannot overwrite Client A's watch share.
    tamper = client.post(
        "/api/share/publish",
        json={"share_id": share_a, "manage_secret": "wrong-secret", "profile": {"display_name": "Hacked"}},
    )
    assert tamper.status_code == 403

    # Watch page serves strict CSP headers blocking inline script execution & untrusted hooks.
    watch_a_html = client.get(f"/watch/{share_a}")
    assert watch_a_html.status_code == 200
    assert "script-src 'self'" in watch_a_html.headers.get("content-security-policy", "")
    assert watch_a_html.headers.get("x-content-type-options") == "nosniff"

    watch_a_data = client.get(f"/api/watch/{share_a}").json()
    assert watch_a_data["profile"]["display_name"] == "ClientAlpha"
    assert watch_a_data["profile"]["avatar_path"].startswith(f"/static/profile/share_{share_a}_avatar_")
    assert "@import" not in watch_a_data["custom_ui"]["css"].lower()
    assert "onclick" not in watch_a_data["custom_ui"]["rendered_html"].lower()
    assert "<script" not in watch_a_data["custom_ui"]["rendered_html"].lower()

    # 4. Client A exports portable sandboxed HTML with CSP hash & embedded base64 avatar.
    export_post = client.post(
        "/api/share/export.html",
        json={
            "profile": {
                "display_name": "ClientAlpha",
                "custom_css": ".profile-hero { border-color: #22d3ee; } background: url(https://evil.example/t.png);",
                "custom_html": "<div class='hud' onmouseover='evil()'>{{player_name}}</div>",
                "avatar_data": avatar_uri,
            }
        },
    )
    assert export_post.status_code == 200
    assert "Content-Security-Policy" in export_post.text
    assert "script-src 'sha256-" in export_post.text
    assert "onmouseover" not in export_post.text
    assert "evil.example/t.png" not in export_post.text
    assert avatar_uri in export_post.text

    # 5. Rotate revokes old share_id and removes scoped media files.
    rot = client.post(
        "/api/share/rotate",
        json={"share_id": share_a, "manage_secret": secret_a, "profile": {"display_name": "ClientAlpha"}},
    )
    assert rot.status_code == 200
    share_a_new = rot.json()["share"]["token"]
    assert share_a_new != share_a
    assert client.get(f"/watch/{share_a}").status_code == 403
    assert client.get(f"/watch/{share_a_new}").status_code == 200


def test_share_export_html_and_spectator_watch_mode(tmp_path: Path) -> None:
    client, _, _ = _make_seeded_app(tmp_path)

    client.post(
        "/api/profile/media/avatar",
        files={"file": ("av.png", _make_png_bytes((250, 200, 90)), "image/png")},
    )
    saved = client.put(
        "/api/profile",
        json={
            "display_name": "SpectatorHost",
            "custom_css": ".profile-hero { border-color: #38bdf8; }",
            "custom_html": "<div class='hud'>{{player_name}} · {{unlocked_count}}</div>",
            "ui_code_enabled": True,
            "apply_ui_to_dashboard": True,
            "apply_ui_to_watch": True,
        },
    )
    token = saved.json()["profile"]["share_token"]

    # Standalone HTML download embeds base64 avatar/cover & strips Windows file paths.
    export_resp = client.get("/api/share/export.html")
    assert export_resp.status_code == 200
    assert "attachment;" in export_resp.headers.get("content-disposition", "")
    assert "SpectatorHost" in export_resp.text
    assert "data:image/" in export_resp.text
    assert ".profile-hero { border-color: #38bdf8; }" in export_resp.text
    assert r"C:\Users\SecretUser" not in export_resp.text

    # Watch page & API require valid token and strip sensitive local paths / tokens.
    assert client.get("/watch/wrong-token").status_code == 403
    assert client.get("/api/watch/wrong-token").status_code == 403

    watch_page = client.get(f"/watch/{token}")
    assert watch_page.status_code == 200
    assert "Live Player Showcase" in watch_page.text

    watch_data = client.get(f"/api/watch/{token}", params={"status": "all"})
    assert watch_data.status_code == 200
    wjson = watch_data.json()
    assert "share_token" not in wjson["profile"]
    assert "source_file" not in wjson["achievements"]["items"][0]
    assert "last_source_file" not in wjson["games"][0]
    assert wjson["custom_ui"]["enabled"] is True
    assert "<div class=\"hud\">SpectatorHost · 1</div>" in wjson["custom_ui"]["rendered_html"]

    # SSE spectator route responds cleanly when watcher is None.
    sse = client.get(f"/api/watch/{token}/events")
    assert sse.status_code == 200
    assert '"spectator": true' in sse.text

    # Rotate token revokes old watch URL.
    rotated = client.post("/api/profile/share-token/rotate")
    assert rotated.status_code == 200
    new_token = rotated.json()["share"]["token"]
    assert new_token != token
    assert client.get(f"/watch/{token}").status_code == 403
    assert client.get(f"/watch/{new_token}").status_code == 200

    # Opt-in Live LAN Watch server starts read-only spectator routes & stops cleanly.
    live_on = client.post("/api/share/live", json={"enabled": True})
    assert live_on.status_code == 200
    share_state = live_on.json()["share"]
    assert share_state["running"] is True
    try:
        lan_port = share_state["port"]
        # Read-only watch route works via loopback to the spectator listener; /api/settings is NOT exposed.
        spec_page = httpx.get(f"http://127.0.0.1:{lan_port}/watch/{new_token}", timeout=3.0)
        assert spec_page.status_code == 200
        spec_settings = httpx.get(f"http://127.0.0.1:{lan_port}/api/settings", timeout=3.0)
        assert spec_settings.status_code == 404
    finally:
        live_off = client.post("/api/share/live", json={"enabled": False})
        assert live_off.status_code == 200
        assert live_off.json()["share"]["running"] is False

    # Reset cleanly clears custom code & uploaded media.
    reset_resp = client.post("/api/profile/reset?clear_media=true")
    assert reset_resp.status_code == 200
    assert reset_resp.json()["profile"]["display_name"] == "Player One"
    assert reset_resp.json()["profile"]["custom_css"] == ""
    assert reset_resp.json()["profile"]["avatar_path"] == ""


def test_unlock_chimes_spoilers_rarity_and_csp_watch_export(tmp_path: Path) -> None:
    from achievement_tracker.models import SchemaEntry
    from achievement_tracker.profile import UNLOCK_CHIME_PRESETS, validate_profile_updates

    client, db, _ = _make_seeded_app(tmp_path)
    db.import_schema(
        "1245620",
        [
            SchemaEntry("ACH_FIRST", "First Blood", "Clear first trial", hidden=True),
            SchemaEntry("ACH_SECOND", "Second Trial", "Collect 5 seals", hidden=False),
        ],
    )
    db.save_game_rarity("1245620", {"ach_first": 1.8, "ACH_SECOND": 42.0})

    defaults = client.get("/api/profile/defaults").json()
    assert defaults["profile"]["unlock_chime"] == "gold_fanfare"
    assert defaults["profile"]["hide_spoilers_for_viewers"] is True
    assert defaults["options"]["unlock_chimes"] == list(UNLOCK_CHIME_PRESETS)

    clean = validate_profile_updates({"unlock_chime": "hollow_bell", "hide_spoilers_for_viewers": False})
    assert clean["unlock_chime"] == "hollow_bell"
    assert clean["hide_spoilers_for_viewers"] is False
    with pytest.raises(ValueError):
        validate_profile_updates({"unlock_chime": "evil_payload"})

    pub = client.post(
        "/api/share/publish",
        json={
            "profile": {
                "display_name": "ChimeHost",
                "unlock_chime": "crystal",
                "hide_spoilers_for_viewers": True,
            }
        },
    )
    assert pub.status_code == 200
    token = pub.json()["share"]["token"]

    watch_data = client.get(f"/api/watch/{token}", params={"status": "all", "sort": "rarest"}).json()
    assert watch_data["profile"]["unlock_chime"] == "crystal"
    assert watch_data["profile"]["hide_spoilers_for_viewers"] is True
    items = watch_data["achievements"]["items"]
    assert [i["achievement_id"] for i in items] == ["ACH_FIRST", "ACH_SECOND"]
    assert items[0]["hidden"] is True
    assert items[0]["rarity_tier"] == "ultra_rare"
    assert watch_data["stats"]["hidden_achievements"] == 1
    assert watch_data["stats"]["ultra_rare_unlocked"] == 1

    watch_html = client.get(f"/watch/{token}").text
    assert "watch-spoiler-toggle" in watch_html
    assert "watch-sound-toggle" in watch_html
    assert '<option value="rarest">Rarest First</option>' in watch_html
    assert "onclick=" not in watch_html.lower()
    assert "onerror=" not in watch_html.lower()

    export_resp = client.post(
        "/api/share/export.html",
        json={
            "profile": {
                "display_name": "ChimeHost",
                "unlock_chime": "crystal",
                "hide_spoilers_for_viewers": True,
            }
        },
    )
    assert export_resp.status_code == 200
    exp_text = export_resp.text
    assert "script-src 'sha256-" in exp_text
    assert "exp-spoiler-toggle" in exp_text
    assert "spoiler-blurred" in exp_text
    assert "Rarest First" in exp_text

