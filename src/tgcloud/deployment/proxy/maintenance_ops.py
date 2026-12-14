"""Backup, pruning, and renewal dry-run operations for DomainProxyManager."""
from __future__ import annotations

import json
import re
import shlex
import uuid
from pathlib import Path

from .certificates import dry_run_cleanup_script, renewal_dry_run_command
from .scripts import (
    command_failure_summary,
    host_tools_check_script,
    proxy_lock_command,
    raise_missing_host_tools,
)
from .state import parse_markers, validate_domain


class _ProxyMaintenanceMixin:
    """Shared proxy archive/backup and certificate renewal maintenance."""

    def _backup_helper(self, action: str, *, archive: str = "", keep: int = 5, plan: str = "") -> dict[str, str]:
        if action not in {"backup", "check", "drill", "list", "prune-preview", "prune"}:
            raise ValueError("未知备份操作。")
        if archive and not re.fullmatch(r"proxy-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}\.tar\.gz", archive):
            raise ValueError("备份文件名无效。")
        if type(keep) is not int or not 1 <= keep <= 50:
            raise ValueError("保留份数必须为 1～50。")
        if action == "prune" and not re.fullmatch(r"[0-9a-f]{64}", plan):
            raise ValueError("请先预览并确认清理计划。")
        code, output = self._run(
            "bash -c " + shlex.quote(host_tools_check_script(("python3", "timeout"))), timeout=15
        )
        raise_missing_host_tools(output)
        if code:
            raise RuntimeError("无法完成共享代理维护的宿主依赖检查。")
        self.log("TGCLOUD_STAGE=PROXY_BACKUP")
        source = Path(__file__).with_name("maintenance.py").read_text(encoding="utf-8")
        remote = self._upload_files({"proxy_maintenance.py": source})
        arguments = [action, "--keep", str(keep)]
        if archive:
            arguments += ["--archive", archive]
        if plan:
            arguments += ["--plan", plan]
        try:
            code, output = self._run(
                "timeout --signal=TERM --kill-after=15s 150s python3 "
                + shlex.quote(remote + "/proxy_maintenance.py") + " " + shlex.join(arguments), timeout=190
            )
            markers = parse_markers(output)
            if code != 0 or markers.get("PROXY_BACKUP") != action.upper().replace("-", "_") + "_OK":
                raise RuntimeError("共享代理备份操作未通过：请核对完整性、磁盘空间及清理计划。源文件或备份清单变化时需重新预览；清理可能部分完成，请刷新清单核对。")
            return markers
        finally:
            try:
                code, _ = self.session.run(f"rm -rf -- {shlex.quote(remote)}", timeout=30)
                if code != 0:
                    self.log("警告：维护临时脚本清理未完成，请恢复连接后检查。")
            except Exception:  # noqa: BLE001 - cleanup must not mask original failure
                self.log("警告：维护连接中断；远端备份操作设有执行时限，请恢复连接后检查。")

    @staticmethod
    def _backup_items(value: object) -> list[dict]:
        if not isinstance(value, list) or len(value) > 500:
            raise RuntimeError("备份清单无法识别。")
        for item in value:
            if (not isinstance(item, dict) or set(item) != {"name", "created_utc", "size_bytes", "integrity"}
                    or not isinstance(item["name"], str)
                    or not re.fullmatch(r"proxy-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}\.tar\.gz", item["name"])
                    or not isinstance(item["created_utc"], str)
                    or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2} UTC", item["created_utc"])
                    or type(item["size_bytes"]) is not int or not 0 <= item["size_bytes"] <= 1024 ** 3
                    or item["integrity"] not in {"OK", "FAILED"}):
                raise RuntimeError("备份清单包含无法识别的数据。")
        return value

    def manage_backups(self, action: str, *, keep: int = 5, plan: str = "") -> dict:
        if action not in {"list", "prune-preview", "prune"}:
            raise ValueError("未知备份管理操作。")
        with self.session.hold_lock(proxy_lock_command(proxy_root=self._proxy_root()), sudo=self.use_sudo):
            markers = self._backup_helper(action, keep=keep, plan=plan)
            try:
                if action == "list":
                    return {"items": self._backup_items(json.loads(markers["PROXY_BACKUP_ITEMS"]))}
                result = json.loads(markers["PROXY_BACKUP_PLAN"])
                if (not isinstance(result, dict) or set(result) != {"keep", "retain", "remove", "plan_id"}
                        or type(result["keep"]) is not int or result["keep"] != keep or not isinstance(result["plan_id"], str)
                        or not re.fullmatch(r"[0-9a-f]{64}", result["plan_id"])
                        or not isinstance(result["retain"], list) or len(result["retain"]) > keep
                        or any(not isinstance(name, str) or not re.fullmatch(r"proxy-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}\.tar\.gz", name) for name in result["retain"])):
                    raise RuntimeError("清理计划无法识别。")
                self._backup_items(result["remove"])
                names = [item["name"] for item in result["remove"]] + result["retain"]
                if len(names) != len(set(names)) or (result["remove"] and not result["retain"]):
                    raise RuntimeError("清理计划必须保留有效备份，且不能包含重复文件。")
                return {"plan": result}
            except (ValueError, KeyError, TypeError) as exc:
                raise RuntimeError("备份管理输出无法识别。") from exc

    def maintenance(self, action: str, *, archive: str = "") -> str:
        adapter = self.external_entry()
        if adapter:
            if action in {"renew", "renew_dry_run"}:
                return adapter.maintain(dry_run=action == "renew_dry_run")
            with self.session.hold_lock(proxy_lock_command(proxy_root=self._proxy_root()), sudo=self.use_sudo):
                if action == "backup":
                    return "外部入口私密元数据／专属站点备份：" + str(adapter.backup(self.read_state())) + "；证书仍保留在原挂载中，不复制其他项目私钥。"
                if action in {"check", "drill"}:
                    return adapter.check_backup(archive=archive, drill=action == "drill")
                raise ValueError("未知的外部入口维护操作。")
        # Explicit local-only maintenance; never restore over running services.
        if action not in {"backup", "check", "drill", "renew_dry_run"}:
            raise ValueError("未知的共享代理维护操作。")
        with self.session.hold_lock(proxy_lock_command(proxy_root=self._proxy_root()), sudo=self.use_sudo):
            state = self.read_state()
            if action == "renew_dry_run":
                item = state["domains"].get(self.product.key)
                if not item:
                    raise RuntimeError("当前实例尚未配置域名，不能演练续期。")
                domain = validate_domain(item["domain"])
                self.log("TGCLOUD_STAGE=RENEW_DRY_RUN")
                task_id = uuid.uuid4().hex
                try:
                    code, output = self._run(renewal_dry_run_command(domain, task_id), timeout=600)
                except Exception:
                    try:
                        cleanup = "cleanup() { " + dry_run_cleanup_script(task_id) + " }; cleanup"
                        cleanup_code, cleanup_output = self._run("bash -c " + shlex.quote(cleanup), timeout=55)
                        if cleanup_code != 0 or parse_markers(cleanup_output).get("PROXY_TASK_CLEANUP") != "OK":
                            self.log("警告：本次维护任务清理未确认，请检查一次性续期容器。")
                    except Exception:  # noqa: BLE001 - disconnected SSH cannot confirm cleanup
                        self.log("警告：连接中断，暂时无法确认维护任务清理；远端任务设有 9 分钟执行时限，请恢复连接后检查。")
                    raise
                if parse_markers(output).get("PROXY_TASK_CLEANUP") != "OK":
                    raise RuntimeError("维护任务清理未确认，请检查本次一次性续期容器；不要重复演练。")
                if code != 0:
                    self.log("续期演练详情（已脱敏）：\n" + command_failure_summary(output))
                    raise RuntimeError("证书续期演练未通过；请检查 ACME 公网连通与 Certbot 日志。")
                return "证书续期演练通过；没有替换正式证书，也不代表长期自动续期已经验收。"
            markers = self._backup_helper(action, archive=archive)
            path = markers.get("PROXY_BACKUP_PATH", "")
            if not re.fullmatch(r"/opt/tgcloud-proxy-backups/proxy-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}\.tar\.gz", path):
                raise RuntimeError("备份输出路径无法识别。")
            title = {"backup": "私密备份及完整性检查通过", "check": "所选/最近备份完整性检查通过", "drill": "所选/最近备份隔离解包与文件校验通过"}[action]
            return f"{title}。\n备份仅保存在 VPS：{path}\n含证书私钥，不要上传至 GitHub。"
