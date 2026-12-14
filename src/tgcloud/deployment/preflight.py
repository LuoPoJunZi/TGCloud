from __future__ import annotations

import json
import os
import re
import shutil
import struct
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from tgcloud.deployment import architecture, configuration, host_cli, instances
from tgcloud.deployment.host import LocalSession, SafeLog
from tgcloud.deployment.profiles import ProductProfile
from tgcloud.deployment.resources import (
    DEFAULT_MEMORY_LIMITS_MB,
    GIB,
    SMALL_DISK_STORAGE_GIB,
    StorageAdvice,
    StorageAssessment,
    StoragePlan,
    VpsResources,
    assess_storage_choice,
    build_probe_command,
    install_memory_error,
    parse_probe_output,
    recommend_storage,
    recommended_memory_limits_mb,
)


def validate_host(*, log: Any = None) -> None:
    host = architecture.detect_host()
    if os.geteuid() != 0:
        raise ValueError("请在 Linux VPS 以 root 运行；Windows 用户可通过 SSH 登录后运行脚本")
    if shutil.which("bash") is None:
        raise ValueError("缺少 Bash")
    architecture.check_environment()
    if log:
        host.describe(log)


def native_preflight(*args: str, input_data: Any = None) -> dict[str, Any] | None:
    if not host_cli.supports("installer-preflight"):
        return None
    output = host_cli.checked_output("installer-preflight", *args,
                                     input_text=None if input_data is None else json.dumps(input_data, ensure_ascii=False))
    if output is None:
        return None
    result = json.loads(output)
    if not isinstance(result, dict) or not result:
        raise ValueError("Go 返回的一键预检结果无法核实")
    return result


def validate_install_host(*, log: Any = None, lan: bool = False) -> bool:
    result = native_preflight("host", "lan" if lan else "public")
    if result is None:
        validate_host(log=log)
        return False
    if struct.calcsize("P") != 8:
        raise ValueError("需要 64 位 Linux 用户态与 Python；不支持 32 位用户态")
    try:
        host = architecture.NativeHost(**result)
    except (KeyError, TypeError, ValueError):
        raise ValueError("Go 返回的宿主预检结果无法核实") from None
    if log:
        host.describe(log)
    return True


def check_install_docker(session: LocalSession, mode: str) -> None:
    if native_preflight("docker", mode) is not None:
        return
    if mode == "upgrade":
        code, _ = session.run("docker compose version >/dev/null 2>&1", timeout=15)
        if code:
            raise ValueError("升级要求现有 Docker Compose 可用；不在升级中自动安装依赖")
        return
    info = architecture.check_standalone_docker(session, allow_missing=True)
    if mode == "lan" and info is not None:
        version = info.get("version", "")
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+].*)?", version) or int(version.split(".")[0]) < 28:
            raise ValueError("内网模式要求 Docker Engine 28+，避免旧版回环端口被同网段直接访问；请人工升级，不重启其他容器")


def write_candidate_config(path: Path, action: str, config: dict[str, str]) -> None:
    entries = list(config.items()) if action == "install" else []
    if native_preflight("write-config", str(path), action, input_data=entries) is not None:
        return
    content = ("TGCLOUD_REDEPLOY_APPLY_CONFIG=false\n" if action == "upgrade" else
               "".join(key + "=" + value + "\n" for key, value in entries))
    with path.open("x", encoding="utf-8") as writer:
        path.chmod(0o600)
        writer.write(content)


def probe_resources(instance: instances.Instance, session: LocalSession) -> VpsResources:
    install_dir = str(instance.directory)
    backup_dir = instance.product.backup_dir
    resources = None
    try:
        result = host_cli.invoke("resources", install_dir, backup_dir)
        if result is not None and result[0] == 0:
            parsed = parse_probe_output(result[1])
            required_upgrade_fields = (
                "UPGRADE_BACKUP_BYTES",
                "UPGRADE_DATA_NEED_BYTES",
                "UPGRADE_DATA_AVAILABLE_BYTES",
                "UPGRADE_BACKUP_FS_NEED_BYTES",
                "UPGRADE_BACKUP_FS_AVAILABLE_BYTES",
            )
            if not (instance.present and any(f"{field}=" not in result[1] for field in required_upgrade_fields)):
                resources = parsed
    except (OSError, TimeoutError, ValueError):
        # Incomplete Go observations never feed the recommendation or write guard.
        pass
    if resources is None:
        code, output = session.run(build_probe_command(install_dir, backup_dir), timeout=45)
        if code:
            raise ValueError("资源预检未完整执行")
        resources = parse_probe_output(output)
    # Discovery permits a fresh install into an empty existing directory.
    return resources if instance.present else replace(resources, install_present=False)


def storage_options(product: ProductProfile) -> dict:
    return {
        "managed_clouddrive": True, "managed_storage": True,
        "requires_fuse": product.requires_fuse,
    }


def _native_storage(operation: str, resources: VpsResources, product: ProductProfile, **values: Any) -> dict[str, Any] | None:
    if not host_cli.supports_capability(host_cli.INSTALL_RESOURCE_CAPABILITY, command="installer-preflight"):
        return None
    return native_preflight("storage", operation, input_data={
        "resources": asdict(resources), "requires_fuse": product.requires_fuse, **values,
    })


def storage_advice(resources: VpsResources, product: ProductProfile) -> StorageAdvice:
    result = _native_storage("recommend", resources, product)
    if result is None:
        return recommend_storage(resources, **storage_options(product))
    try:
        return StorageAdvice(result["performance_profile"], result["preferred_key"],
                             StoragePlan(**result["balanced"]), StoragePlan(**result["stream_first"]))
    except (KeyError, TypeError, ValueError):
        raise ValueError("Go 返回的存储推荐结果无法核实") from None


