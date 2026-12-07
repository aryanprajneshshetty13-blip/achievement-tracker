"""Configuration discovery, validation, and loading for watched save paths."""

from __future__ import annotations

import ipaddress
import json
import math
import os
from dataclasses import dataclass, field
from pathlib import Path

from .models import WatchTarget
from .resources import (
    get_default_config_path,
    get_default_covers_dir,
    get_default_db_path,
    get_default_icons_dir,
    get_default_profile_dir,
)

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def validate_localhost_bind(host: str) -> str:
    """Ensure the HTTP server only ever binds to a loopback interface (never 0.0.0.0)."""
    cleaned = host.strip()
    if not cleaned:
        return "127.0.0.1"

    lowered = cleaned.lower()
    if lowered in LOOPBACK_HOSTS:
        return "127.0.0.1" if lowered == "localhost" else lowered

    try:
        ip_obj = ipaddress.ip_address(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"Refusing non-loopback host {host!r}; dashboard is restricted to localhost (127.0.0.1)."
        ) from exc

    if not ip_obj.is_loopback or ip_obj.is_unspecified:
        raise ValueError(
            f"Refusing non-loopback host {host!r}; dashboard is restricted to localhost (127.0.0.1)."
        )
    return str(ip_obj)


def _env_path(var_name: str, fallback: Path) -> Path:
    value = os.environ.get(var_name, "").strip()
    return Path(value) if value else fallback


def default_watch_targets() -> list[WatchTarget]:
    """Return standard Windows save roots for Goldberg, GSE, CODEX, RUNE, and STEAMRIP."""
    appdata = _env_path("APPDATA", Path.home() / "AppData" / "Roaming")
    public_root = _env_path("PUBLIC", Path(r"C:\Users\Public"))
    program_data = _env_path("PROGRAMDATA", Path(r"C:\ProgramData"))

    candidates: list[tuple[str, Path]] = [
        ("Goldberg", appdata / "Goldberg SteamEmu Saves"),
        ("GSE", appdata / "GSE Saves"),
        ("CODEX", public_root / "Documents" / "Steam" / "CODEX"),
        ("CODEX", appdata / "Steam" / "CODEX"),
        ("CODEX", program_data / "Steam" / "CODEX"),
        ("RUNE", public_root / "Documents" / "Steam" / "RUNE"),
        ("RUNE", appdata / "Steam" / "RUNE"),
        ("RUNE", program_data / "Steam" / "RUNE"),
        ("STEAMRIP", program_data / "Steam" / "STEAMRIP"),
    ]
    return [
        WatchTarget(emulator=emu, path=path, exists=path.is_dir())
        for emu, path in candidates
    ]


def _deduplicate_targets(targets: list[WatchTarget]) -> list[WatchTarget]:
    seen: set[str] = set()
    unique: list[WatchTarget] = []
    for target in targets:
        resolved = target.path.expanduser().resolve(strict=False)
        key = str(resolved).lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(
            WatchTarget(
                emulator=target.emulator,
                path=resolved,
                exists=resolved.is_dir(),
            )
        )
    return unique


def _parse_watch_spec(spec: str) -> WatchTarget:
    """Parse an env/CLI watch entry formatted as '[Emulator=]C:\\path'."""
    if "=" in spec:
        emu, raw_path = spec.split("=", 1)
        emulator = emu.strip() or "Custom"
        path = Path(raw_path.strip())
    else:
        emulator = "Custom"
        path = Path(spec.strip())
    return WatchTarget(emulator=emulator, path=path, exists=path.is_dir())


def _parse_config_int(raw_val: Any, name: str, *, min_val: int, max_val: int) -> int:
    if isinstance(raw_val, bool):
        raise ValueError(f"Configuration '{name}' must be an integer, not boolean.")
    try:
        if isinstance(raw_val, float) and not math.isfinite(raw_val):
            raise ValueError(f"Configuration '{name}' must be finite.")
        val = int(raw_val)
    except (OverflowError, TypeError, ValueError) as exc:
        raise ValueError(f"Configuration '{name}' must be an integer: {exc}") from exc
    return max(min_val, min(max_val, val))


def _parse_config_float(raw_val: Any, name: str, *, min_val: float, max_val: float = 3600.0) -> float:
    if isinstance(raw_val, bool):
        raise ValueError(f"Configuration '{name}' must be a number, not boolean.")
    try:
        val = float(raw_val)
    except (OverflowError, TypeError, ValueError) as exc:
        raise ValueError(f"Configuration '{name}' must be a number: {exc}") from exc
    if not math.isfinite(val):
        raise ValueError(f"Configuration '{name}' must be finite.")
    return max(min_val, min(max_val, val))


