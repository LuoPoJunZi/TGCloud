"""Composition-root registration for optional host add-ons."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path


def _sync_external_webdav(
    source: Path,
    target_version: str,
    log: Callable[[str], None],
    *,
    instance_dir: Path | None = None,
    allow_newer_installed: bool = True,
) -> bool:
    from tgcloud.addons.external_webdav import entry as webdav_entry

    return webdav_entry.sync_installed_runtime(
        source,
        target_version,
        log,
        instance_dir=instance_dir,
        allow_newer_installed=allow_newer_installed,
    )


def ensure_host_plugins() -> None:
    """Wire add-on sync after CLI argument parsing."""
    from tgcloud.deployment import runtime

    runtime.register_addon_sync(_sync_external_webdav)
