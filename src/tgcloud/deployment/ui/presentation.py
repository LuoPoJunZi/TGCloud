"""Human-facing installer presentation; parsers still consume raw command results."""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tgcloud.deployment.host import SafeLog
from tgcloud.domain.readiness_schema import LABELS, STATES

WARNING = re.compile(r"\bwarn(?:ing)?\b|警告", re.IGNORECASE)
ERROR = re.compile(r"\[TGCloud\]\[ERROR\]|(?:^|\s)(?:ERROR:|FATAL:|E: |Err:\d+)|Permission denied|No space left on device|^操作失败：")
BUILD_LINE = re.compile(r"^#\d+\s")
KNOWN_WARNINGS = (
    ("pip", re.compile(r"Running pip as (?:the )?['\"]root['\"] user", re.IGNORECASE), "镜像构建中的 pip root 提醒；不代表 Bot 的运行身份，以步骤退出和最终检查为准。"),
    ("ca", re.compile(r"skipping ca-certificates\.crt.*(?:exactly one certificate|exactly one.*CRL)", re.IGNORECASE), "CA 合集无法作为单证书索引；不等于域名证书失效，仍须检查后续 TLS。"),
    ("uid", re.compile(r"(?:uid|UID) 10001.*(?:greater than|outside).*SYS_UID_MAX"), "固定 UID 超出系统账号默认范围；仍须核对账号创建与容器检查结果。"),
)
LOG_CONTAINERS = ("Bot", "网关", "共享 Nginx", "Certbot")
LOG_STATES = {
    "ok": "已生效（每份不超过10m，最多3份）",
    "pending": "未采用项目轮转限额（旧容器需确认更新）",
    "custom": "已有限额，但与项目设置不同；请核对",
    "other": "使用其他日志驱动；需核对其保留策略",
    "unknown": "未核实（未使用、不可读或归属未确认）",
}


def log_rotation_lines(value: Any) -> list[str]:
    if not isinstance(value, dict):
        return ["容器日志轮转：未核实"]
    lines = [
        label + "：" + LOG_STATES.get(value.get(label), LOG_STATES["unknown"])
        if isinstance(value.get(label), str)
        else label + "：" + LOG_STATES["unknown"]
        for label in LOG_CONTAINERS
    ]
    if any(value.get(label) == "pending" for label in LOG_CONTAINERS):
        lines.append("修改 Compose 或仅重启不会更新旧容器日志参数；先确认中断影响，再按原部署方式更新创建对应容器。")
    return lines


def classify_install_line(line: str, *, base: bool = False) -> tuple[str, str, str]:
    """Presentation only: never infer a command's success from a warning string."""
    line = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", line)
    if ERROR.search(line):
        return "错误", "", ""
    if base and BUILD_LINE.match(line):
        for key, pattern, explanation in KNOWN_WARNINGS:
            if pattern.search(line):
                return "提醒", key, explanation
    if WARNING.search(line):
        if base and re.search(r"^\[TGCloud\].*安装文件系统总容量低于推荐的 (?:20|50)GB", line):
            return "提醒", "capacity", "推荐总容量不是硬性门槛；仍须通过现有容量与保留空间检查。"
        return "待核对", "unknown", "未列入已知提醒规则，不能据此判断本次操作成功或无害。"
    if line.startswith("[TGCloud]"):
        return "信息", "", ""
    return "", "", ""


def display_width(text: str) -> int:
    return sum(0 if unicodedata.combining(char) else
               2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1
               for char in text)


def status_rows(items: Iterable[tuple[str, str]], *, indent: str = "") -> list[str]:
    return [indent + label + "：" + value for label, value in items]


