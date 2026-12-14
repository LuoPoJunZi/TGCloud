"""Strict metadata and deterministic, single-hop external Nginx rendering.

Only the standard library is used. Downloaded Nginx configuration is data, never
Python or shell code. Ambiguous include contexts are rejected, not guessed.
"""
from __future__ import annotations

import fnmatch
import json
import re
import shlex
from collections.abc import Iterator
from typing import Any

from tgcloud.deployment.proxy import webdav_nginx

from .rendering import render_bootstrap_conf, render_route_conf
from .validation import (
    EDITION_BACKEND_PORTS,
    HEX,  # noqa: F401 - re-exported for callers importing from external_config
    NAME,  # noqa: F401 - re-exported for callers importing from external_config
    OWNER,
    PREFIX,  # noqa: F401 - re-exported for callers importing from external_config
    absolute_path,
    checksum,
    identifier,
    validate_domain,
    validate_entry,  # noqa: F401 - re-exported for callers importing from external_config
)


def configuration_files(dump: str) -> dict[str, str]:
    if len(dump.encode()) > 4 * 1024 * 1024:
        raise ValueError("Nginx 配置输出超过安全上限。")
    result = {}
    current = None
    for line in dump.splitlines():
        match = re.fullmatch(r"# configuration file (/[A-Za-z0-9_./-]+):", line)
        if match:
            current = absolute_path(match[1])
            if current in result:
                raise ValueError("重复的 Nginx 配置来源。")
            result[current] = ""
        elif current:
            result[current] += line + "\n"
    if not result:
        raise ValueError("无法识别 nginx -T 配置入口；仅支持标准配置输出。")
    return result


def directives(text: str) -> Iterator[tuple[tuple[str, ...], tuple[str, ...]]]:
    """Yield (context, statement); fail closed on unsupported/ambiguous syntax."""
    lexer = shlex.shlex(text, posix=True, punctuation_chars="{};")
    lexer.whitespace_split = True
    lexer.commenters = "#"
    stack, statement = [], []
    tokens = (part for token in lexer for part in (list(token) if re.fullmatch(r"[{};]+", token) else [token]))
    for lexeme in tokens:
        if lexeme in {"{", "}", ";"}:
            if lexeme == "{":
                if not statement:
                    raise ValueError("Nginx 配置块无法解析。")
                yield tuple(stack), tuple(statement + ["{"])
                stack.append(statement[0])
            elif lexeme == "}":
                if statement or not stack:
                    raise ValueError("Nginx 配置上下文无法解析。")
                stack.pop()
            elif statement:
                yield tuple(stack), tuple(statement)
            statement = []
        else:
            statement.append(lexeme)
    if stack or statement:
        raise ValueError("Nginx 配置不完整。")


def http_includes(files: dict[str, str]) -> tuple[str, ...]:
    main = next(iter(files))
    result = []

    def visit(path: str, inherited: tuple[str, ...], chain: tuple[str, ...]):
        if path in chain or len(chain) > 16:
            raise ValueError("Nginx include 循环或层级过深。")
        for context, words in directives(files[path]):
            context = inherited + context
            if words[0] != "include" or len(words) != 2:
                continue
            pattern = words[1]
            if not pattern.startswith("/"):
                raise ValueError("相对 include 不支持自动写入；请使用配置导出。")
            if pattern.endswith("/*.conf") and context == ("http",):
                result.append(pattern[:-7])
            for name in files:
                if fnmatch.fnmatchcase(name, pattern):
                    visit(name, context, (*chain, path))
    visit(main, (), ())
    return tuple(sorted(set(result)))


def conflicting_names(files: dict[str, str], domain: str, owned: set[str]) -> tuple[str, ...]:
    result = []
    for path, content in files.items():
        if path in owned:
            continue
        for _, words in directives(content):
            if words[0] != "server_name":
                continue
            for name in words[1:]:
                name = name.lower()
                if (name == domain or (name.startswith(".") and (domain == name[1:] or domain.endswith(name)))
                        or ("*" in name and fnmatch.fnmatchcase(domain, name)) or name.startswith("~")):
                    result.append(path)
    return tuple(sorted(set(result)))


def global_digest(files: dict[str, str], owned: set[str]) -> str:
    material = {path: value for path, value in files.items() if path not in owned}
    return checksum(json.dumps(material, sort_keys=True).encode())


def compose_network(text: str, edition: str, network: str) -> str:
    """Transform only our official template, never an external Compose file."""
    identifier(network)
    if edition not in EDITION_BACKEND_PORTS:
        raise ValueError("未知实例。")
    own = "tgcloud-" + edition + "-net"
    marker = "    networks:\n      - " + own + "\n"
    if text.count(marker) != 2 or "tgcloud-external-entry" in text:
        raise ValueError("网关 Compose 不符合受管模板，停止网络修改。")
    return text.replace(marker, marker + "      - tgcloud-external-entry\n", 1) + (
        "\n  tgcloud-external-entry:\n    external: true\n    name: " + network + "\n"
    )


def render_route(route: Any, entry: dict[str, Any], *, bootstrap: bool = False) -> str:
    """Reuse existing DAV policy; replace only owned endpoint/resource values."""
    domain = route.domain if hasattr(route, "domain") else route["domain"]
    port = route.backend_port if hasattr(route, "backend_port") else route["backend_port"]
    domain = validate_domain(domain)
    asset = entry["mount"]["conf_dir"] + "/tgcloud-assets"
    if bootstrap:
        return "# " + OWNER + "\n" + render_bootstrap_conf(domain).replace("/var/www/certbot", asset + "/webroot")
    if isinstance(route, dict):
        text = webdav_nginx.render_route(route).replace("/etc/nginx/external-auth", asset + "/auth")
        edition = route["edition"]
    else:
        text, edition = render_route_conf(route), route.edition
    cert = entry["certificates"][domain]
    text = text.replace("/var/www/certbot", asset + "/webroot")
    text = text.replace(f"/etc/letsencrypt/live/{domain}/fullchain.pem", cert["chain"])
    text = text.replace(f"/etc/letsencrypt/live/{domain}/privkey.pem", cert["key"])
    # Do not depend on variables defined by someone else's global nginx.conf.
    text = text.replace("$connection_upgrade", '"upgrade"')
    text = text.replace("proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;", "proxy_set_header X-Forwarded-For $remote_addr;")
    text = text.replace("ssl_session_cache shared:TGCloudTLS:10m;", "ssl_session_cache off;")
    if entry["network"]["mode"] == "bridge":
        backend = "tgcloud-" + edition
        # Variable upstreams use Docker DNS again after backend recreation.
        token = "$tgcloud_" + edition + "_backend"
        text = text.replace("proxy_pass http://127.0.0.1:" + str(port), "proxy_pass http://" + token)
        # A variable URI must explicitly preserve the request URI.
        text = text.replace("proxy_pass http://" + token + ";", "proxy_pass http://" + token + "$request_uri;")
        text = text.replace("    server_name " + domain + ";", "    server_name " + domain + ";\n    resolver 127.0.0.11 valid=10s ipv6=off;\n    set " + token + " " + backend + ":" + str(port) + ";")
    return "# " + OWNER + "\n" + text
