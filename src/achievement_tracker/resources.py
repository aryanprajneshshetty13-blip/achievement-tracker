"""Runtime resource and default path resolution for source and PyInstaller builds."""

from __future__ import annotations

import sys
from pathlib import Path


def get_package_dir() -> Path:
    """Return package root containing templates/, static/, and assets/."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "achievement_tracker"
        if bundled.is_dir():
            return bundled
    return Path(__file__).resolve().parent


def get_default_db_path() -> Path:
    """Return default tracker.db location (next to executable when frozen)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "tracker.db"
    return Path("tracker.db")


def get_default_config_path() -> Path:
    """Return default optional config.json location."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "config.json"
    return Path("config.json")


def get_default_covers_dir(db_path: Path | None = None) -> Path:
    """Return writable cover image cache directory (static/covers in source, beside DB when frozen)."""
    if getattr(sys, "frozen", False):
        base = db_path.resolve(strict=False).parent if db_path else get_default_db_path().parent
        return base / "covers"
    return get_package_dir() / "static" / "covers"


def get_default_icons_dir(db_path: Path | None = None) -> Path:
    """Return writable achievement icon cache directory (static/icons in source, beside DB when frozen)."""
    if getattr(sys, "frozen", False):
        base = db_path.resolve(strict=False).parent if db_path else get_default_db_path().parent
        return base / "icons"
    return get_package_dir() / "static" / "icons"


def get_default_profile_dir(db_path: Path | None = None) -> Path:
    """Return writable custom profile media directory (static/profile in source, beside DB when frozen)."""
    if getattr(sys, "frozen", False):
        base = db_path.resolve(strict=False).parent if db_path else get_default_db_path().parent
        return base / "profile"
    return get_package_dir() / "static" / "profile"