def terminal_text(text: str, *, columns: int = 72) -> str:
    """Wrap human text by terminal columns; keep ASCII URLs/paths intact."""
    lines = []
    for original in text.split("\n"):
        match = re.match(r"VPS 本机 (https://\S+) 自检通过；证书到期日 ([^。]*)。", original)
        if match:
            expiry, _, remaining = match[2].partition("，")
            trailing = original[match.end():].replace("公网连通性仍需从你的电脑或外部网络单独验收。",
                                                       "公网访问：待电脑或外部网络验收。", 1)
            original = "管理地址：" + match[1] + "\n本机 HTTPS：通过\n证书到期：" + (expiry or "未核实")
            if remaining:
                original += "\n证书剩余：" + remaining.removeprefix("剩余约 ")
            original += "\n" + trailing
        if original.startswith("[错误] 操作失败：首次安装 HTTPS 前置检查未通过："):
            original = original.replace("[错误] 操作失败：首次安装 HTTPS 前置检查未通过：",
                                        "[错误] 首次安装 HTTPS 前置检查未通过\n原因：", 1)
            original = original.replace("。请等待", "。\n处理建议：请等待", 1).replace("；Cloudflare", "\nCloudflare", 1)
        if original.startswith("DNS A："):
            original = original.replace("；", "\n").replace("\nAAAA：", "\nDNS AAAA：")
        elif original.startswith("80 端口："):
            original = original.replace("；", "\n")
        for line in original.split("\n"):
            if display_width(line) <= columns:
                lines.append(line)
                continue
            indent = re.match(r" *", line)[0]
            # Prefer natural Chinese clauses over splitting a word or leaving
            # a closing punctuation mark alone on the next line.
            clauses = re.split(r"(?<=[，。；！？])", line[len(indent):])
            current = indent
            for clause in filter(None, clauses):
                if (current.strip() and display_width(current + clause) > columns
                        and display_width(indent + clause) <= columns):
                    lines.append(current.rstrip())
                    current = indent
                for token in re.findall(r"[!-~]+[，。；！？、：）】》]*|[^\x21-\x7e][，。；！？、：）】》]*", clause):
                    if current.strip() and display_width(current + token) > columns:
                        lines.append(current.rstrip())
                        current = indent + "  " + token.lstrip()
                    else:
                        current += token
            if current.strip():
                lines.append(current.rstrip())
    return "\n".join(lines)


