"""Shared runtime core test helpers."""
from __future__ import annotations

# The tests insert the CloudDrive2 payload path before importing the shared app.
import base64
import sys

from tests.fixtures import ROOT as SOURCE
from tests.fixtures.payload import payload

PAYLOAD = payload("clouddrive2")
sys.path.insert(0, str(SOURCE))
sys.path.insert(0, str(PAYLOAD))

from tgcloud.deployment.resources import (
    GIB,
    VpsResources,
)


def encoded(value: str) -> str:
    return base64.b64encode(value.encode()).decode()


def sample_vps_resources(
    *,
    total_gb: int = 50,
    available_gb: int = 42,
    memory_gb: float = 4,
    cpu_cores: int = 2,
    install_present: bool = False,
    downloads_gb: int = 0,
    fuse_available: bool = True,
    inodes_total: int = 1_000_000,
    inodes_available: int = 900_000,
    docker_same_filesystem: bool = True,
    docker_available_gb: int = 42,
    docker_inodes_total: int = 1_000_000,
    docker_inodes_available: int = 900_000,
) -> VpsResources:
    return VpsResources(
        architecture="x86_64",
        cpu_cores=cpu_cores,
        memory_total_bytes=int(memory_gb * GIB),
        memory_available_bytes=int(memory_gb * GIB * 0.75),
        swap_total_bytes=GIB,
        filesystem_type="ext2/ext3",
        storage_total_bytes=total_gb * GIB,
        storage_available_bytes=available_gb * GIB,
        inodes_total=inodes_total,
        inodes_available=inodes_available,
        install_present=install_present,
        install_used_bytes=downloads_gb * GIB,
        downloads_used_bytes=downloads_gb * GIB,
        backups_used_bytes=0,
        docker_same_filesystem=docker_same_filesystem,
        docker_root_detected=True,
        docker_storage_total_bytes=50 * GIB,
        docker_storage_available_bytes=docker_available_gb * GIB,
        docker_inodes_total=docker_inodes_total,
        docker_inodes_available=docker_inodes_available,
        fuse_available=fuse_available,
    )