def storage_assessment(resources: VpsResources, product: ProductProfile, budget: float, reserve: float) -> StorageAssessment:
    result = _native_storage("assess", resources, product, budget_gb=budget, reserve_gb=reserve)
    if result is None:
        return assess_storage_choice(resources, budget_gb=budget, reserve_gb=reserve, **storage_options(product))
    try:
        return StorageAssessment(**result)
    except (KeyError, TypeError, ValueError):
        raise ValueError("Go 返回的存储校验结果无法核实") from None


def choose_storage(instance: instances.Instance, session: LocalSession, log: SafeLog, ui: Any) -> tuple[str, str]:
    """First-install advice only. Never rewrite an existing instance's settings."""
    if instance.present:
        raise ValueError("已有实例保留磁盘配置，不进入首次安装推荐")
    resources = probe_resources(instance, session)
    log(f"安装目录所在磁盘：总计 {resources.storage_total_bytes / GIB:.1f}GB；可用 {resources.storage_available_bytes / GIB:.1f}GB")
    log(f"CPU {resources.cpu_cores} 核；内存 {resources.memory_total_bytes // 1024**2} MiB；可用 {resources.memory_available_bytes // 1024**2} MiB")
    memory_error = install_memory_error(resources.memory_total_bytes)
    if memory_error:
        raise ValueError(memory_error + "，已停止安装，未写入配置")
    advice = storage_advice(resources, instance.product)
    if resources.docker_root_detected and not resources.docker_same_filesystem:
        log(f"Docker 使用独立文件系统，可用 {resources.docker_storage_available_bytes / GIB:.1f}GB；与安装目录分别校验")
    log("性能档位：" + advice.performance_profile)
    log("以下方案已按本次资源探测校验，执行前会再次检查。")
    log("任务预算是暂存额度，不是磁盘分区，也不限制网关全部缓存。")
    plans = {"1": advice.stream_first, "2": advice.balanced}
    default = next((key for key, plan in plans.items() if plan.key == advice.preferred_key), "3")
    if advice.preferred is None:
        budget, reserve = map(int, configuration.SMALL_DISK_STORAGE)
        minimum = storage_assessment(resources, instance.product, budget, reserve)
        plans["1"] = replace(advice.stream_first, budget_gb=budget, reserve_gb=reserve,
                             safe=minimum.safe, required_available_gb=minimum.required_available_gb,
                             reason=minimum.reason)
        if minimum.safe:
            default = "1"
    for key, plan in plans.items():
        state = "（推荐）" if key == default else ""
        if not plan.safe:
            state = "（不可用：" + plan.reason + "）"
        log(f"[{key}] {plan.label}：任务预算 {plan.budget_gb}GB，最少保留 {plan.reserve_gb}GB{state}")
    log("[3] 手动设置（仍需通过容量、内存、FUSE 和 Docker 文件系统检查）")

    def choice(value: str) -> str:
        if value not in {"1", "2", "3"}:
            raise ValueError("请选择 1、2 或 3")
        return value

    while True:
        selected = ui.ask("存储方案", default=default, validate=choice)
        if selected == "3":
            suggested = advice.preferred
            budget = ui.ask("本地任务预算 GB", default=str(suggested.budget_gb) if suggested else "", validate=configuration.size_gb)
            reserve = ui.ask("磁盘最少保留 GB", default=str(suggested.reserve_gb) if suggested else "", validate=configuration.size_gb)
        else:
            plan = plans[selected]
            if not plan.safe:
                log("该方案不可用：" + plan.reason)
                if not ui.confirm("是否重新选择存储方案？"):
                    raise ValueError("已停止安装，未写入配置")
                continue
            budget, reserve = str(plan.budget_gb), str(plan.reserve_gb)
        assessment = storage_assessment(resources, instance.product, float(budget), float(reserve))
        minimum_reserve = SMALL_DISK_STORAGE_GIB[1]
        reserve_allowed = selected != "3" or float(reserve) >= minimum_reserve
        if reserve_allowed and assessment.safe:
            log(f"已选择任务预算 {budget}GB / 最少保留 {reserve}GB；执行前将重新探测并校验")
            return budget, reserve
        log("存储配置不可用：" + (
            assessment.reason if reserve_allowed else f"最少保留空间不能低于 {minimum_reserve}GB"
        ))
        if not ui.confirm("是否重新选择存储方案？"):
            raise ValueError("已停止安装，未写入配置")


def resource_check(instance: instances.Instance, config: dict[str, str], session: LocalSession, log: SafeLog) -> VpsResources:
    resources = probe_resources(instance, session)
    assessment = storage_assessment(
        resources, instance.product, float(configuration.size_gb(config.get("LOCAL_TEMP_BUDGET_GB", "20"))),
        float(configuration.size_gb(config.get("MIN_FREE_DISK_GB", "8"))),
    )
    log(assessment.reason)
    if not assessment.safe:
        raise ValueError("资源不足：" + assessment.reason + "；不会自动降低预算或修改已有配置")
    return resources


def apply_low_memory_defaults(config: dict[str, str], observed: object, log: SafeLog) -> None:
    """Scale default Bot runtime memory limits for <2 GiB hosts on first install only."""
    if not isinstance(observed, VpsResources):
        return
    soft_mb, hard_mb = recommended_memory_limits_mb(observed.memory_total_bytes)
    config["MEMORY_SOFT_MIN_MB"] = str(soft_mb)
    config["MEMORY_HARD_MIN_MB"] = str(hard_mb)
    if (soft_mb, hard_mb) != DEFAULT_MEMORY_LIMITS_MB:
        log(f"检测到总内存低于 2 GiB，已将运行内存保护调整为软限制 {soft_mb} MiB / 硬下限 {hard_mb} MiB")
