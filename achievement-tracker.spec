# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build specification for standalone Windows AchievementTracker.exe."""

from PyInstaller.utils.hooks import collect_all, collect_submodules

frida_datas, frida_binaries, frida_hiddenimports = collect_all("frida")

hidden_imports = [
    *collect_submodules("uvicorn"),
    *collect_submodules("watchdog"),
    *collect_submodules("httpx"),
    *collect_submodules("pystray"),
    *collect_submodules("webview"),
    *frida_hiddenimports,
    "PIL",
    "PIL.Image",
    "winotify",
    "psutil",
    "achievement_tracker.live_sentinel",
    "jinja2",
    "multipart",
    "python_multipart",
]

a = Analysis(
    ["main.py"],
    pathex=["src"],
    binaries=[*frida_binaries],
    datas=[
        *frida_datas,
        ("src/achievement_tracker/templates", "achievement_tracker/templates"),
        ("src/achievement_tracker/static/app.js", "achievement_tracker/static"),
        ("src/achievement_tracker/static/watch.js", "achievement_tracker/static"),
        ("src/achievement_tracker/static/styles.css", "achievement_tracker/static"),
        ("src/achievement_tracker/static/login.js", "achievement_tracker/static"),
        ("src/achievement_tracker/static/login.css", "achievement_tracker/static"),
        ("src/achievement_tracker/assets", "achievement_tracker/assets"),
    ],
    hiddenimports=hidden_imports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "bandit", "pip_audit"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="AchievementTracker",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon="src/achievement_tracker/assets/trophy.ico",
    version="version_info.txt",
)
