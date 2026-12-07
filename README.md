# Offline & DRM-Free PC Game Achievement Tracker

**[Website](https://aryanprajneshshetty13-blip.github.io/achievement-tracker/)** · **[Mirror (Vercel)](https://achievement-tracker-one.vercel.app/)** · **[Download Latest (`AchievementTracker.exe`)](https://github.com/aryanprajneshshetty13-blip/achievement-tracker/releases/latest)** · **[GitHub Repository](https://github.com/aryanprajneshshetty13-blip/achievement-tracker)**

A lightweight, 100% offline Windows achievement tracker and local web dashboard for **DRM-free and emulator-backed PC games** (**Goldberg SteamEmu**, **GSE / Goldberg Fork**, **RUNE**, and **CODEX**).

![Offline Achievement Tracker Dashboard Preview](docs/preview-dashboard.png)

No cloud accounts, no telemetry, no external CDNs, and no network exposure—everything runs locally on your machine, writes to a single portable SQLite vault (`tracker.db`), triggers native Windows 10/11 toast notifications via `winotify`, and binds its FastAPI dashboard strictly to `127.0.0.1`.

## Highlights

- **100% Offline Core with Optional Steam Metadata Enrichment**: Works completely offline out of the box with zero API keys, telemetry, or external CDNs, and enforces loopback-only binding (`127.0.0.1` / `localhost` / `::1`; `0.0.0.0` is blocked). When online, it optionally queries Steam's key-free public Storefront endpoint (`store.steampowered.com/api/appdetails`) to populate official game titles and cache header banners locally into `static/covers/{app_id}.jpg` (or pass `--offline` to skip all outbound calls).
- **Multi-Emulator Auto-Discovery**:
  - **Goldberg SteamEmu** (`%APPDATA%\Goldberg SteamEmu Saves\<AppID>\achievements.json`)
  - **GSE Saves** (`%APPDATA%\GSE Saves\<AppID>\achievements.json`)
  - **CODEX** (`%PUBLIC%\Documents\Steam\CODEX\<AppID>\achievements.ini` & `%APPDATA%\Steam\CODEX`)
  - **RUNE** (`%PUBLIC%\Documents\Steam\RUNE\<AppID>\achievements.ini` & `%APPDATA%\Steam\RUNE`)
  - **Custom Folders**: Add extra directories via `--watch-dir`, `TRACKER_WATCH_DIRS`, or `config.json`.
- **Real-Time Background Watcher (`watchdog`)**:
  - Monitors `on_created`, `on_modified`, and atomic rename (`on_moved`) writes with debouncing and retry handling for mid-write locks.
  - Initial scan syncs existing unlocks into `tracker.db` silently without toast spam; new unlocks pop native Windows toast banners (`winotify`) and stream live to the dashboard over SSE (`/api/events`).
- **Local SQLite Vault (`tracker.db`)**:
  - Uses SQLite WAL mode with parameterized queries so concurrent watcher writes and dashboard queries run cleanly without database locks.
- **Offline Metadata & Cover/Icon Cache**:
  - Rename any AppID to a friendly game title directly in the dashboard, or click **Sync Metadata** to fetch missing titles, cover art (`static/covers/`), official achievement names/descriptions/icons (`static/icons/{app_id}/`), and Steam global rarity tiers (`Ultra Rare` < 5%, `Very Rare` < 15%, `Rare` < 35%, `Uncommon` < 65%, `Common`) automatically without requiring an API key (`1.5s` pacing with HTTP `429` exponential backoff).
  - Optionally configure your own `STEAM_API_KEY` (via environment variable, local `config.json`, or the in-app **Settings** modal—never bundled) to use Steam's official `ISteamUserStats/GetSchemaForGame/v2/` endpoint first before falling back to public Steam Community data.
  - Or import Goldberg `steam_settings/achievements.json` schema files per game completely offline.
- **Secret Spoiler Protection, Showcase & Custom Chimes**:
  - Secret achievements are blurred by default with click-to-reveal and a global **Show/Hide Secret Spoilers** toggle, plus per-client **Profile Customization**, offline Web Audio **Unlock Chimes** (`Gold Fanfare`, `Retro 8-Bit Coin`, `Cathedral Bell`, `Crystal Chord`, `Silent`), a sanitized CSS/HTML **UI Code Studio**, and CSP-hardened spectator **Watch Links** / standalone `.html` exports.
- **Standalone Windows Release Binary**:
  - Includes a PyInstaller spec ([achievement-tracker.spec](achievement-tracker.spec)) to build a single portable `AchievementTracker.exe` with `templates/`, `static/`, and `assets/` bundled.

- **Desktop Tray App (`console=False`)**: Double-clicking `AchievementTracker.exe` launches silently with no command prompt window, opens `http://127.0.0.1:8765` in your default browser, and adds a **Windows system tray icon** with **Open Dashboard** and **Quit** controls.

## Quick Start (Standalone `.exe` Release)

1. Download `AchievementTracker.exe` (and optional `.sha256` checksum) from the **[GitHub Releases](https://github.com/aryanprajneshshetty13-blip/achievement-tracker/releases/latest)** page into any folder.
2. **Double-click `AchievementTracker.exe`** (no terminal window):
   - Automatically starts the background save watcher and local FastAPI dashboard on `http://127.0.0.1:8765`.
   - Opens the dashboard in your default browser and places a trophy icon in the Windows system tray (**Open Dashboard** / **Quit**).
   - Double-clicking `AchievementTracker.exe` again while it is already running in the tray simply opens your dashboard tab.

> **Windows Defender SmartScreen note**: Because `AchievementTracker.exe` is an unsigned open-source PyInstaller build, Windows may show *"Windows protected your PC"* on first launch. Click **More info → Run anyway**, verify the published SHA-256 hash, or [run directly from source](#running-from-source).

`tracker.db` is created automatically beside `AchievementTracker.exe` (or at the path set via `--db`).

### Other CLI Modes

```powershell
# Background watcher + Windows toast notifications only (headless)
.\AchievementTracker.exe watch

# FastAPI web dashboard only (reading existing tracker.db)
.\AchievementTracker.exe web

# One-shot scan of save folders into tracker.db
.\AchievementTracker.exe scan

# Send a test Windows toast notification
.\AchievementTracker.exe test-toast

# Watch an additional save folder
.\AchievementTracker.exe --watch-dir "Custom=D:\MyGameSaves"
```

## Running from Source

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe main.py --open
```

### Configuration

Copy `config.example.json` to `config.json` (or pass `--config path\to\config.json`) to customize `db_path`, `port`, `toast_enabled`, `debounce_seconds`, or `extra_watch_dirs`.

## Building the Standalone `.exe`

```powershell
.\.venv\Scripts\python.exe -m pip install pyinstaller
.\.venv\Scripts\pyinstaller.exe --clean --noconfirm achievement-tracker.spec
```

The standalone executable is written to `dist\AchievementTracker.exe`.

## Verification & Security Checks

- **Tests & Concurrency Stress Suite**:
  ```powershell
  .\.venv\Scripts\python.exe -m pytest -v
  ```
- **Static & Dependency Security Audit**:
  ```powershell
  .\.venv\Scripts\bandit.exe -r src/ -x .venv
  .\.venv\Scripts\pip-audit.exe
  ```

## Project Docs

- [Changelog](CHANGELOG.md)
- [Contributing Guide](CONTRIBUTING.md)
- [Security Policy](SECURITY.md)