@dataclass
class OperationReport:
    """Bounded, per-operation evidence; no raw output, credentials or persistence."""
    edition: str
    label: str
    previous: str
    target: str
    action: str
    mode: str
    stage: str = "执行前复核"
    completed: bool = False
    interrupted: bool = False
    failure_stage: str = ""
    checks: dict[str, str] = field(default_factory=dict)
    alerts: set[str] = field(default_factory=set)
    readiness: dict[str, str] | None = None
    cli: dict | None = None
    log_rotation: dict[str, str] | None = None
    actual_version: str | None = None
    summary_outcome: str = ""
    addon_synced: str = ""
    addon_sync_error: str = ""
    acceptance_tool: Path | None = field(default=None, repr=False)

    def observe_line(self, line: str) -> tuple[str, str, str]:
        result = classify_install_line(line, base=self.stage == "基础安装与升级")
        _, key, _ = result
        if key:
            self.alerts.add(key)
        return result

    def observe_base(self, code: int, output: str) -> None:
        for line in output.splitlines():
            self.observe_line(line)
        markers = {line for line in output.splitlines() if line.startswith("TGCLOUD_")}
        if "TGCLOUD_DATABASE_BACKUP=FAILED" in markers:
            self.checks["backup"] = "failed"
        elif code == 0 and "TGCLOUD_DATABASE_BACKUP=OK" in markers:
            self.checks["backup"] = "ok"
        health = {line.partition("=")[2] for line in markers if line.startswith("TGCLOUD_BOT_HEALTH=")}
        versions = {line.partition("=")[2] for line in markers if line.startswith("TGCLOUD_VERSION=")}
        code_states = {line.partition("=")[2] for line in markers if line.startswith("TGCLOUD_CODE=")}
        if code == 0 and health == {"healthy"}:
            self.checks["health"] = "ok"
        if code == 0 and code_states == {"OK"} and versions == {self.target}:
            self.checks["code"] = "ok"

    def render(self, log: Callable[[str], None]) -> None:
        labels = {"ok": "通过", "failed": "未通过", "unknown": "未核实", "not_run": "未执行", "na": "不适用"}
        def state(key):
            return labels[self.checks.get(key, "unknown")]
        title = "安装结果" if self.action == "install" else "升级结果" if self.action == "upgrade" else "维护结果"
        outcome_state = self.summary_outcome or (
            "interrupted" if self.interrupted else "failed" if self.failure_stage else
            "completed" if self.completed else "incomplete"
        )
        outcome = {
            "interrupted": "操作中断；请核对当前状态，不假定已回退",
            "failed": "执行未全部完成；请核对当前状态，不假定已回退",
            "completed": "本次执行完成；不等于全部业务验收通过",
            "incomplete": "尚无完整执行结果",
        }[outcome_state]
        version = f"{self.label} · {self.previous or '未安装'} → {self.target}" if outcome_state == "completed" else (
            f"{self.label} · 原版本 {self.previous or '未安装'} · 目标 {self.target}（实际运行版本请复核）")
        lines = [f"\n── {title} ──\n", version, "流程结果：" + outcome]
        if self.failure_stage:
            lines.append("停止阶段：" + self.failure_stage)
        lines += ["基础安装与升级：" + state("base"), "原 .env 保留：" + state("config"),
                  "升级前数据库备份：" + state("backup"), "运行代码与版本：" + state("code"),
                  "Bot 容器健康：" + state("health"),
                  ("本机 HTTPS：" if self.mode == "https" else "本机内网入口：") + state("entry")]
        observed_version = self.actual_version
        if observed_version is None and self.checks.get("code") == "ok":
            observed_version = self.target
        lines.append("Bot 实际版本：" + ("v" + observed_version if observed_version else "未核实"))
        if self.cli is None:
            lines.append("本地管理工具：未核实；请使用本次安装入口更新管理工具")
        else:
            cli_version = "v" + self.cli["version"] if self.cli.get("version") else "未安装或未核实"
            lines.append("本地管理工具：" + cli_version + ("（与目标一致）" if self.cli.get("matches") else "（与目标不一致）"))
            command_state = {"ok": "版本查询、监听入口通过", "legacy": "旧版功能已核对；未提供的命令未记为通过"}
            lines.append("管理工具命令：" + command_state.get(self.cli.get("state"), "未通过，请更新管理工具"))
        if self.addon_sync_error:
            lines.append("外部 WebDAV 维护工具：同步未完成（" + self.addon_sync_error + "；基础服务不受影响，可在 tgcloud 菜单 2.3 更新）")
        elif self.addon_synced:
            lines.append("外部 WebDAV 维护工具：v" + self.addon_synced + "（已随主版本自动同步）")
        if self.mode == "lan":
            lines.append("公网 HTTPS：不适用（内网模式）")
        known = self.alerts - {"unknown"}
        if known:
            confirmed = self.checks.get("base") == "ok"
            lines.append(("[提醒] " if confirmed else "[待核对] ") + f"{len(known)} 类常见提醒；"
                         + ("本次未阻断基础步骤，不代表后续验收均通过。" if confirmed else "基础步骤未确认通过，不能判作本次无害。"))
        if "unknown" in self.alerts:
            lines.append("[待核对] 有未识别的 WARNING，请核对上方脱敏原文。")
        lines += ["\n── 容器日志轮转 ──\n", *log_rotation_lines(self.log_rotation)]
        lines += ["\n── 转存验收 ──\n"]
        if self.readiness is None:
            lines.append("业务就绪：未核实（无本次有效观察；可稍后在管理菜单重新检查）")
        else:
            ready = all(value == "ok" for value in self.readiness.values())
            lines.append("业务就绪：" + ("基础条件通过（最近观察，不代表写入）" if ready else "尚未全部确认（最近观察）"))
            lines.extend(status_rows((label, STATES[self.readiness[key]]) for key, label in LABELS.items()))
        lines += ["WebDAV 写入与大小复验：" + state("webdav"), "实际 Telegram 转存：待人工验收",
                  ("公网访问：待外部网络验收" if self.mode == "https" else "局域网客户端访问：待其他设备验收"),
                  "\n下一步："]
        if self.checks.get("entry") != "ok":
            lines.append("先在“HTTPS 与管理”核对入口；不要卸载或删除数据来重试。")
        if self.readiness is None or not all(value == "ok" for value in self.readiness.values()):
            lines.append("在“业务就绪检查”查看近期连接、调度和容量；冷却中不重复探测。")
        if self.checks.get("webdav") != "ok":
            lines.append("先完成网关挂载和专用账号配置，再选择“WebDAV 验收”；需要确认，会创建并清理随机测试文件。")
        lines += ["向 Bot 转发一个自有小文件，查看任务结果，并在云存储官方客户端核对文件。",
                  "WebDAV 大小复验不等于哈希校验或云盘官方最终入库。", "本地管理：tgcloud"]
        log("\n".join(lines))


