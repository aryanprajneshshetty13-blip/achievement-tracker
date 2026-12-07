"""Tests for Windows system tray icon, windowed stdio safety, and no-args defaults."""

from __future__ import annotations

import socket
import sys
import threading
import time
from pathlib import Path

import httpx

from achievement_tracker import cli
from achievement_tracker.db import TrackerDB
from achievement_tracker.tray import TrayController, load_tray_image
from achievement_tracker.web import create_app


class _FakeTrayIcon:
    def __init__(self, *, name, icon, title, menu, on_run=None) -> None:
        self.name = name
        self.icon = icon
        self.title = title
        self.menu = menu
        self.visible = False
        self.stopped = False
        self._on_run = on_run

    def run(self, setup=None) -> None:
        if setup is not None:
            setup(self)
        if self._on_run is not None:
            self._on_run(self)

    def stop(self) -> None:
        self.stopped = True


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_tray_controller_menu_open_and_quit() -> None:
    image = load_tray_image()
    assert image.size == (64, 64)

    opened: list[str] = []
    quit_called = False
    ready_called = False
    holder: dict[str, _FakeTrayIcon] = {}

    def _on_quit() -> None:
        nonlocal quit_called
        quit_called = True

    def _factory(**kwargs):
        fake = _FakeTrayIcon(**kwargs)
        holder["icon"] = fake
        return fake

    tray = TrayController(
        "http://127.0.0.1:8765",
        on_quit=_on_quit,
        open_browser=opened.append,
        icon_factory=_factory,
    )

    def _on_ready() -> None:
        nonlocal ready_called
        ready_called = True

    tray.run(on_ready=_on_ready)
    fake_icon = holder["icon"]
    assert fake_icon.visible is True
    assert ready_called is True

    labels = [item.text for item in fake_icon.menu.items]
    assert labels == ["Open Dashboard", "Quit"]

    tray.open_dashboard()
    assert opened == ["http://127.0.0.1:8765"]

    tray.quit()
    assert quit_called is True
    assert fake_icon.stopped is True
    assert fake_icon.visible is False


def test_should_auto_open_browser_rules() -> None:
    parser = cli._build_parser()

    args_default = parser.parse_args([])
    assert cli.should_auto_open_browser(args_default, [], is_frozen=True) is True
    assert cli.should_auto_open_browser(args_default, [], is_frozen=False) is False

    args_no_open = parser.parse_args(["--no-open"])
    assert cli.should_auto_open_browser(args_no_open, ["--no-open"], is_frozen=True) is False

    args_open = parser.parse_args(["--open"])
    assert cli.should_auto_open_browser(args_open, ["--open"], is_frozen=False) is True

    args_scan = parser.parse_args(["scan"])
    assert cli.should_auto_open_browser(args_scan, ["scan"], is_frozen=True) is False


def test_ensure_windowed_stdio_handles_none_streams(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(cli, "_WINDOWED_LOG_STREAM", None)
    monkeypatch.setattr(cli, "get_default_db_path", lambda: tmp_path / "tracker.db")

    cli._ensure_windowed_stdio()
    assert sys.stdout is not None
    assert sys.stderr is not None
    print("windowed log smoke line")
    sys.stdout.flush()

    assert (tmp_path / "achievement-tracker.log").is_file()
    if cli._WINDOWED_LOG_STREAM is not None:
        cli._WINDOWED_LOG_STREAM.close()
        cli._WINDOWED_LOG_STREAM = None


def test_server_with_tray_starts_serves_and_detects_existing_instance(
    tmp_path: Path, monkeypatch
) -> None:
    port = _free_port()
    db = TrackerDB(tmp_path / "tracker.db")
    app = create_app(db)

    opened_urls: list[str] = []
    second_launch_urls: list[str] = []
    health_ok = {"ok": False}

    def _simulate_tray_lifetime(tray_self: TrayController, on_ready=None) -> None:
        if on_ready is not None:
            on_ready()
        resp = httpx.get(f"http://127.0.0.1:{port}/api/health", timeout=2.0)
        health_ok["ok"] = resp.status_code == 200 and resp.json()["status"] == "ok"

        # Second invocation while already running opens browser cleanly and returns 0.
        rc = cli._run_server_with_tray(
            app,
            "127.0.0.1",
            port,
            open_browser=True,
            use_tray=False,
            browser_opener=second_launch_urls.append,
        )
        assert rc == 0
        tray_self._on_quit()

    monkeypatch.setattr(TrayController, "run", _simulate_tray_lifetime)

    rc = cli._run_server_with_tray(
        app,
        "127.0.0.1",
        port,
        open_browser=True,
        use_tray=True,
        browser_opener=opened_urls.append,
    )
    assert rc == 0
    assert health_ok["ok"] is True
    assert opened_urls == [f"http://127.0.0.1:{port}"]
    assert second_launch_urls == [f"http://127.0.0.1:{port}"]