@dataclass(slots=True)
class TrackerConfig:
    """Runtime settings for the watcher, notifier, database, and web dashboard."""

    db_path: Path = field(default_factory=get_default_db_path)
    watch_targets: list[WatchTarget] = field(default_factory=default_watch_targets)
    host: str = "127.0.0.1"
    port: int = 8765
    toast_enabled: bool = True
    toast_app_id: str = "Achievement Tracker"
    debounce_seconds: float = 0.25
    rescan_interval_seconds: float = 15.0
    covers_dir: Path | None = None
    icons_dir: Path | None = None
    profile_dir: Path | None = None
    config_file_path: Path | None = None
    auto_fetch_metadata: bool = True
    metadata_timeout_seconds: float = 3.0
    metadata_delay_seconds: float = 1.5
    metadata_backoff_seconds: float = 2.0
    steam_api_key: str = ""
    steam_api_key_source: str = "none"
    share_port: int = 8766
    require_login: bool = False

    @classmethod
    def load(
        cls,
        config_file: Path | None = None,
        db_path: Path | None = None,
        extra_watch_specs: list[str] | None = None,
        host: str | None = None,
        port: int | None = None,
        toast_enabled: bool | None = None,
    ) -> TrackerConfig:
        """Build configuration from defaults, optional config.json, env vars, and CLI args."""
        cfg = cls()
        targets = list(default_watch_targets())

        resolved_cfg_file = config_file
        if resolved_cfg_file is None:
            candidate = get_default_config_path()
            cfg.config_file_path = candidate.expanduser().resolve(strict=False)
            if candidate.is_file():
                resolved_cfg_file = candidate
        else:
            cfg.config_file_path = resolved_cfg_file.expanduser().resolve(strict=False)

        if resolved_cfg_file is not None and resolved_cfg_file.is_file():
            try:
                raw = json.loads(resolved_cfg_file.read_text(encoding="utf-8-sig"))
            except (OSError, RecursionError, TypeError, ValueError) as exc:
                raise ValueError(f"Invalid configuration file {resolved_cfg_file}: {exc}") from exc
            if raw is not None and not isinstance(raw, dict):
                raise ValueError(f"Configuration file {resolved_cfg_file} must contain a JSON object.")
            if isinstance(raw, dict):
                if raw.get("db_path"):
                    cfg.db_path = Path(str(raw["db_path"]))
                if raw.get("host"):
                    cfg.host = validate_localhost_bind(str(raw["host"]))
                if raw.get("port") is not None:
                    cfg.port = _parse_config_int(raw["port"], "port", min_val=1, max_val=65535)
                if raw.get("toast_enabled") is not None:
                    cfg.toast_enabled = bool(raw["toast_enabled"])
                if raw.get("toast_app_id"):
                    cfg.toast_app_id = str(raw["toast_app_id"])
                if raw.get("debounce_seconds") is not None:
                    cfg.debounce_seconds = _parse_config_float(raw["debounce_seconds"], "debounce_seconds", min_val=0.05)
                if raw.get("auto_fetch_metadata") is not None:
                    cfg.auto_fetch_metadata = bool(raw["auto_fetch_metadata"])
                if raw.get("metadata_delay_seconds") is not None:
                    cfg.metadata_delay_seconds = _parse_config_float(raw["metadata_delay_seconds"], "metadata_delay_seconds", min_val=0.0)
                if raw.get("covers_dir"):
                    cfg.covers_dir = Path(str(raw["covers_dir"]))
                if raw.get("icons_dir"):
                    cfg.icons_dir = Path(str(raw["icons_dir"]))
                if raw.get("profile_dir"):
                    cfg.profile_dir = Path(str(raw["profile_dir"]))
                if raw.get("share_port") is not None:
                    cfg.share_port = _parse_config_int(raw["share_port"], "share_port", min_val=1024, max_val=65535)
                if raw.get("require_login") is not None:
                    cfg.require_login = bool(raw["require_login"])
                if raw.get("steam_api_key"):
                    cfg.steam_api_key = str(raw["steam_api_key"]).strip()
                    if cfg.steam_api_key:
                        cfg.steam_api_key_source = "config.json"

                if isinstance(raw.get("watch_dirs"), list):
                    targets = [
                        WatchTarget(
                            emulator=str(item.get("emulator", "Custom")),
                            path=Path(str(item["path"])),
                        )
                        for item in raw["watch_dirs"]
                        if isinstance(item, dict) and item.get("path")
                    ]
                if isinstance(raw.get("extra_watch_dirs"), list):
                    for item in raw["extra_watch_dirs"]:
                        if isinstance(item, dict) and item.get("path"):
                            targets.append(
                                WatchTarget(
                                    emulator=str(item.get("emulator", "Custom")),
                                    path=Path(str(item["path"])),
                                )
                            )

        env_db = os.environ.get("TRACKER_DB_PATH", "").strip()
        if env_db:
            cfg.db_path = Path(env_db)
        env_host = os.environ.get("TRACKER_HOST", "").strip()
        if env_host:
            cfg.host = validate_localhost_bind(env_host)
        env_port = os.environ.get("TRACKER_PORT", "").strip()
        if env_port:
            cfg.port = _parse_config_int(env_port, "TRACKER_PORT", min_val=1, max_val=65535)
        env_toast = os.environ.get("TRACKER_TOAST_ENABLED", "").strip().lower()
        if env_toast in {"0", "false", "no", "off"}:
            cfg.toast_enabled = False
        elif env_toast in {"1", "true", "yes", "on"}:
            cfg.toast_enabled = True

        env_req_login = os.environ.get("TRACKER_REQUIRE_LOGIN", "").strip().lower()
        if env_req_login in {"1", "true", "yes", "on"}:
            cfg.require_login = True
        elif env_req_login in {"0", "false", "no", "off"}:
            cfg.require_login = False

        env_watch = os.environ.get("TRACKER_WATCH_DIRS", "").strip()
        if env_watch:
            for part in env_watch.split(";"):
                if part.strip():
                    targets.append(_parse_watch_spec(part))

        env_steam_key = os.environ.get("STEAM_API_KEY", "").strip()
        if env_steam_key:
            cfg.steam_api_key = env_steam_key
            cfg.steam_api_key_source = "env"

        if extra_watch_specs:
            for spec in extra_watch_specs:
                if spec.strip():
                    targets.append(_parse_watch_spec(spec))

        if db_path is not None:
            cfg.db_path = db_path
        if host is not None:
            cfg.host = validate_localhost_bind(host)
        if port is not None:
            cfg.port = port
        if toast_enabled is not None:
            cfg.toast_enabled = toast_enabled

        cfg.host = validate_localhost_bind(cfg.host)
        cfg.db_path = cfg.db_path.expanduser().resolve(strict=False)
        if cfg.covers_dir is None:
            cfg.covers_dir = get_default_covers_dir(cfg.db_path)
        else:
            cfg.covers_dir = cfg.covers_dir.expanduser().resolve(strict=False)
        if cfg.icons_dir is None:
            cfg.icons_dir = get_default_icons_dir(cfg.db_path)
        else:
            cfg.icons_dir = cfg.icons_dir.expanduser().resolve(strict=False)
        if cfg.profile_dir is None:
            cfg.profile_dir = get_default_profile_dir(cfg.db_path)
        else:
            cfg.profile_dir = cfg.profile_dir.expanduser().resolve(strict=False)
        cfg.watch_targets = _deduplicate_targets(targets)
        return cfg

    def save_steam_api_key(self, api_key: str) -> str:
        """Persist or clear optional STEAM_API_KEY in local config.json (never bundled in .exe)."""
        cleaned = api_key.strip()
        target_cfg = self.config_file_path or get_default_config_path().resolve(strict=False)

        data: dict = {}
        if target_cfg.is_file():
            try:
                loaded = json.loads(target_cfg.read_text(encoding="utf-8-sig"))
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, ValueError):
                data = {}

        if cleaned:
            data["steam_api_key"] = cleaned
        else:
            data.pop("steam_api_key", None)

        target_cfg.parent.mkdir(parents=True, exist_ok=True)
        target_cfg.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

        env_key = os.environ.get("STEAM_API_KEY", "").strip()
        if env_key and not cleaned:
            # Explicit clear removes config.json key; env var remains if set in OS.
            self.steam_api_key = env_key
            self.steam_api_key_source = "env"
        elif cleaned:
            self.steam_api_key = cleaned
            self.steam_api_key_source = "config.json"
        else:
            self.steam_api_key = ""
            self.steam_api_key_source = "none"
        return self.steam_api_key_source

    def refresh_target_existence(self) -> list[WatchTarget]:
        """Re-check which configured watch directories currently exist on disk."""
        self.watch_targets = [
            WatchTarget(emulator=t.emulator, path=t.path, exists=t.path.is_dir())
            for t in self.watch_targets
        ]
        return self.watch_targets
