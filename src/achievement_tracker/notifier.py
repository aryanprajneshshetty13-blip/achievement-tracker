"""Windows toast notifications using winotify."""

from __future__ import annotations

import logging
import struct
import sys
import tempfile
import threading
import zlib
from pathlib import Path
from typing import Callable, Sequence

from winotify import Notification, audio

from .models import UnlockEvent
from .resources import get_default_icons_dir, get_package_dir

logger = logging.getLogger(__name__)


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def ensure_trophy_icon(asset_dir: Path | None = None) -> Path:
    """Return bundled trophy PNG icon or generate it locally if absent."""
    target_dir = asset_dir or (get_package_dir() / "assets")
    icon_path = target_dir / "trophy.png"
    if icon_path.is_file() and icon_path.stat().st_size > 0:
        return icon_path
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        target_dir = Path(tempfile.gettempdir())
        icon_path = target_dir / "achievement_tracker_trophy.png"
        if icon_path.is_file() and icon_path.stat().st_size > 0:
            return icon_path

    size = 64
    rows: list[bytes] = []
    cx = size / 2.0
    cy = size / 2.0

    for y in range(size):
        row = bytearray([0])  # PNG filter type 0
        for x in range(size):
            dx = x - cx + 0.5
            dy = y - cy + 0.5
            dist = (dx * dx + dy * dy) ** 0.5

            # Dark slate rounded badge background with gold trophy silhouette.
            if dist > 30.5:
                row.extend((0, 0, 0, 0))
                continue

            # Outer subtle gold ring
            if 28.0 <= dist <= 30.5:
                row.extend((245, 185, 66, 255))
                continue

            # Trophy silhouette coordinates
            in_cup = 15 <= y <= 34 and abs(dx) <= (14 - (y - 15) * 0.32)
            in_stem = 34 < y <= 43 and abs(dx) <= 3.0
            in_base = (43 < y <= 48 and abs(dx) <= 10.5) or (48 < y <= 51 and abs(dx) <= 13.0)
            left_handle = (
                18 <= y <= 29
                and 12.0 <= abs(dx) <= 18.0
                and (abs(dx) >= 15.0 or y in (18, 19, 28, 29))
            )

            if in_cup or in_stem or in_base or left_handle:
                # Subtle highlight on left side of gold trophy
                if dx < -2 and y < 32:
                    row.extend((255, 224, 115, 255))
                else:
                    row.extend((235, 175, 45, 255))
            else:
                row.extend((20, 26, 38, 255))

        rows.append(bytes(row))

    raw_image = b"".join(rows)
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(raw_image, level=9)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )
    icon_path.write_bytes(png_bytes)
    ico_path = target_dir / "trophy.ico"
    if not ico_path.is_file():
        ico_header = struct.pack("<HHH", 0, 1, 1)
        ico_entry = struct.pack("<BBBBHHII", size, size, 0, 0, 1, 32, len(png_bytes), 22)
        ico_path.write_bytes(ico_header + ico_entry + png_bytes)
    return icon_path


def _ensure_toast_app_id(app_id: str, icon_path: Path | None) -> None:
    """Register HKCU AppUserModelId on Windows so Win11 reliably delivers desktop toasts."""
    if sys.platform != "win32":
        return
    if not app_id or "\\" in app_id or "/" in app_id or "\x00" in app_id:
        return
    try:
        import winreg

        reg_path = f"SOFTWARE\\Classes\\AppUserModelId\\{app_id}"
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, reg_path, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, app_id)
            if icon_path and icon_path.is_file():
                winreg.SetValueEx(
                    key,
                    "IconUri",
                    0,
                    winreg.REG_SZ,
                    str(icon_path.resolve(strict=False)),
                )
    except OSError as exc:
        logger.debug("Could not register Windows AppUserModelId %r: %s", app_id, exc)


class AchievementNotifier:
    """Dispatches Windows 10/11 toast notifications for newly unlocked achievements."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        app_id: str = "Achievement Tracker",
        icon_path: Path | None = None,
        icons_dir: Path | None = None,
        toast_factory: Callable[..., Notification] = Notification,
    ) -> None:
        self.enabled = enabled
        self.app_id = app_id
        self.icons_dir = (icons_dir or get_default_icons_dir()).expanduser().resolve(strict=False)
        if icon_path is not None:
            self.icon_path = icon_path
        elif getattr(sys, "frozen", False):
            self.icon_path = ensure_trophy_icon(self.icons_dir.parent)
        else:
            self.icon_path = ensure_trophy_icon()
        self._toast_factory = toast_factory
        self._lock = threading.Lock()
        if enabled and toast_factory is Notification:
            _ensure_toast_app_id(self.app_id, self.icon_path)

    def _resolve_event_icon(self, event_icon_path: str) -> Path | None:
        """Resolve a cached /static/icons/{app_id}/{file} path safely to disk."""
        prefix = "/static/icons/"
        if not event_icon_path.startswith(prefix):
            return None
        rel = event_icon_path[len(prefix) :].lstrip("/")
        if not rel or "\x00" in rel:
            return None
        candidate = (self.icons_dir / rel).resolve(strict=False)
        if not candidate.is_relative_to(self.icons_dir):
            return None
        return candidate if candidate.is_file() and candidate.stat().st_size > 0 else None

    def _show(
        self,
        *,
        title: str,
        message: str,
        duration: str = "short",
        override_icon: Path | None = None,
    ) -> bool:
        if not self.enabled:
            return False
        chosen = override_icon or self.icon_path
        icon_str = str(chosen) if chosen and chosen.is_file() else ""
        with self._lock:
            try:
                toast = self._toast_factory(
                    app_id=self.app_id,
                    title=title,
                    msg=message,
                    duration=duration,
                    icon=icon_str,
                )
                toast.set_audio(audio.Default, loop=False)
                toast.show()
                return True
            except Exception as exc:
                logger.warning("Failed to display Windows toast notification: %s", exc)
                return False

    def notify_unlocks(self, events: Sequence[UnlockEvent]) -> int:
        """Display toast notifications for newly unlocked achievements, summarizing large bursts."""
        if not self.enabled or not events:
            return 0

        sent = 0
        if len(events) <= 3:
            for event in events:
                if self._notify_single(event):
                    sent += 1
            return sent

        for event in events[:2]:
            if self._notify_single(event):
                sent += 1

        remaining = len(events) - 2
        sample_game = events[0].game_name
        summary_msg = f"+{remaining} more achievements unlocked (e.g. {sample_game})"
        if self._show(title="Multiple Achievements Unlocked!", message=summary_msg):
            sent += 1
        return sent

    def _notify_single(self, event: UnlockEvent) -> bool:
        ach_label = event.display_name or event.achievement_id
        if event.description:
            body = f"{event.game_name} [{event.emulator}]\n{ach_label} — {event.description}"
        else:
            body = f"{event.game_name} [{event.emulator}]\n{ach_label}"
        resolved_icon = self._resolve_event_icon(event.icon_path)
        return self._show(
            title="Achievement Unlocked!",
            message=body,
            override_icon=resolved_icon,
        )

    def send_test_notification(self) -> bool:
        """Trigger a sample toast notification to verify Windows toast delivery."""
        return self._show(
            title="Achievement Tracker Active",
            message="Background watcher is monitoring Goldberg, GSE, RUNE, and CODEX saves.",
        )
