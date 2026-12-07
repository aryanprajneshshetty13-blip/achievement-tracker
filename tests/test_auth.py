"""Tests for email/password authentication, scrypt vault storage, sessions, CSRF, rate limits, and animated login page."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from achievement_tracker.auth import hash_password, validate_email, validate_password_policy, verify_password
from achievement_tracker.config import TrackerConfig
from achievement_tracker.db import TrackerDB
from achievement_tracker.models import ParsedAchievement
from achievement_tracker.web import create_app


def _make_auth_app(tmp_path: Path, *, require_login: bool = False) -> tuple[TrackerDB, TrackerConfig]:
    db_path = tmp_path / "tracker.db"
    db = TrackerDB(db_path)
    db.sync_achievements(
        app_id="1245620",
        emulator="RUNE",
        source_file="RUNE/1245620/achievements.ini",
        parsed=[ParsedAchievement("1245620", "ACH_FIRST", "RUNE", True, 1770000100)],
        emit_unlocks=False,
    )
    cfg = TrackerConfig(
        db_path=db_path,
        covers_dir=tmp_path / "covers",
        icons_dir=tmp_path / "icons",
        profile_dir=tmp_path / "profile",
        toast_enabled=False,
        auto_fetch_metadata=False,
        require_login=require_login,
    )
    return db, cfg


def test_email_and_password_policy_validation() -> None:
    assert validate_email("User.Name+dev@Example.COM") == "user.name+dev@example.com"

    for bad_email in (
        "",
        "not-an-email",
        "a@b",
        "user@127.0.0.1",
        "user..dot@example.com",
        ".lead@example.com",
        "trail.@example.com",
        "foo\r\n@example.com",
        "user name@example.com",
        "user@bad_domain.com",
        ("a" * 245) + "@example.com",
    ):
        with pytest.raises(ValueError):
            validate_email(bad_email)

    for bad_pw in ("", "short7", "aaaaaaaa", "        ", "abc\x00def123", "x" * 129):
        with pytest.raises(ValueError):
            validate_password_policy(bad_pw)

    encoded = hash_password("S3cretPass!9")
    assert encoded.startswith("scrypt$")
    assert verify_password("S3cretPass!9", encoded) is True
    assert verify_password("WrongPass!9", encoded) is False
    assert verify_password("S3cretPass!9", "corrupted$hash") is False


def test_login_page_csp_and_animated_assets(tmp_path: Path) -> None:
    db, cfg = _make_auth_app(tmp_path)
    client = TestClient(create_app(db, config=cfg))

    page = client.get("/login")
    assert page.status_code == 200
    csp = page.headers.get("content-security-policy", "")
    assert "script-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "no-store" in page.headers.get("cache-control", "")

    assert 'id="trophy-canvas"' in page.text
    assert 'id="form-signin"' in page.text
    assert 'id="form-signup"' in page.text
    assert 'id="unlock-banner"' in page.text
    assert "Welcome back, champ!" in page.text
    assert "Wanna be friends?" in page.text
    assert "onclick=" not in page.text.lower()
    assert "onerror=" not in page.text.lower()

    assert client.get("/static/login.css").status_code == 200
    assert client.get("/static/login.js").status_code == 200
    assert 'id="btn-continue-guest"' in page.text


def test_optional_account_mode_allows_guest_browsing_and_sharing(tmp_path: Path) -> None:
    db, cfg = _make_auth_app(tmp_path, require_login=False)
    app = create_app(db, config=cfg)
    authed = TestClient(app)
    guest = TestClient(app)

    assert (
        authed.post(
            "/api/auth/register",
            json={
                "email": "aryan@example.com",
                "display_name": "Aryan",
                "password": "StrongPassword!42",
            },
        ).status_code
        == 201
    )

    # Even after an account exists, guest browsing & sharing remain optional when require_login=False.
    st = guest.get("/api/auth/status").json()
    assert st["auth_required"] is False
    assert st["user_count"] == 1
    assert guest.get("/", follow_redirects=False).status_code == 200
    assert guest.get("/api/stats").status_code == 200
    assert guest.post("/api/share/publish", json={"profile": {"display_name": "Guest"}}).status_code == 200
    assert 'id="btn-continue-guest"' in guest.get("/login").text


def test_register_gates_dashboard_and_enforces_http_only_sessions(tmp_path: Path) -> None:
    db, cfg = _make_auth_app(tmp_path, require_login=True)
    app = create_app(db, config=cfg)
    authed = TestClient(app)
    anon = TestClient(app)

    # Before any account exists, vault is open with auth_required=False
    assert anon.get("/api/auth/status").json()["auth_required"] is False
    assert "db_path" in anon.get("/api/health").json()
    assert anon.get("/").status_code == 200

    # First user registers -> HttpOnly cookie minted & vault immediately gates dashboard/APIs
    reg = authed.post(
        "/api/auth/register",
        json={
            "email": "Hunter@Example.com",
            "display_name": "Aryan",
            "password": "StrongPassword!42",
            "remember_me": True,
        },
    )
    assert reg.status_code == 201
    rjson = reg.json()
    assert rjson["authenticated"] is True
    assert rjson["user"]["email"] == "hunter@example.com"
    assert "password_hash" not in rjson["user"]
    set_cookie = reg.headers.get("set-cookie", "")
    assert "at_session=" in set_cookie
    assert "httponly" in set_cookie.lower()
    assert "samesite=lax" in set_cookie.lower()

    # Duplicate canonical email rejected cleanly
    dup = anon.post(
        "/api/auth/register",
        json={
            "email": "hunter@EXAMPLE.com",
            "display_name": "Clone",
            "password": "AnotherPassword!42",
        },
    )
    assert dup.status_code == 409

    # Unauthenticated client is gated cleanly
    redir = anon.get("/", follow_redirects=False)
    assert redir.status_code == 303
    assert redir.headers["location"] == "/login"

    for protected in ("/api/stats", "/api/games", "/api/achievements", "/api/auth/me", "/api/docs"):
        assert anon.get(protected).status_code == 401
    assert anon.put("/api/profile", json={"display_name": "Hacker"}).status_code == 401

    health = anon.get("/api/health").json()
    assert health["status"] == "ok"
    assert health["auth_required"] is True
    assert "db_path" not in health

    # Forged / tampered cookie rejected cleanly
    anon.cookies.set("at_session", "forgedtokenvalue1234." + ("a" * 64))
    assert anon.get("/api/stats").status_code == 401
    anon.cookies.clear()

    # Authenticated session accesses dashboard & profile cleanly
    assert authed.get("/", follow_redirects=False).status_code == 200
    assert authed.get("/api/stats").status_code == 200
    assert authed.get("/api/auth/me").json()["user"]["email"] == "hunter@example.com"

    # Logout revokes session server-side even if cookie value is replayed
    saved_cookie = authed.cookies.get("at_session")
    out = authed.post("/api/auth/logout")
    assert out.status_code == 200
    assert out.json()["logged_out"] is True
    assert authed.get("/api/stats").status_code == 401

    replay = TestClient(app)
    replay.cookies.set("at_session", saved_cookie or "")
    assert replay.get("/api/stats").status_code == 401


def test_login_generic_errors_rate_limit_and_csrf_origin(tmp_path: Path) -> None:
    db, cfg = _make_auth_app(tmp_path)
    app = create_app(db, config=cfg)
    client = TestClient(app)

    assert (
        client.post(
            "/api/auth/register",
            json={"email": "player@example.com", "display_name": "Player", "password": "MyPassword!99"},
        ).status_code
        == 201
    )
    client.post("/api/auth/logout")

    # Cross-origin browser request blocked cleanly
    csrf = client.post(
        "/api/auth/login",
        json={"email": "player@example.com", "password": "MyPassword!99"},
        headers={"Origin": "https://evil.attacker"},
    )
    assert csrf.status_code == 403

    csrf_fetch_site = client.post(
        "/api/auth/login",
        json={"email": "player@example.com", "password": "MyPassword!99"},
        headers={"Sec-Fetch-Site": "cross-site"},
    )
    assert csrf_fetch_site.status_code == 403

    # Identical generic error for unknown user vs wrong password, triggering rate limit on brute force
    r_missing = client.post(
        "/api/auth/login", json={"email": "nobody@example.com", "password": "BadPassword!"}
    )
    assert r_missing.status_code == 401
    assert r_missing.json()["detail"] == "Invalid email or password."

    for _ in range(6):
        r_wrong = client.post(
            "/api/auth/login", json={"email": "player@example.com", "password": "WrongPassword!"}
        )
        assert r_wrong.status_code == 401
        assert r_wrong.json()["detail"] == "Invalid email or password."

    r_limited = client.post(
        "/api/auth/login", json={"email": "player@example.com", "password": "MyPassword!99"}
    )
    assert r_limited.status_code == 429
    assert int(r_limited.headers["retry-after"]) >= 1


def test_share_link_ownership_and_public_spectator_access(tmp_path: Path) -> None:
    db, cfg = _make_auth_app(tmp_path, require_login=True)
    app = create_app(db, config=cfg)
    client_a = TestClient(app)
    client_b = TestClient(app)
    spectator = TestClient(app)

    assert (
        client_a.post(
            "/api/auth/register",
            json={"email": "alice@example.com", "display_name": "Alice", "password": "AlicePass!99"},
        ).status_code
        == 201
    )
    pub = client_a.post(
        "/api/share/publish",
        json={"profile": {"display_name": "AliceShowcase"}},
    )
    assert pub.status_code == 200
    token_a = pub.json()["share"]["token"]
    secret_a = pub.json()["manage_secret"]

    # Spectator can view shared watch link & export by valid token without logging in
    assert spectator.get(f"/watch/{token_a}").status_code == 200
    assert spectator.get(f"/api/watch/{token_a}").status_code == 200
    assert spectator.get("/api/share/export.html", params={"share_id": token_a}).status_code == 200
    assert spectator.get("/api/share/export.html").status_code == 401
    assert spectator.get("/watch/invalid-token").status_code == 403

    # User B cannot hijack or rotate Alice's share even if secret_a leaked
    assert (
        client_b.post(
            "/api/auth/register",
            json={"email": "bob@example.com", "display_name": "Bob", "password": "BobPass!99"},
        ).status_code
        == 201
    )
    hijack = client_b.post(
        "/api/share/publish",
        json={
            "share_id": token_a,
            "manage_secret": secret_a,
            "profile": {"display_name": "Hijacked"},
        },
    )
    assert hijack.status_code == 403

    rot_hijack = client_b.post(
        "/api/share/rotate",
        json={"share_id": token_a, "manage_secret": secret_a},
    )
    assert rot_hijack.status_code == 403