def numbered_menu(items: Iterable[tuple[Any, str]]) -> str:
    """Left-align both the number column and the label column, without tabs."""
    rows = [(str(number) + ".", label) for number, label in items]
    width = max((len(number) for number, _ in rows), default=0)
    return "\n".join(f"{number:<{width}} {label}" for number, label in rows)


def page_heading(title: str, product: Any, version: str = "") -> str:
    return f"\n── {title} ──\n" + (f"\nBot 版本：v{version}\n" if version else "")


def terminal_report(markdown: str) -> str:
    """Only presentation changes; the saved diagnostic remains Markdown."""
    lines = markdown.splitlines()
    if lines and lines[0].startswith("# "):
        lines = lines[1:]  # The surrounding management page already has a title.
    return "\n".join(re.sub(r"^#{1,3} (.+)$", r"── \1 ──", line) for line in lines).lstrip("\n")


def friendly_marker(line: str) -> str:
    """Render protocol output without changing the command's returned bytes."""
    match = re.fullmatch(r"TGCLOUD_([A-Z0-9_]+)=(.*)", line)
    if match is None:
        return "[待核对] 收到未识别的检查结果，请查看诊断报告。"
    key, value = match.groups()
    if key == "STAGE":
        stage = {"GATEWAY": "启动 CloudDrive2 网关", "BOT": "构建并启动 TGCloud Bot",
                 "HEALTH": "检查 Bot 基础健康",
                 "HTTPS_ENV": "检查 HTTPS 部署环境", "ACME": "启动证书签发验证",
                 "CERTIFICATE": "申请或复用 HTTPS 证书", "HTTPS_VERIFY": "检查 HTTPS 管理入口",
                 "RENEW_DRY_RUN": "执行证书续期演练", "PROXY_BACKUP": "处理共享代理备份"}.get(value)
        return "\n── " + stage + " ──" if stage else "[待核对] 安装阶段未识别，请查看诊断报告。"
    if key == "VERSION":
        return "程序版本：v" + value if re.fullmatch(r"\d+\.\d+\.\d+", value) else "程序版本：未核实"
    if key == "INSTALL_DIR":
        return "安装目录：" + value if re.fullmatch(r"/opt/[A-Za-z0-9._/-]+", value) else "安装目录：未核实"
    if key == "REPAIR_CONTAINER":
        return "正在核对 CloudDrive2 受管容器的网络。"
    if key == "STORAGE_GATEWAY":
        return "存储网关：CloudDrive2" if value == "clouddrive2" else "存储网关：未核实"
    if key == "TEST_PATH":
        return "随机测试文件验收流程结束。"
    if key == "CLEANUP_WARNING":
        return "[待核对] 临时测试文件清理未确认，请在授权目标目录检查残留。"
    if key == "PROXY_TASK_CLEANUP":
        return {"OK": "一次性演练容器清理：通过",
                "UNKNOWN": "[错误] 一次性演练容器清理：未确认",
                "REFUSED": "[错误] 一次性演练容器清理：拒绝清理（容器归属不符）",
                "FAILED": "[错误] 一次性演练容器清理：未通过"}.get(value, "[待核对] 收到未识别的检查结果，请查看诊断报告。")
    if key == "PROXY_CHECK":
        check_title, _, check_val = value.partition(":")
        if check_title:
            rendered = check_val or "未核实"
            prefix = "" if rendered == "通过" else "[错误] "
            return f"{prefix}HTTPS 入口检查（{check_title}）：{rendered}"
    if key == "UNINSTALL_CHECK":
        return "卸载预检：通过（仅预检，尚未执行卸载）"
    if key == "UNINSTALL_RESULT":
        status_code, _, detail = value.partition("；")
        headers = {"OK": "卸载结果：已完成", "CANCELLED": "卸载结果：已取消",
                   "PARTIAL": "[待核对] 卸载结果：部分完成", "INTERRUPTED": "[待核对] 卸载结果：操作中断",
                   "FAILED": "[错误] 卸载结果：未通过"}
        if status_code in headers:
            return headers[status_code] + (f"（{detail.strip()}）" if detail.strip() else "")
    if key == "RESULT" and value == "SUCCESS":
        return "基础部署已完成；继续检查管理入口与业务状态。"
    if key == "LAN_BASE" and value == "OK；TGCLOUD_LAN_ENTRY=OK；HTTPS=NOT_APPLICABLE":
        return "基础服务与内网入口检查通过；公网 HTTPS 不适用。"
    labels = {
        "CODE": "运行代码校验", "CONFIG": "配置检查", "DATABASE_CHECK": "数据库检查",
        "DATABASE_BACKUP": "数据库备份", "BOT_HEALTH": "Bot 基础健康", "RESULT": "基础部署",
        "REPAIR": "CloudDrive2 网络检查", "STATUS": "服务状态", "UPDATE": "程序更新",
        "APPLY_CONFIG": "配置应用", "BACKUPS": "备份检查", "BACKUP_PRUNE": "备份清理",
        "BACKUP_PREFLIGHT": "备份隔离预检",
        "CONFIGURATION": "配置检查", "DESTINATION": "WebDAV 写入验收",
        "CLI_CHECK": "安装只读预检", "LAN_CHECK": "内网只读预检",
        "HTTPS": "HTTPS 入口配置",
        "PROXY_STATUS_SCRIPT": "HTTPS 状态脚本", "LAN_ENTRY": "内网入口检查",
        "WEBDAV_AUTH": "WebDAV 账号认证", "WEBDAV_LIST": "WebDAV 目标目录访问",
        "WEBDAV": "WebDAV 账号与目录检查", "WEBDAV_WRITE": "WebDAV 测试文件写入",
        "WEBDAV_SIZE": "WebDAV 临时文件大小复验", "UPLOAD": "文件上传与大小复验",
        "WEBDAV_MOVE": "WebDAV 改名与最终文件复验", "RENAME": "文件改名检查",
        "WEBDAV_DELETE": "WebDAV 测试文件删除检查", "DELETE": "临时文件清理",
    }
    label = labels.get(key)
    status = re.split(r"[；:：]", value, maxsplit=1)[0]
    states = {
        "OK": "通过", "SUCCESS": "通过", "FAILED": "未通过", "MISMATCH": "未通过（与预期不一致）",
        "MISMATCH_KEYS": "未通过（配置字段不一致）", "healthy": "通过", "unhealthy": "未通过",
        "starting": "启动中", "exited": "已停止", "missing": "未找到", "STOPPED": "已停止",
        "UNKNOWN": "未核实", "unknown": "未核实", "PRESERVED": "已保留原配置",
        "APPLY_REQUESTED": "已请求应用新配置",
    }
    if label is None or status not in states:
        return "[待核对] 收到未识别的检查结果，请查看诊断报告。"
    prefix = "[错误] " if status in {"FAILED", "MISMATCH", "MISMATCH_KEYS", "unhealthy"} else ""
    suffix = "（不代表部署或转存验收）" if key in {"CLI_CHECK", "LAN_CHECK"} else ""
    if key == "DESTINATION" and status == "FAILED" and ":" in value:
        suffix += "；" + value.partition(":")[2].strip()
    return prefix + label + "：" + states[status] + suffix


