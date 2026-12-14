"""Offline, single-Edition VPS management entrypoint built on ManagementBase."""
from __future__ import annotations

import argparse
import json
import os
import subprocess  # nosec B404
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from tgcloud.deployment import (
    host_cli,
    local_source,
    preflight,
    runtime,
)
from tgcloud.deployment.host import LocalSession, SafeLog
from tgcloud.deployment.lifecycle import lan as lan_installer
from tgcloud.deployment.lifecycle import uninstall  # noqa: F401 - shared module alias for CLI tests
from tgcloud.deployment.lifecycle.management import (  # noqa: F401 - re-exported menu schema
    MENU,
    MENU_ACTIONS,
    MENU_ITEMS,
    SUBMENU_GROUPS,
    ManagementBase,
)
from tgcloud.deployment.profiles import PRODUCTS
from tgcloud.deployment.ui import choose, terminal
from tgcloud.deployment.ui.presentation import (  # noqa: F401 - re-exported presentation helpers
    InstallerLog,
    numbered_menu,
    page_heading,
    terminal_report,
)

SOURCE_ROOT = Path(__file__).resolve().parents[3]


class Management(ManagementBase):
    def external_webdav(self, instance: Any) -> None:
        from tgcloud.addons.external_webdav.entry import open_menu
        open_menu(self.recheck(instance), self.ui, self.log)

    def upgrade(self, instance: Any) -> None:
        self.heading("实例安装升级", instance)
        saved = self.mode(instance)
        if not instance.present:
            if self.mode_hint:
                use_lan = self.mode_hint == "lan"
            else:
                self.log("公网模式使用 HTTPS 域名，内网模式使用 HTTP 地址。\n"
                         + numbered_menu(((1, "公网域名模式"), (2, "可信内网模式"), (0, "返回上级"))))
                selected = choose(self.ui, "安装模式", ("0", "1", "2"))
                if selected == "0":
                    return
                use_lan = selected == "2"
        else:
            use_lan = bool(saved)
        source = Path(self.source_dir) if self.source_dir is not None else SOURCE_ROOT
        try:
            if not source.is_absolute() or source.resolve() != source:
                raise ValueError("源码目录必须是不经过链接的绝对路径")
            # Derive the default from the running installer, never cwd or an
            # inherited environment variable. Inspect bytes without executing
            # candidate modules; the installer snapshots them again later.
            local_source.content(source)
        except (ValueError, OSError, SyntaxError, UnicodeError) as from_source:
            raise ValueError("当前路径不包含完整 TGCloud 安装源码；请在完整源码目录运行 sudo bash install.sh，"
                             "内网使用 sudo bash install.sh --lan；也可使用 tgcloud manage --source-dir /absolute/TGCloud 指定完整源码") from from_source
        self.log("TGCloud 安装文件已准备就绪。")
        arguments = ["--edition", self.product.key, "--source-dir", str(source)]
        if use_lan:
            if instance.directory != Path(self.product.install_dir):
                raise ValueError("内网安装仅支持标准实例目录，不隐式搬迁")
            result = lan_installer.main(arguments, friendly=True)
        else:
            from tgcloud.cli import vps
            result = vps.main([*arguments, "--install-dir", str(instance.directory)], friendly=True)
        if result:
            raise RuntimeError("安装/升级未完成，请核对结果后重试")


def _has_interactive_tty() -> bool:
    if os.name != "posix" or not sys.stdin.isatty() or not sys.stdout.isatty():
        return False
    try:
        with open("/dev/tty", "rb+", buffering=0) as tty:
            return tty.isatty()
    except OSError:
        return False


def _go_menu_proxy_compatible(state_path: Path | None = None) -> bool:
    """Keep v2 (external WebDAV) and v3 (external Docker Nginx) hosts on Python menu by default."""
    path = state_path or Path("/opt/tgcloud-proxy/state/domains.json")
    try:
        if not path.exists() and not path.is_symlink():
            return True
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
            return False
        data = json.loads(path.read_text(encoding="utf-8"))
        return isinstance(data, dict) and data.get("version") == 1
    except (OSError, ValueError):
        return False


def main(argv: Sequence[str] | None = None, *, mode_hint: str | None = None) -> int:
    parser = argparse.ArgumentParser(description="TGCloud 本地管理；仅 CloudDrive2，安装及升级使用完整本地源码")
    parser.add_argument("--edition", choices=tuple(PRODUCTS), default="clouddrive2")
    parser.add_argument("--install-dir", help="指定已核验的单实例自定义目录")
    parser.add_argument("--source-dir", type=Path, help="显式指定完整安装源码；默认识别当前安装脚本所在源码目录")
    menu_group = parser.add_mutually_exclusive_group()
    menu_group.add_argument("--go-menu", action="store_true", help="强制使用原生 Go 宿主管理菜单")
    menu_group.add_argument("--py-menu", action="store_true", help="强制使用 Python 兼容管理菜单")
    args = parser.parse_args(argv)
    from tgcloud.cli.wiring import ensure_host_plugins
    ensure_host_plugins()
    prefer_go = args.go_menu or (
        not args.py_menu
        and os.environ.get("TGCLOUD_PY_MENU") != "1"
        and sys.platform == "linux"
        and mode_hint is None
        and args.source_dir is None
        and _has_interactive_tty()
        and _go_menu_proxy_compatible()
    )
    if prefer_go:
        tool = runtime.installed_host_cli()
        if tool is not None and host_cli.supports("menu", executable=tool):
            menu_args = ["menu"]
            if args.install_dir:
                menu_args.extend(["--install-dir", args.install_dir])
            if os.name == "posix":
                os.execv(str(tool), [str(tool), *menu_args])  # nosec B606
            return subprocess.run([str(tool), *menu_args], check=False).returncode  # nosec B603
    log, ui = InstallerLog(SafeLog()), None
    started = False
    try:
        preflight.validate_host()
        if mode_hint not in {None, "public", "lan"}:
            raise ValueError("不支持的安装模式")
        source = Path(__file__).resolve().parents[3]
        if (source / "installation.json").exists():
            runtime.verify(source)
        ui = terminal.Terminal()
        ui.friendly = True
        key = args.edition
        manager = Management(PRODUCTS[key], LocalSession(log), log, ui, args.install_dir,
                             mode_hint=mode_hint, source_dir=args.source_dir, use_host_cli=True)
        started = True
        return manager.run()
    except (KeyboardInterrupt, EOFError):
        log("已退出本地管理；中断的变更请重新检查状态，不假定已经回退。")
        return 130
    except (ValueError, RuntimeError, OSError, json.JSONDecodeError) as exc:
        log(("本次操作未完成：" if started else "本地管理未启动：") + str(exc))
        return 1
    except Exception:  # noqa: BLE001 - never expose a configuration traceback
        log("本地管理操作异常；未输出配置或凭据，请核对实例状态。")
        return 1
    finally:
        if ui is not None:
            ui.close()
