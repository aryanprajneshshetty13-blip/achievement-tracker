# Changelog

All notable changes to **Offline PC Achievement Tracker** are documented in this file.

## [0.1.3] - 2026-12-07

### Fixed
- Automatically promoted the earliest registered local account (`MIN(id)`) to `'admin'` when migrating older `tracker.db` databases that have zero admin rows, unblocking **Sync Metadata**, **Rescan Saves**, **Watch Folders**, and **Settings** after signing in.
- Improved **Sync Metadata** to fetch only missing metadata/schemas/rarity by default (instant when already cached; hold `Shift + Click` to force re-fetch all games from Steam).
- Fixed the **Save Type / Emulator** filter (`#emulator-select`) so switching save types also filters the Games sidebar, clears mismatched game selection, and supports `STEAMRIP` + custom emulators.
- Added `%PROGRAMDATA%\Steam\STEAMRIP`, `%PROGRAMDATA%\Steam\RUNE`, and `%PROGRAMDATA%\Steam\CODEX` to default watch targets.

## [0.1.2] - 2026-12-07

### Added
- Embedded Windows PE version metadata (`version_info.txt`: `CompanyName`, `ProductName`, `FileDescription`, `LegalCopyright`, `FileVersion`) into `AchievementTracker.exe` builds so Windows File Properties → Details and Task Manager identify **Aryan Prajnesh Shetty** and **Offline PC Achievement Tracker** cleanly.

## [0.1.1] - 2026-12-07

### Added
- Friendly community greeting notes in `/login` (`"Welcome back, champ!"` on Sign In and `"Wanna be friends?"` on Create Account) plus distinct post-unlock greetings (`Welcome back, champ — <Name>!` vs `Welcome aboard, <Name>!`).
- GitHub Actions workflows for automated Windows CI testing (`pytest` + `bandit`) and tagged `.exe` + SHA-256 release builds.
- Open-source documentation (`CONTRIBUTING.md`, `SECURITY.md`, `CHANGELOG.md`) and Windows Defender SmartScreen guidance.
- Real showcase screenshots (`docs/preview-dashboard.png`, `docs/preview-login.png`) and OpenGraph social card (`docs/og-preview.png`).
- Static deployment configuration (`vercel.json`) for Vercel hosting of `docs/`.

### Fixed
- Prevented inactive `/login` tab panels from remaining visible during initial panel transitions (`visibility: hidden` + server-rendered initial `active` class matching `user_count == 0`).

## [0.1.0] - 2026-12-07

### Added
- Initial public release for Goldberg SteamEmu, GSE Saves, RUNE, and CODEX save tracking.
- Real-time `watchdog` file watcher, SQLite WAL vault (`tracker.db`), Windows 10/11 `winotify` toast popups, and silent `pystray` system tray mode.
- FastAPI WebUI with Steam Storefront/Community cover, icon, and rarity tier enrichment, secret spoiler blur, synthesized offline unlock chimes, UI Code Studio, standalone `.html` showcase export, LAN read-only watch links, optional login, and `Shift+Tab` Social Hub.
- Public landing page and AI discovery metadata (`docs/index.html`, `docs/llms.txt`, `docs/sitemap.xml`, `docs/robots.txt`) with standalone `AchievementTracker.exe`.
