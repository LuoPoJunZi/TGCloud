"""Lazy Linux command dispatch; importing/help needs only the standard library."""
from __future__ import annotations

import argparse
import signal
import sys

from tgcloud.deployment.ui import interrupted


def main(argv: list[str] | None = None) -> int:
    from tgcloud.cli.wiring import ensure_host_plugins
    from tgcloud.version import VERSION

    parser = argparse.ArgumentParser(prog="tgcloud", description="TGCloud Linux 安装与维护入口")
    parser.add_argument("--version", action="version", version="TGCloud CLI v" + VERSION)
    parser.add_argument("command", choices=("install", "lan", "uninstall", "webdav", "manage", "compose", "proxy", "naming-preview", "listen"), nargs="?", default="manage")
    # Leave every existing Edition-specific option to its original parser.
    arguments = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(arguments[:1])
    remaining = arguments[1:]
    signal.signal(signal.SIGTERM, interrupted)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, interrupted)
    ensure_host_plugins()
    if args.command in {"install", "lan"} and not remaining:
        from .management import main as management
        return management([], mode_hint="public" if args.command == "install" else "lan")
    if args.command == "compose":
        from tgcloud.compose.management import main as operation
    elif args.command == "listen":
        from tgcloud.deployment.ops.listening import main as operation
    elif args.command == "naming-preview":
        from .naming import main as operation
    elif args.command == "proxy":
        from .proxy import main as operation
    elif args.command == "install":
        from .vps import main as operation
    elif args.command == "lan":
        from tgcloud.deployment.lifecycle.lan import main as operation
    elif args.command == "webdav":
        from tgcloud.addons.external_webdav.cli import main as operation
    elif args.command == "manage":
        from .management import main as operation
    else:
        from tgcloud.deployment.lifecycle.uninstall import main as operation
    return operation(remaining)
