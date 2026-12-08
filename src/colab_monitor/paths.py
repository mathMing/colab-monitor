"""Cross-platform resource, config, and data directory helpers."""

from __future__ import annotations

import sys
from pathlib import Path

from platformdirs import user_config_dir, user_data_dir

APP_SLUG = "colab-monitor"


def resource_path(*parts: str) -> Path:
    """Resolve a bundled resource path in both source and PyInstaller frozen builds."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        base = Path(getattr(sys, "_MEIPASS"))
        candidate = base.joinpath("colab_monitor", *parts)
        if candidate.exists():
            return candidate
        return base.joinpath(*parts)
    return Path(__file__).resolve().parent.joinpath(*parts)


def get_static_dir() -> Path:
    """Return the path to bundled frontend static assets."""
    return resource_path("static")


def get_data_dir() -> Path:
    """Return the per-user application data directory (created if needed)."""
    path = Path(user_data_dir(APP_SLUG, appauthor=False))
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_config_dir() -> Path:
    """Return the per-user application config directory (created if needed)."""
    path = Path(user_config_dir(APP_SLUG, appauthor=False))
    path.mkdir(parents=True, exist_ok=True)
    return path


def default_log_path() -> Path:
    """Return the default CSV history file path inside the user data directory."""
    return get_data_dir() / "colab_availability.csv"
