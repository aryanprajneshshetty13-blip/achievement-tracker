"""Lightweight Windows system tray icon for controlling the background tracker."""

from __future__ import annotations

import logging
import webbrowser
from pathlib import Path
from typing import Any, Callable

import pystray
from PIL import Image

from .notifier import ensure_trophy_icon

logger = logging.getLogger(__name__)


def load_tray_image(icon_path: Path | None = None) -> Image.Image:
    """Load the bundled golden trophy icon into memory using Pillow."""
    resolved = icon_path or ensure_trophy_icon()
    with Image.open(resolved) as img:
        return img.convert("RGBA")


class TrayController:
    """Manages the Windows system tray icon with 'Open Dashboard' and 'Quit' actions."""

    def __init__(
        self,
        dashboard_url: str,
        on_quit: Callable[[], None],
        *,
        open_browser: Callable[[str], Any] = webbrowser.open,
        icon_factory: Callable[..., Any] = pystray.Icon,
        image_loader: Callable[[], Image.Image] = load_tray_image,
    ) -> None:
        self.dashboard_url = dashboard_url
        self._on_quit = on_quit
        self._open_browser = open_browser
        self._icon_factory = icon_factory
        self._image_loader = image_loader
        self._icon: Any | None = None

    def open_dashboard(self, _icon: Any = None, _item: Any = None) -> None:
        """Open the local FastAPI web dashboard in the default browser."""
        try:
            self._open_browser(self.dashboard_url)
        except Exception as exc:
            logger.warning("Failed to open dashboard URL %s: %s", self.dashboard_url, exc)

    def quit(self, _icon: Any = None, _item: Any = None) -> None:
        """Trigger application shutdown and stop the tray event loop."""
        try:
            self._on_quit()
        finally:
            self.stop()

    def stop(self) -> None:
        """Stop the tray icon if currently running."""
        if self._icon is not None:
            try:
                self._icon.visible = False
                self._icon.stop()
            except Exception as exc:
                logger.debug("Ignoring tray stop error: %s", exc)

    def run(self, on_ready: Callable[[], None] | None = None) -> None:
        """Build and run the blocking pystray icon loop on the calling thread."""
        image = self._image_loader()
        menu = pystray.Menu(
            pystray.MenuItem("Open Dashboard", self.open_dashboard, default=True),
            pystray.MenuItem("Quit", self.quit),
        )
        self._icon = self._icon_factory(
            name="achievement-tracker",
            icon=image,
            title="Offline Achievement Tracker",
            menu=menu,
        )

        def _setup(icon: Any) -> None:
            icon.visible = True
            if on_ready is not None:
                on_ready()

        self._icon.run(setup=_setup)
