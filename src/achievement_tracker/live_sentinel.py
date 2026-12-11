"""Two-Tiered Achievement Engine with mandatory Anti-Cheat Safety Shield.

- Anti-Cheat Safety Guard: scans game directories and running processes for known anti-cheat drivers/services.
- Tier 1 (Passive Config Seeker): inspects emulator INI configs and steam_settings/ to uncover hidden achievement files.
- Tier 2 (Opt-In Whitelisted Live Sentinel): attaches Frida strictly to user-whitelisted, anti-cheat-free offline games.
"""

from __future__ import annotations

import configparser
import logging
import os
import threading
from pathlib import Path
from typing import Any, Callable

try:
    import psutil

    PSUTIL_AVAILABLE = True
except ImportError:
    psutil = None  # type: ignore[assignment]
    PSUTIL_AVAILABLE = False

try:
    import frida

    FRIDA_AVAILABLE = True
except ImportError:
    frida = None  # type: ignore[assignment]
    FRIDA_AVAILABLE = False

logger = logging.getLogger(__name__)

# Known anti-cheat file, folder, driver, and process markers
ANTI_CHEAT_SIGNATURES: dict[str, tuple[str, ...]] = {
    "EasyAntiCheat": (
        "easyanticheat",
        "easyanticheat_eos",
        "eac_launcher",
        "easyanticheat.dll",
        "start_protected_game",
    ),
    "BattlEye": ("battleye", "beservice", "bedaisy"),
    "Riot Vanguard": ("vgc", "vgk.sys", "vanguard"),
    "nProtect GameGuard": ("nprotect", "gameguard", "gamemon"),
    "PunkBuster": ("punkbuster", "pnkbstr"),
    "XIGNCODE3": ("xigncode", "xhunter"),
    "Ricochet / FACEIT / Kernel AC": ("ricochet", "faceit", "mhyprot", "anticheat"),
}

EMU_CONFIG_FILENAMES = frozenset({"steam_emu.ini", "rune.ini", "codex.ini", "tenoke.ini"})

# Frida JavaScript payload injected ONLY into safe, whitelisted offline games
FRIDA_HOOK_SCRIPT = """
(function () {
    const dllNames = ["steam_api64.dll", "steam_api.dll"];
    let targetModule = null;

    for (const name of dllNames) {
        targetModule = Process.findModuleByName(name);
        if (targetModule) break;
    }

    if (!targetModule) {
        send({ type: "status", message: "steam_api DLL not loaded yet" });
        return;
    }

    const exports = targetModule.enumerateExports();
    const hooked = [];

    for (const exp of exports) {
        if (
            exp.type === "function" &&
            (exp.name === "SteamAPI_ISteamUserStats_SetAchievement" ||
             exp.name.indexOf("SetAchievement") !== -1)
        ) {
            try {
                Interceptor.attach(exp.address, {
                    onEnter: function (args) {
                        // Flat C API: args[0] = ISteamUserStats*, args[1] = const char* pchName
                        let achName = null;
                        try {
                            achName = args[1].readUtf8String();
                        } catch (_) {
                            try {
                                achName = args[0].readUtf8String();
                            } catch (__) {}
                        }
                        if (achName && achName.length > 0 && achName.length < 128) {
                            send({
                                type: "achievement_unlocked",
                                api_name: achName,
                                export_name: exp.name
                            });
                        }
                    }
                });
                hooked.push(exp.name);
            } catch (err) {
                send({ type: "error", message: "Failed hooking " + exp.name + ": " + err });
            }
        }
    }

    send({ type: "ready", module: targetModule.name, hooked: hooked });
})();
"""


def _match_anti_cheat_marker(name: str) -> str | None:
    lowered = name.strip().lower()
    if not lowered:
        return None
    for ac_name, markers in ANTI_CHEAT_SIGNATURES.items():
        if any(marker in lowered for marker in markers):
            return ac_name
    return None


def detect_anti_cheat(
    game_dir: Path | None, *, check_processes: bool = False
) -> tuple[bool, str | None]:
    """Scan a game directory (top 2 levels) and optionally active processes for anti-cheat markers."""
    if game_dir is not None and game_dir.exists() and game_dir.is_dir():
        try:
            for root, dirs, files in os.walk(game_dir):
                depth = len(Path(root).relative_to(game_dir).parts)
                if depth > 2:
                    dirs[:] = []
                    continue

                for entry in (*dirs, *files):
                    matched = _match_anti_cheat_marker(entry)
                    if matched is not None:
                        return True, matched
        except OSError:
            pass

    if check_processes:
        return is_anti_cheat_running()

    return False, None