class InstallerLog:
    def __init__(self, log: SafeLog, *, friendly: bool = True) -> None:
        self.log = log
        self.friendly = friendly
        self.operation: OperationReport | None = None
        self.cli: dict | None = None

    def register(self, config: Any) -> None:
        self.log.register(config)

    def clean(self, text: str) -> str:
        return self.log.clean(text)

    def __call__(self, text: str) -> None:
        # Never alter session.run's returned output: machine completion markers
        # remain mandatory even when the interactive presentation is Chinese.
        lines = []
        for line in text.splitlines():
            if self.operation is not None:
                previous_alerts = self.operation.alerts.copy()
                kind, key, explanation = self.operation.observe_line(line)
                if not line.startswith("TGCLOUD_") and kind:
                    line = "[" + kind + "] " + line + ("\n       " + explanation if explanation and key not in previous_alerts else "")
            if not self.friendly:
                lines.append(line)
                continue
            if line.startswith("正式 Release："):
                line = line.split("；", 1)[0].replace("正式 Release：", "正式稳定版本：")
            elif line.startswith("TGCLOUD_CLI_RESULT=BASE_HTTPS_OK"):
                line = "基础安装与 HTTPS 检查通过；WebDAV 和真实转存以单独验收为准。\n下次管理请运行：tgcloud"
            elif line.startswith("TGCLOUD_LAN_RESULT=BASE_LAN_OK"):
                line = "基础安装与内网入口检查通过；WebDAV 和真实转存以单独验收为准。\n下次管理请运行：tgcloud"
            elif re.match(r"TGCLOUD_(?:CLI|LAN)_RESULT=", line):
                label, _, detail = line.partition("；")
                translations = {"NO_CHANGE": "当前无需变更", "CANCELLED": "已取消", "INTERRUPTED": "操作中断"}
                key = label.split("=", 1)[1]
                failure = label.replace("TGCLOUD_CLI_RESULT=FAILED：", "操作失败：").replace("TGCLOUD_LAN_RESULT=FAILED：", "操作失败：")
                line = translations.get(key, failure if key.startswith("FAILED：") else "[待核对] 操作结果未识别，请查看诊断报告。") + ("；" + detail if detail else "")
                if key.startswith("FAILED"):
                    line = "[错误] " + line
            elif line.startswith("TGCLOUD_CLI_WEBDAV=NOT_RUN"):
                line = "WebDAV 验收已跳过，可稍后运行 tgcloud 进行验收。"
            elif line.startswith("TGCLOUD_CLI_WEBDAV=OK"):
                line = "WebDAV 写入与大小复验通过；请在云存储官方客户端确认最终文件。"
            elif line.startswith("TGCLOUD_CLI_BASE_HTTPS=OK"):
                line = "HTTPS 管理入口本机检查通过；公网访问仍需外部网络检查。"
            elif line.startswith("TGCLOUD_"):
                line = friendly_marker(line)
            lines.append(line)
        rendered = "\n".join(lines)
        # Classify the original evidence, then redact before any display wrapping.
        self.log(terminal_text(self.log.clean(rendered)) if self.friendly else rendered)


def choose_numbered(
    ui: Any,
    log: Callable[[str], None],
    title: str,
    choices: tuple[tuple[str, str], ...],
    *,
    default: str = "",
    exit_label: str = "退出",
) -> str:
    if title:
        log(title)
    numbers = {}
    for index, (key, label) in enumerate(choices, 1):
        numbers[str(index)] = key
    log(numbered_menu((*((index, label) for index, (_, label) in enumerate(choices, 1)), (0, exit_label))))

    def selected(value: str) -> str:
        value = value.strip()
        if value == "0":
            return ""
        if value in numbers:
            return numbers[value]
        if value in numbers.values():
            return value  # Existing interactive names remain accepted.
        raise ValueError("请选择菜单中的序号。")

    prompt = "输入序号" + (f"（回车默认为 {default}）" if default else "")
    return ui.ask(prompt, default=default, validate=selected)
