"""Host CLI runtime installation and native Go bundle publishing helpers."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tgcloud.deployment import host_cli, local_source, runtime
from tgcloud.deployment.releases import source_version


def check_install_destination() -> None:
    output = host_cli.read_install_check("manager-runtime", "check", str(runtime.ROOT), str(runtime.COMMAND))
    if output is None:
        runtime.check_destination()


def native_install_release(source: Path, release: Any) -> dict[str, Any] | None:
    executable = host_cli.deployment_tool("manager-runtime", source)
    if executable is None:
        return None
    selection = {"files": local_source.source_names(source)}
    packaged = runtime.packaged_host_cli(source)
    if packaged is not None:
        name, body = packaged
        selection.update(tool=name, tool_sha256=hashlib.sha256(body).hexdigest())
    output = host_cli.checked_output(
        "manager-runtime",
        "publish",
        str(runtime.ROOT),
        str(runtime.COMMAND),
        str(runtime.publication_lock_path(runtime.ROOT)),
        str(source),
        release.version,
        release.digest,
        input_text=json.dumps(selection, ensure_ascii=False),
        executable=executable,
    )
    if output is None:
        return None
    result = json.loads(output)
    if (
        not isinstance(result, dict)
        or result.get("version") != release.version
        or result.get("commands") != {"version": "ok", "listen": "ok"}
        or result.get("matches") is not True
        or not isinstance(result.get("state"), str)
    ):
        raise ValueError("Go 返回的管理工具发布结果无法核实")
    return result


def install_release(
    source: Path,
    release: Any,
    log: Callable[[str], None],
    *,
    sync_addons: bool = True,
    instance_dir: Path | None = None,
) -> dict[str, Any]:
    """Install the offline manager from verified TGCloud source."""
    result = native_install_release(source, release)
    if result is None:
        install(source=source, target_version=release.version)
        result = {
            "version": release.version,
            "matches": True,
            "state": "ok",
            "commands": {"version": "ok", "listen": "ok"},
        }
    label = "v" + result["version"] if result["version"] else "未核实"
    log("本地管理工具：" + label + "；目标 v" + release.version)
    if result["state"] != "ok":
        raise RuntimeError("管理工具版本或命令核验未通过；未开始升级 Bot，请重新运行可信安装入口")
    log("本地管理命令已安装：tgcloud · v" + result["version"] + "（与目标一致；版本查询、监听入口通过）")
    if sync_addons:
        runtime.sync_installed_addons(source, release, log, instance_dir=instance_dir)
    return result


def install(
    *,
    source: Path | None = None,
    root: Path | None = None,
    command: Path | None = None,
    release: Any = None,
    target_version: str | None = None,
) -> dict[str, Any]:
    root = runtime.ROOT if root is None else root
    command = runtime.COMMAND if command is None else command
    source = source or Path(__file__).resolve().parents[3]
    version = source_version(source)
    content = runtime.files(source)
    if release is not None:
        raise ValueError("新项目在线发布源尚未配置，请使用完整本地源码")
    if (source / "installation.json").is_file():
        origin = runtime.verify(source)["origin"]
    else:
        origin = {
            "kind": "local-source",
            "project": local_source.PROJECT_ID,
            "source_sha256": local_source.digest(local_source.content(source)),
        }
    metadata = {
        "schema": 1,
        "owner": "tgcloud.cli",
        "version": version,
        "origin": origin,
        "files": {name: hashlib.sha256(body).hexdigest() for name, body in content.items()},
    }
    packaged = runtime.packaged_host_cli(source)
    optional = {}
    if packaged is not None:
        _, body = packaged
        metadata["host_cli_sha256"] = hashlib.sha256(body).hexdigest()
        optional[runtime.HOST_CLI] = body
    manifest = (json.dumps(metadata, sort_keys=True, ensure_ascii=True) + "\n").encode()
    key = hashlib.sha256(manifest).hexdigest()
    runtime.check_destination(root=root, command=command)
    root.mkdir(mode=0o700, exist_ok=True)
    with runtime.publication_lock(root):
        target_root = root / "runtime"
        target_root.mkdir(mode=0o700, exist_ok=True)
        # A power loss before the command switch can leave a complete, unused
        # immutable bundle. Reuse only after full validation.
        runtime.check_destination(root=root, command=command)
        bundle = target_root / key
        if not bundle.exists():
            with tempfile.TemporaryDirectory(prefix=".candidate-", dir=root) as private:
                candidate = Path(private) / "bundle"
                candidate.mkdir(mode=0o700)
                for name, body in {**content, **optional, "installation.json": manifest}.items():
                    path = candidate / name
                    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    with path.open("xb") as writer:
                        path.chmod(0o700 if name == runtime.HOST_CLI else 0o600)
                        writer.write(body)
                        writer.flush()
                        os.fsync(writer.fileno())
                runtime.verify(candidate)
                candidate.rename(bundle)
        if runtime.verify(bundle) != metadata:
            raise ValueError("本地维护候选清单不一致")
        if optional and runtime.verified_host_cli(bundle, metadata["host_cli_sha256"]) is None:
            with tempfile.TemporaryDirectory(prefix=".host-cli-", dir=root) as private:
                candidate = Path(private) / runtime.HOST_CLI
                candidate.write_bytes(optional[runtime.HOST_CLI])
                candidate.chmod(0o700)
                candidate.replace(bundle / runtime.HOST_CLI)
        if target_version is not None and runtime.probe_bundle(bundle, metadata, target_version)["state"] != "ok":
            raise RuntimeError("管理工具版本或命令核验未通过；未开始升级 Bot")
        command.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(prefix=".tgcloud-", dir=command.parent)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as writer:
                os.fchmod(writer.fileno(), 0o700) if hasattr(os, "fchmod") else temporary.chmod(0o700)
                writer.write(runtime.launcher(bundle).encode())
                writer.flush()
                os.fsync(writer.fileno())
            temporary.replace(command)
        finally:
            temporary.unlink(missing_ok=True)
    return metadata
