# Contributing to Offline PC Achievement Tracker

Thanks for helping improve **Offline PC Achievement Tracker**!

## Local Development Setup

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

Run the tracker directly from source:

```powershell
.\.venv\Scripts\python.exe main.py --open
```

## Testing & Security Checks

Every pull request should pass the full automated test suite and static security scan cleanly:

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q --tb=short
.\.venv\Scripts\bandit.exe -r src -q
```

## Guidelines

- **Offline-first & private by default**: Never add telemetry, tracking beacons, or external CDNs to the desktop app or exported `.html` showcases.
- **Loopback safety**: The local web dashboard binds strictly to loopback hosts (`127.0.0.1`, `localhost`, `::1`).
- **Keep local artifacts out of Git**: Never commit `tracker.db`, `config.json`, `covers/`, `icons/`, `profile/`, or `dist/`.
- **Test changes thoroughly**: Add or update `tests/` coverage for parser, database, auth, security, or UI template changes.
