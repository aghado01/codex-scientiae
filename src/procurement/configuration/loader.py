"""Load validated procurement configuration data with corpus-root overlays."""

from __future__ import annotations

import copy
import json
import os
from collections.abc import Mapping
from importlib.resources import files
from pathlib import Path
from typing import Any

from procurement.configuration.models import DiscoverySettings
from procurement.errors import ConfigurationError

_OVERLAY_ENV_VAR = "CDXSCI_PROCUREMENT_CONFIG"


def _deep_merge(base: dict[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in overlay.items():
        if key == "acquisition" and isinstance(value, Mapping) and isinstance(merged.get(key), dict):
            acq_merged = _deep_merge(merged[key], value)
            if "default_shelf" in value:
                if "staging_root" not in value:
                    acq_merged.pop("staging_root", None)
                if "shelves" not in value and "catalogs" not in value:
                    acq_merged.pop("catalogs", None)
                    acq_merged.pop("shelves", None)
                if "local_inboxes" not in value:
                    acq_merged["local_inboxes"] = []
            elif "shelves" in value and "catalogs" not in value:
                acq_merged.pop("catalogs", None)
            elif "catalogs" in value and "shelves" not in value:
                acq_merged.pop("shelves", None)
            merged[key] = acq_merged
        elif isinstance(value, Mapping) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _resolve_overlay_path(
    path: str | Path | None,
    workspace_root: str | Path | None,
) -> Path | None:
    if path is not None:
        return Path(path)
    env_path = os.environ.get(_OVERLAY_ENV_VAR)
    if env_path and env_path.strip():
        candidate = Path(env_path.strip())
        if not candidate.is_file():
            raise ConfigurationError(
                f"{_OVERLAY_ENV_VAR} does not point to an existing file: '{candidate}'"
            )
        return candidate
    if workspace_root is not None:
        root = Path(workspace_root)
        for relative in (
            "procurement.json",
            ".agents/procurement.json",
            ".agents/plugins/procurement/procurement.json",
        ):
            candidate = root / relative
            if candidate.is_file():
                return candidate
    return None


def load_settings(
    path: str | Path | None = None,
    *,
    workspace_root: str | Path | None = None,
) -> DiscoverySettings:
    """Load procurement settings from packaged defaults plus optional corpus overlay."""

    defaults_source = files("procurement").joinpath("configs/defaults.json")
    try:
        payload: dict[str, Any] = json.loads(defaults_source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigurationError(
            f"invalid packaged discovery settings at {defaults_source}: {exc}"
        ) from exc

    overlay_path = _resolve_overlay_path(path, workspace_root)
    source_label: object = defaults_source
    if overlay_path is not None:
        source_label = overlay_path
        try:
            overlay_payload = json.loads(overlay_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConfigurationError(
                f"invalid discovery settings at {overlay_path}: {exc}"
            ) from exc
        if not isinstance(overlay_payload, Mapping):
            raise ConfigurationError(
                f"invalid discovery settings at {overlay_path}: root must be a JSON object"
            )
        payload = _deep_merge(payload, overlay_payload)

    try:
        return DiscoverySettings.model_validate(payload)
    except ValueError as exc:
        raise ConfigurationError(f"invalid discovery settings at {source_label}: {exc}") from exc


__all__ = ["load_settings"]
