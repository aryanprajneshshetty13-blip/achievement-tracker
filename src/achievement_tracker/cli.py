"""CLI entrypoint for running the watcher, tray app, FastAPI dashboard, or one-shot scans."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Callable

import httpx
import uvicorn

from .config import TrackerConfig, validate_localhost_bind
from .db import TrackerDB
from .notifier import AchievementNotifier
from .resources import get_default_db_path
from .tray import TrayController
from .watcher import AchievementWatcher
from .web import create_app

_WINDOWED_LOG_STREAM = None


def _ensure_windowed_stdio() -> None:
    """Redirect None stdout/stderr in PyInstaller console=False builds to a local log file."""
    global _WINDOWED_LOG_STREAM
    if sys.stdout is not None and sys.stderr is not None:
        return

    if _WINDOWED_LOG_STREAM is None:
        log_path = get_default_db_path().parent / "achievement-tracker.log"
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            _WINDOWED_LOG_STREAM = open(log_path, "a", encoding="utf-8", buffering=1)
        except OSError:
            _WINDOWED_LOG_STREAM = open(os.devnull, "w", encoding="utf-8")

    if sys.stdout is None:
        sys.stdout = _WINDOWED_LOG_STREAM
    if sys.stderr is None:
        sys.stderr = _WINDOWED_LOG_STREAM


def _configure_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        force=True,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="achievement-tracker",
        description="Offline PC game achievement tracker for Goldberg, GSE, RUNE, and CODEX.",
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="run",
        choices=["run", "watch", "web", "scan", "test-toast"],
        help="Mode to run (default: run watcher + FastAPI dashboard + tray icon).",
    )
    parser.add_argument("--config", type=Path, default=None, help="Path to config.json.")
    parser.add_argument("--db", type=Path, default=None, help="SQLite DB path (default: tracker.db).")
    parser.add_argument(
        "--watch-dir",
        action="append",
        default=[],
        help="Extra save folder to watch, optionally prefixed with 'Emulator=Path'.",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Loopback bind address only (default: 127.0.0.1; non-loopback like 0.0.0.0 is rejected).",
    )
    parser.add_argument("--port", type=int, default=None, help="Dashboard port (default: 8765).")
    parser.add_argument("--no-toast", action="store_true", help="Disable Windows toast popups.")
    parser.add_argument(
        "--notify-initial",
        action="store_true",
        help="Trigger toasts for already-unlocked achievements found during initial scan.",
    )
    parser.add_argument(
        "--open",
        dest="open_browser",
        action="store_true",
        help="Open the dashboard on startup (native desktop window by default, or browser with --browser).",
    )
    parser.add_argument(
        "--browser",
        action="store_true",
        help="Open the dashboard in the default web browser instead of the native desktop window.",
    )
    parser.add_argument(
        "--no-open",
        action="store_true",
        help="Do not open a browser window automatically on startup.",
    )
    parser.add_argument(
        "--no-tray",
        action="store_true",
        help="Run without a Windows system tray icon.",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Disable optional online Steam Storefront game title/cover lookup.",
    )
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging.")
    return parser


def should_auto_open_browser(
    args: argparse.Namespace,
    raw_argv: list[str] | None = None,
    *,
    is_frozen: bool | None = None,
) -> bool:
    """Open browser when --open is given, or when frozen .exe is launched with no arguments."""
    if getattr(args, "no_open", False):
        return False
    if getattr(args, "open_browser", False):
        return True
    frozen = getattr(sys, "frozen", False) if is_frozen is None else is_frozen
    effective_argv = sys.argv[1:] if raw_argv is None else raw_argv
    return bool(frozen and args.command == "run" and len(effective_argv) == 0)


def _is_instance_already_running(host: str, port: int) -> bool:
    try:
        resp = httpx.get(f"http://{host}:{port}/api/health", timeout=0.4)
        return resp.status_code == 200 and resp.json().get("status") == "ok"
    except Exception:
        return False


def _run_watcher_only(watcher: AchievementWatcher, notify_initial: bool) -> int:
    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: object) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    watcher.start(initial_scan=True, notify_initial=notify_initial)
    logging.getLogger(__name__).info("Background watcher running. Press Ctrl+C to stop.")
    try:
        while not stop_event.wait(0.5):
            pass
    finally:
        watcher.stop()
    return 0


def _run_desktop_window(
    url: str,
    *,
    tray: TrayController | None = None,
    on_quit: Callable[[], None] | None = None,
) -> bool:
    """Launch a native Windows desktop window via pywebview; returns False if unavailable."""
    try:
        import webview
    except ImportError:
        return False

    quitting = {"flag": False}
    window = webview.create_window(
        "Achievement Tracker",
        url,
        width=1280,
        height=820,
        min_size=(920, 620),
    )

    def _on_closing() -> bool:
        if tray is not None and not quitting["flag"]:
            try:
                window.hide()
                return False
            except Exception:
                return True
        return True

    window.events.closing += _on_closing

    if tray is not None:
        def _show_window(_url: str = "") -> None:
            try:
                window.show()
                window.restore()
            except Exception as exc:
                logging.getLogger(__name__).debug("Window restore failed: %s", exc)

        orig_on_quit = tray._on_quit

        def _quit_from_tray() -> None:
            quitting["flag"] = True
            try:
                window.destroy()
            except Exception as exc:
                logging.getLogger(__name__).debug("Window destroy ignored: %s", exc)
            orig_on_quit()

        tray._open_browser = _show_window
        tray._on_quit = _quit_from_tray
        tray_thread = threading.Thread(target=tray.run, name="tray-icon", daemon=True)
        tray_thread.start()

    try:
        webview.start()
    except Exception as exc:
        logging.getLogger(__name__).warning("Native desktop window failed (%s); falling back to browser.", exc)
        return False
    finally:
        if tray is not None and not quitting["flag"]:
            quitting["flag"] = True
        if on_quit is not None:
            on_quit()
    return True


def _run_server_with_tray(
    app: object,
    host: str,
    port: int,
    *,
    open_browser: bool = False,
    use_desktop_app: bool = False,
    use_tray: bool = True,
    browser_opener: Callable[[str], object] = webbrowser.open,
) -> int:
    safe_host = validate_localhost_bind(host)
    url = f"http://{safe_host}:{port}"

    if _is_instance_already_running(safe_host, port):
        logging.getLogger(__name__).info("Achievement Tracker is already running at %s", url)
        if open_browser:
            if use_desktop_app and _run_desktop_window(url):
                return 0
            browser_opener(url)
        return 0

    stop_event = threading.Event()
    uv_config = uvicorn.Config(
        app,
        host=safe_host,
        port=port,
        log_config=None,
        use_colors=False,
        log_level="info",
    )
    server = uvicorn.Server(uv_config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    server_thread = threading.Thread(
        target=server.run,
        name="uvicorn-dashboard",
        daemon=True,
    )
    server_thread.start()

    deadline = time.monotonic() + 5.0
    while not server.started and server_thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.05)

    if not server_thread.is_alive() and not server.started:
        logging.getLogger(__name__).error("Failed to start local dashboard server at %s", url)
        return 1

    logging.getLogger(__name__).info("Achievement Tracker dashboard running at %s", url)

    def _request_shutdown() -> None:
        stop_event.set()
        server.should_exit = True

    tray: TrayController | None = None
    if use_tray:
        tray = TrayController(
            dashboard_url=url,
            on_quit=_request_shutdown,
            open_browser=browser_opener,
        )

    def _handle_signal(_signum: int, _frame: object) -> None:
        _request_shutdown()
        if tray is not None:
            tray.stop()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, _handle_signal)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_signal)

    try:
        if open_browser and use_desktop_app:
            if _run_desktop_window(url, tray=tray, on_quit=_request_shutdown):
                return 0

        if tray is not None:
            try:
                on_ready = (lambda: browser_opener(url)) if open_browser else None
                tray.run(on_ready=on_ready)
                return 0
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "System tray unavailable (%s); continuing without tray icon.", exc
                )

        if open_browser:
            threading.Timer(0.2, browser_opener, args=(url,)).start()

        while not stop_event.wait(0.5):
            if not server_thread.is_alive():
                break
        return 0
    finally:
        _request_shutdown()
        server_thread.join(timeout=3.0)


def main(argv: list[str] | None = None) -> int:
    _ensure_windowed_stdio()
    parser = _build_parser()
    args = parser.parse_args(argv)
    _configure_logging(args.verbose)

    try:
        config = TrackerConfig.load(
            config_file=args.config,
            db_path=args.db,
            extra_watch_specs=args.watch_dir,
            host=args.host,
            port=args.port,
            toast_enabled=False if args.no_toast else None,
        )
    except (OverflowError, TypeError, ValueError) as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    if args.offline:
        config.auto_fetch_metadata = False

    db = TrackerDB(config.db_path)
    notifier = AchievementNotifier(
        enabled=config.toast_enabled,
        app_id=config.toast_app_id,
        icons_dir=config.icons_dir,
    )
    watcher = AchievementWatcher(config, db, notifier)
    auto_open = should_auto_open_browser(args, argv)
    use_desktop_app = auto_open and not getattr(args, "browser", False)
    use_tray = not args.no_tray

    if args.command == "test-toast":
        sent = notifier.send_test_notification()
        print("Test toast sent." if sent else "Test toast failed or disabled.")
        return 0 if sent else 1

    if args.command == "scan":
        summary = watcher.scan_all(emit_unlocks=args.notify_initial)
        if config.auto_fetch_metadata and watcher.metadata_service is not None:
            meta = watcher.metadata_service.sync_missing_metadata(force=False)
            if meta.updated > 0:
                print(f"Enriched {meta.updated} game title(s)/cover(s) from Steam Storefront.")
        stats = db.get_stats()
        print(
            f"Scanned {summary['files']} save file(s) into {config.db_path}: "
            f"{stats['unlocked_achievements']} unlocked / {stats['total_achievements']} total "
            f"across {stats['total_games']} game(s)."
        )
        return 0

    if args.command == "watch":
        return _run_watcher_only(watcher, args.notify_initial)

    if args.command == "web":
        app = create_app(db, watcher=None, config=config, notifier=notifier)
        return _run_server_with_tray(
            app,
            config.host,
            config.port,
            open_browser=auto_open,
            use_desktop_app=use_desktop_app,
            use_tray=use_tray,
        )

    # Default 'run': start background watchdog watcher + FastAPI web dashboard + tray icon.
    watcher.start(initial_scan=True, notify_initial=args.notify_initial)
    app = create_app(db, watcher=watcher, config=config, notifier=notifier)
    try:
        return _run_server_with_tray(
            app,
            config.host,
            config.port,
            open_browser=auto_open,
            use_desktop_app=use_desktop_app,
            use_tray=use_tray,
        )
    finally:
        watcher.stop()


if __name__ == "__main__":
    sys.exit(main())
