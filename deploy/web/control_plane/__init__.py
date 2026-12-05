"""Goldbach v3 control-plane package mounted underneath the preserved Goldbach web frontend."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import bridge, policy
from .router import ControlPlane, should_close_unread_body
from .store import PlatformStore, StoreError


def init_control_plane(
    state_dir: Path | str,
    *,
    desks: dict[str, Any],
    public_origin: str,
    catalogue_docs: dict[str, dict[str, Any]] | None = None,
    verified_imports_map: dict[str, str] | None = None,
    app_view: Any = None,
) -> ControlPlane:
    cp_dir = Path(state_dir) / "control-plane"
    store = PlatformStore(cp_dir, baseline_verified_imports=verified_imports_map)
    bridge.seed_tasks_from_desks(
        store,
        desks,
        catalogue_docs=catalogue_docs,
        verified_imports_map=verified_imports_map,
    )
    return ControlPlane(store, public_origin=public_origin, app_view=app_view)


__all__ = [
    "ControlPlane",
    "PlatformStore",
    "StoreError",
    "bridge",
    "init_control_plane",
    "policy",
]
