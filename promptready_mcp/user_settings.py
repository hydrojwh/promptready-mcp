"""Per-user convert defaults (local, not per-call).

Stored at ~/.config/promptready/settings.json (mode 0o600).
convert_pdf always reads this file — users change settings rarely via
get_convert_settings / set_convert_settings, not on every convert.
"""
from __future__ import annotations

import json
import os
from copy import deepcopy
from pathlib import Path
from typing import Any, Dict, Optional

# Product default = single preset agreed 2026-07-16
DEFAULT_CONVERT_SETTINGS: Dict[str, Any] = {
    "include_tables": True,
    "include_images": False,
    "remove_references": True,
}

_notified_paths: set[Path] = set()


def default_settings_path() -> Path:
    override = os.environ.get("PROMPTREADY_SETTINGS_PATH")
    if override:
        return Path(override).expanduser().resolve()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return (base / "promptready" / "settings.json").resolve()


def _normalize(raw: Dict[str, Any]) -> Dict[str, Any]:
    out = deepcopy(DEFAULT_CONVERT_SETTINGS)
    if not isinstance(raw, dict):
        return out

    for key in out:
        if key in raw:
            out[key] = bool(raw[key])
    if "include_charts" in raw:
        out["include_images"] = bool(raw["include_charts"])
    return out


def load_convert_settings(
    path: Optional[Path] = None, *, notices: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    p = path or default_settings_path()
    if not p.is_file():
        return deepcopy(DEFAULT_CONVERT_SETTINGS)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return deepcopy(DEFAULT_CONVERT_SETTINGS)
    raw = data.get("convert", data) if isinstance(data, dict) else {}
    if (
        isinstance(raw, dict) and "engine" in raw
        and notices is not None and p not in _notified_paths
    ):
        notices["settings_notice"] = (
            "Your previous OCR selection is ignored. PromptReady OCR costs 1 credit per page."
        )
        _notified_paths.add(p)
    return _normalize(raw)


def save_convert_settings(
    updates: Dict[str, Any],
    path: Optional[Path] = None, *, notices: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Merge updates into current settings and write file. Returns full convert settings."""
    current = load_convert_settings(path, notices=notices)
    merged = {**current, **{k: v for k, v in updates.items() if v is not None}}
    normalized = _normalize(merged)
    p = path or default_settings_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {"convert": normalized}
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(p)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return normalized


def settings_to_api_params(settings: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """Query params for POST /convert (string booleans)."""
    s = settings or load_convert_settings()
    return {
        "remove_references": str(bool(s["remove_references"])).lower(),
        "include_charts": str(bool(s["include_images"])).lower(),
        "include_visuals": "false",
        "include_tables": str(bool(s["include_tables"])).lower(),
    }