def is_anti_cheat_running() -> tuple[bool, str | None]:
    """Check active Windows processes for running anti-cheat services/drivers."""
    if not PSUTIL_AVAILABLE or psutil is None:
        return False, None

    try:
        for proc in psutil.process_iter(["name"]):
            pname = str(proc.info.get("name") or "").strip()
            matched = _match_anti_cheat_marker(pname)
            if matched is not None:
                return True, matched
    except Exception as exc:
        logger.debug("Process scan skipped due to error: %s", exc)
    return False, None


def parse_emulator_config(cfg_path: Path) -> dict[str, Any]:
    """Extract custom save/storage path keys, AppId, and AccountId from an emulator INI file."""
    result: dict[str, Any] = {
        "config_path": cfg_path,
        "app_id": "",
        "account_id": "",
        "paths": [],
    }
    if not cfg_path.is_file():
        return result

    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        text = cfg_path.read_text(encoding="utf-8", errors="ignore")
        parser.read_string(text)
    except Exception:
        return result

    discovered: list[Path] = []
    for section in parser.sections():
        for key, raw_val in parser.items(section):
            k_low = key.strip().lower()
            val = raw_val.strip().strip('"').strip("'")
            if not val:
                continue
            if k_low == "appid" and not result["app_id"]:
                result["app_id"] = val
            elif k_low == "accountid" and not result["account_id"]:
                result["account_id"] = val
            elif k_low in {"storagepath", "savepath", "datapath", "savesdir"}:
                expanded = Path(os.path.expandvars(val)).expanduser()
                if not expanded.is_absolute():
                    expanded = (cfg_path.parent / expanded).resolve(strict=False)
                if expanded.exists() and expanded not in discovered:
                    discovered.append(expanded)

    result["paths"] = discovered
    return result


def discover_hidden_ini_paths(game_dir: Path | None, app_id: str) -> list[Path]:
    """Tier 1: Inspect emulator INI configs and steam_settings/ to uncover hidden achievement paths."""
    found_paths: list[Path] = []

    def _add_if_exists(candidate: Path) -> None:
        resolved = candidate.expanduser().resolve(strict=False)
        if resolved.exists() and resolved not in found_paths:
            found_paths.append(resolved)

    if game_dir is not None and game_dir.exists() and game_dir.is_dir():
        try:
            for root, dirs, files in os.walk(game_dir):
                depth = len(Path(root).relative_to(game_dir).parts)
                if depth > 3:
                    dirs[:] = []
                    continue

                root_path = Path(root)
                for dname in dirs:
                    if dname.lower() == "steam_settings":
                        _add_if_exists(root_path / dname)

                for fname in files:
                    if fname.lower() in EMU_CONFIG_FILENAMES:
                        parsed = parse_emulator_config(root_path / fname)
                        for p in parsed["paths"]:
                            _add_if_exists(p)
        except OSError:
            pass

    appdata = os.environ.get("APPDATA", "")
    public_dir = os.environ.get("PUBLIC", r"C:\Users\Public")
    program_data = os.environ.get("PROGRAMDATA", r"C:\ProgramData")

    shadow_roots = [
        Path(public_dir) / "Documents" / "Steam" / "CODEX" / app_id,
        Path(public_dir) / "Documents" / "Steam" / "RUNE" / app_id,
        Path(program_data) / "Steam" / "RLD!" / app_id,
        Path(program_data) / "Steam" / "RUNE" / app_id,
        Path(program_data) / "Steam" / "STEAMRIP" / app_id,
        Path(appdata) / "GSE Saves" / app_id if appdata else Path(),
        Path(appdata) / "Goldberg SteamEmu Saves" / app_id if appdata else Path(),
    ]
    for path in shadow_roots:
        if str(path) and path != Path("."):
            _add_if_exists(path)

    return found_paths


