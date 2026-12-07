"""Core data models for the offline PC game achievement tracker."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True, slots=True)
class WatchTarget:
    """Represents a save root folder associated with a Steam emulator."""

    emulator: str
    path: Path
    exists: bool = False


@dataclass(frozen=True, slots=True)
class ParsedAchievement:
    """Normalized achievement entry parsed from a Goldberg, GSE, RUNE, or CODEX save file."""

    app_id: str
    achievement_id: str
    emulator: str
    earned: bool
    unlocked_at: int
    cur_progress: int = 0
    max_progress: int = 0
    source_file: str = ""


@dataclass(frozen=True, slots=True)
class UnlockEvent:
    """Represents a newly detected achievement unlock that should trigger notifications."""

    app_id: str
    game_name: str
    achievement_id: str
    display_name: str
    description: str
    emulator: str
    unlocked_at: int
    source_file: str
    icon_path: str = ""
    hidden: bool = False
    rarity_pct: float | None = None


@dataclass(frozen=True, slots=True)
class SchemaEntry:
    """Optional human-readable achievement metadata imported from a schema JSON file."""

    achievement_id: str
    display_name: str
    description: str = ""
    hidden: bool = False
    icon_path: str = ""


@dataclass(frozen=True, slots=True)
class ScanResult:
    """Summary of syncing a single achievement save file into SQLite."""

    file_path: str
    app_id: str
    emulator: str
    total_count: int
    unlocked_count: int
    new_unlocks: list[UnlockEvent] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class MetadataSyncSummary:
    """Summary of an online Steam Storefront & Schema metadata enrichment pass."""

    checked: int = 0
    updated: int = 0
    schemas_checked: int = 0
    schemas_updated: int = 0
    failed_offline: int = 0
    rate_limited: bool = False
    updated_app_ids: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class RaritySyncSummary:
    """Summary of an optional key-free Steam Global Achievement Rarity lookup pass."""

    checked: int = 0
    updated: int = 0
    achievements_updated: int = 0
    failed_offline: int = 0
    rate_limited: bool = False
    updated_app_ids: list[str] = field(default_factory=list)