class LiveSentinel:
    """Tier 2: Attaches Frida strictly to user-whitelisted, anti-cheat-free offline games."""

    def __init__(self, on_unlock: Callable[[str, str], None]) -> None:
        self.on_unlock = on_unlock
        self._lock = threading.RLock()
        self.active_sessions: dict[int, tuple[Any, Any, str]] = {}

    def attach_to_game(
        self,
        app_id: str,
        exe_name: str,
        game_dir: Path | None = None,
        *,
        live_hook_enabled: bool = False,
        disk_unlocked_count: int = 0,
        silent_emulator: bool = False,
    ) -> dict[str, Any]:
        """Attempt to attach Frida only when all 3 safety & eligibility conditions pass."""
        if not live_hook_enabled:
            return {
                "attached": False,
                "status": "blocked",
                "message": "Opt-in required: Live Sentinel is disabled for this game.",
            }

        has_dir_ac, dir_ac_name = detect_anti_cheat(game_dir, check_processes=False)
        if has_dir_ac:
            return {
                "attached": False,
                "status": "blocked_anticheat",
                "anti_cheat_name": dir_ac_name,
                "message": f"BLOCKED: Anti-cheat detected ({dir_ac_name}). Live hooking refused.",
            }

        has_proc_ac, proc_ac_name = is_anti_cheat_running()
        if has_proc_ac:
            return {
                "attached": False,
                "status": "blocked_anticheat",
                "anti_cheat_name": proc_ac_name,
                "message": f"BLOCKED: Active anti-cheat service detected ({proc_ac_name}). Live hooking refused.",
            }

        if disk_unlocked_count > 0 and not silent_emulator:
            return {
                "attached": False,
                "status": "skipped",
                "message": "Game already has active disk unlocks; Tier 2 hook not needed.",
            }

        if not FRIDA_AVAILABLE or frida is None:
            return {
                "attached": False,
                "status": "unavailable",
                "message": "Frida not installed. Run: pip install frida psutil",
            }

        if not PSUTIL_AVAILABLE or psutil is None:
            return {
                "attached": False,
                "status": "unavailable",
                "message": "psutil not installed. Run: pip install psutil",
            }

        cleaned_exe = exe_name.strip()
        if not cleaned_exe:
            return {
                "attached": False,
                "status": "waiting",
                "message": "No target executable configured yet.",
            }

        target_pid: int | None = None
        for proc in psutil.process_iter(["pid", "name"]):
            if str(proc.info.get("name") or "").lower() == cleaned_exe.lower():
                target_pid = int(proc.info["pid"])
                break

        if target_pid is None:
            return {
                "attached": False,
                "status": "waiting",
                "message": f"Waiting for {cleaned_exe} to launch...",
            }

        with self._lock:
            if target_pid in self.active_sessions:
                return {
                    "attached": True,
                    "status": "watching",
                    "pid": target_pid,
                    "message": f"Already watching {cleaned_exe} (PID {target_pid})",
                }

            session = frida.attach(target_pid)
            script = session.create_script(FRIDA_HOOK_SCRIPT)

            def _on_message(message: dict[str, Any], _data: Any) -> None:
                if message.get("type") == "send":
                    payload = message.get("payload", {})
                    if payload.get("type") == "achievement_unlocked":
                        api_name = str(payload.get("api_name") or "").strip()
                        if api_name:
                            self.on_unlock(app_id, api_name)

            script.on("message", _on_message)
            script.load()
            self.active_sessions[target_pid] = (session, script, app_id)
            return {
                "attached": True,
                "status": "watching",
                "pid": target_pid,
                "message": f"Live Sentinel attached to {cleaned_exe} (PID {target_pid})",
            }

    @staticmethod
    def _cleanup_session(session: Any, script: Any) -> None:
        """Unload Frida script and detach session without raising on already-exited targets."""
        try:
            script.unload()
        except Exception as exc:
            logger.debug("Frida script unload ignored: %s", exc)
        try:
            session.detach()
        except Exception as exc:
            logger.debug("Frida session detach ignored: %s", exc)

    def detach_game(self, app_id: str) -> None:
        """Detach any active Frida session belonging to app_id."""
        with self._lock:
            pids = [pid for pid, (_, _, aid) in self.active_sessions.items() if aid == app_id]
            for pid in pids:
                session, script, _ = self.active_sessions.pop(pid)
                self._cleanup_session(session, script)

    def stop_all(self) -> None:
        """Detach all active Frida sessions cleanly on shutdown."""
        with self._lock:
            for pid in list(self.active_sessions.keys()):
                session, script, _ = self.active_sessions.pop(pid)
                self._cleanup_session(session, script)
