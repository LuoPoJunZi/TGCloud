"""AST-based layered architecture and acyclic dependency enforcement."""
from __future__ import annotations

import ast
import collections
import os
import subprocess
import sys
import unittest
from pathlib import Path

from tests.fixtures import ROOT

SRC_ROOT = ROOT / "src" / "tgcloud"

ALLOWED_DEPENDENCIES: dict[str, set[str]] = {
    "version": set(),
    "config": {"version"},
    "domain": {"version", "config"},
    "persistence": {"version", "config", "domain"},
    "storage": {"version", "config", "domain", "persistence"},
    "monitoring": {"version", "config", "domain", "persistence"},
    "listening": {"version", "config", "domain", "persistence", "monitoring"},
    "transfer": {"version", "config", "domain", "persistence", "storage", "monitoring", "listening"},
    "telegram": {"version", "config", "domain", "persistence", "monitoring", "listening", "transfer"},
    "deployment": {"version", "config", "domain", "persistence"},
    "addons": {"version", "config", "deployment"},
    "compose": {"version", "config", "domain", "persistence", "deployment", "addons"},
    "cli": {"version", "config", "domain", "persistence", "deployment", "addons", "compose"},
    "<root>": {"version", "config", "domain", "persistence", "storage", "monitoring", "listening", "transfer", "telegram"},
}

BOT_PACKAGES = {"domain", "persistence", "storage", "monitoring", "listening", "transfer", "telegram"}
BOT_RUNTIME_PACKAGES = {"storage", "monitoring", "listening", "transfer", "telegram"}
HOST_PACKAGES = {"deployment", "addons", "compose", "cli"}
COMPOSITION_ROOTS = {"cli", "<root>"}

DEPLOYMENT_ROOT = SRC_ROOT / "deployment"
ALLOWED_DEPLOYMENT_DEPENDENCIES: dict[str, set[str]] = {
    "<dep_root>": set(),
    "ui": {"<dep_root>"},
    "proxy": {"<dep_root>", "ui"},
    "ops": {"<dep_root>", "ui", "proxy"},
    "lifecycle": {"<dep_root>", "ui", "proxy", "ops"},
    "<dep_uninstall_shim>": {"lifecycle"},
}


def _source_node(path: Path) -> str:
    rel = path.relative_to(SRC_ROOT).parts
    if len(rel) == 1:
        if path.stem in {"version", "config"}:
            return path.stem
        return "<root>"
    return rel[0]


def _target_node(module: str) -> str | None:
    if module == "tgcloud":
        return "<root>"
    if not module.startswith("tgcloud."):
        return None
    parts = module.split(".")
    if parts[1] in {"version", "config"}:
        return parts[1]
    if len(parts) == 2:
        if (SRC_ROOT / f"{parts[1]}.py").is_file() and not (SRC_ROOT / parts[1]).is_dir():
            return "<root>"
        return parts[1]
    return parts[1]


def _collect_edges() -> tuple[dict[str, set[str]], list[str]]:
    edges: dict[str, set[str]] = collections.defaultdict(set)
    edge_locations: list[str] = []
    for py in sorted(SRC_ROOT.rglob("*.py")):
        src = _source_node(py)
        edges.setdefault(src, set())
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        rel_dir_parts = list(py.relative_to(SRC_ROOT).parts[:-1])
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    dst = _target_node(alias.name)
                    if dst and dst != src:
                        edges[src].add(dst)
                        edge_locations.append(f"{py.relative_to(ROOT).as_posix()}:{node.lineno}: {src} -> {dst} ({alias.name})")
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if node.level > 0:
                    up = node.level - 1
                    base_parts = rel_dir_parts[: len(rel_dir_parts) - up] if up <= len(rel_dir_parts) else []
                    prefix = "tgcloud" + ("." + ".".join(base_parts) if base_parts else "")
                    module = f"{prefix}.{module}" if module else prefix
                dst = _target_node(module)
                if dst and dst != src:
                    edges[src].add(dst)
                    edge_locations.append(f"{py.relative_to(ROOT).as_posix()}:{node.lineno}: {src} -> {dst} ({module})")
                if module == "tgcloud":
                    for alias in node.names:
                        sub_dst = _target_node(f"tgcloud.{alias.name}")
                        if sub_dst and sub_dst != src:
                            edges[src].add(sub_dst)
                            edge_locations.append(
                                f"{py.relative_to(ROOT).as_posix()}:{node.lineno}: {src} -> {sub_dst} (tgcloud.{alias.name})"
                            )
    return edges, edge_locations


def _find_sccs(edges: dict[str, set[str]]) -> list[list[str]]:
    nodes = sorted(set(edges) | {dst for targets in edges.values() for dst in targets})
    index: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []
    counter = 0

    def strongconnect(node: str) -> None:
        nonlocal counter
        index[node] = lowlink[node] = counter
        counter += 1
        stack.append(node)
        on_stack.add(node)
        for neighbor in sorted(edges.get(node, ())):
            if neighbor not in index:
                strongconnect(neighbor)
                lowlink[node] = min(lowlink[node], lowlink[neighbor])
            elif neighbor in on_stack:
                lowlink[node] = min(lowlink[node], index[neighbor])
        if lowlink[node] == index[node]:
            component = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == node:
                    break
            if len(component) > 1:
                sccs.append(sorted(component))

    for node in nodes:
        if node not in index:
            strongconnect(node)
    return sccs


class ArchitectureLayersTests(unittest.TestCase):
    def test_no_cross_package_cycles(self):
        edges, _ = _collect_edges()
        self.assertEqual(_find_sccs(edges), [])

    def test_strict_unidirectional_layer_boundaries(self):
        edges, locations = _collect_edges()
        self.assertEqual(set(edges) - set(ALLOWED_DEPENDENCIES), set())
        violations = [
            item
            for src, targets in sorted(edges.items())
            for dst in sorted(targets)
            if dst not in ALLOWED_DEPENDENCIES[src]
            for item in locations
            if f": {src} -> {dst} " in item
        ]
        self.assertEqual(violations, [])

    def test_composition_roots_have_zero_incoming_edges(self):
        edges, locations = _collect_edges()
        incoming = [
            item
            for src, targets in sorted(edges.items())
            for dst in sorted(targets)
            if dst in COMPOSITION_ROOTS
            for item in locations
            if f": {src} -> {dst} " in item
        ]
        self.assertEqual(incoming, [])

    def test_bot_and_host_isolation(self):
        edges, _ = _collect_edges()
        bot_to_host = {
            (src, dst)
            for src in BOT_PACKAGES
            for dst in edges.get(src, ())
            if dst in HOST_PACKAGES
        }
        host_to_bot_runtime = {
            (src, dst)
            for src in HOST_PACKAGES
            for dst in edges.get(src, ())
            if dst in BOT_RUNTIME_PACKAGES
        }
        self.assertEqual(bot_to_host, set())
        self.assertEqual(host_to_bot_runtime, set())


def _deployment_source_node(path: Path) -> str:
    rel = path.relative_to(DEPLOYMENT_ROOT).parts
    if len(rel) == 1:
        return "<dep_uninstall_shim>" if path.name == "uninstall.py" else "<dep_root>"
    return rel[0]


def _deployment_target_node(module: str) -> str | None:
    if module == "tgcloud.deployment":
        return "<dep_root>"
    if not module.startswith("tgcloud.deployment."):
        return None
    parts = module.split(".")
    if parts[2] == "uninstall" and len(parts) == 3:
        return "<dep_uninstall_shim>"
    if (DEPLOYMENT_ROOT / parts[2]).is_dir():
        return parts[2]
    return "<dep_root>"


def _collect_deployment_edges() -> tuple[dict[str, set[str]], list[str]]:
    edges: dict[str, set[str]] = collections.defaultdict(set)
    edge_locations: list[str] = []
    for py in sorted(DEPLOYMENT_ROOT.rglob("*.py")):
        src = _deployment_source_node(py)
        edges.setdefault(src, set())
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        rel_dir_parts = list(py.relative_to(SRC_ROOT).parts[:-1])
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    dst = _deployment_target_node(alias.name)
                    if dst and dst != src:
                        edges[src].add(dst)
                        edge_locations.append(
                            f"{py.relative_to(ROOT).as_posix()}:{node.lineno}: {src} -> {dst} ({alias.name})"
                        )
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if node.level > 0:
                    up = node.level - 1
                    base_parts = rel_dir_parts[: len(rel_dir_parts) - up] if up <= len(rel_dir_parts) else []
                    prefix = "tgcloud" + ("." + ".".join(base_parts) if base_parts else "")
                    module = f"{prefix}.{module}" if module else prefix
                dst = _deployment_target_node(module)
                if dst and dst != src:
                    edges[src].add(dst)
                    edge_locations.append(
                        f"{py.relative_to(ROOT).as_posix()}:{node.lineno}: {src} -> {dst} ({module})"
                    )
                if module == "tgcloud.deployment":
                    for alias in node.names:
                        sub_dst = _deployment_target_node(f"tgcloud.deployment.{alias.name}")
                        if sub_dst and sub_dst != src:
                            edges[src].add(sub_dst)
                            edge_locations.append(
                                f"{py.relative_to(ROOT).as_posix()}:{node.lineno}: {src} -> {sub_dst} (tgcloud.deployment.{alias.name})"
                            )
    return edges, edge_locations


class DeploymentInternalLayersTests(unittest.TestCase):
    def test_no_internal_cycles(self):
        edges, _ = _collect_deployment_edges()
        self.assertEqual(_find_sccs(edges), [])

    def test_strict_unidirectional_internal_layers(self):
        edges, locations = _collect_deployment_edges()
        self.assertEqual(set(edges) - set(ALLOWED_DEPLOYMENT_DEPENDENCIES), set())
        violations = [
            item
            for src, targets in sorted(edges.items())
            for dst in sorted(targets)
            if dst not in ALLOWED_DEPLOYMENT_DEPENDENCIES[src]
            for item in locations
            if f": {src} -> {dst} " in item
        ]
        self.assertEqual(violations, [])

    def test_lifecycle_and_shim_have_no_reverse_incoming_edges(self):
        edges, locations = _collect_deployment_edges()
        reverse_to_lifecycle = [
            item
            for src in ("<dep_root>", "ui", "proxy", "ops")
            if "lifecycle" in edges.get(src, ())
            for item in locations
            if f": {src} -> lifecycle " in item
        ]
        incoming_to_shim = [
            item
            for src, targets in sorted(edges.items())
            if "<dep_uninstall_shim>" in targets
            for item in locations
            if f": {src} -> <dep_uninstall_shim> " in item
        ]
        self.assertEqual(reverse_to_lifecycle, [])
        self.assertEqual(incoming_to_shim, [])


def _collect_package_module_edges(
    package_dir: Path, package_name: str
) -> tuple[dict[str, set[str]], list[str]]:
    modules = {
        path.stem
        for path in package_dir.glob("*.py")
        if path.stem != "__init__"
    }
    edges: dict[str, set[str]] = {name: set() for name in modules}
    locations: list[str] = []
    prefix = package_name + "."
    depth = len(package_name.split("."))
    for path in sorted(package_dir.glob("*.py")):
        src = path.stem
        if src == "__init__":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith(prefix):
                        dst = alias.name.split(".")[depth]
                        if dst in modules and dst != src:
                            edges[src].add(dst)
                            locations.append(
                                f"{path.relative_to(ROOT).as_posix()}:{node.lineno}: {src} -> {dst}"
                            )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if node.level == 1:
                    if mod:
                        dst = mod.split(".")[0]
                        if dst in modules and dst != src:
                            edges[src].add(dst)
                            locations.append(
                                f"{path.relative_to(ROOT).as_posix()}:{node.lineno}: {src} -> {dst}"
                            )
                    else:
                        for alias in node.names:
                            if alias.name in modules and alias.name != src:
                                edges[src].add(alias.name)
                                locations.append(
                                    f"{path.relative_to(ROOT).as_posix()}:{node.lineno}: {src} -> {alias.name}"
                                )
                elif node.level == 0 and mod.startswith(prefix):
                    dst = mod.split(".")[depth]
                    if dst in modules and dst != src:
                        edges[src].add(dst)
                        locations.append(
                            f"{path.relative_to(ROOT).as_posix()}:{node.lineno}: {src} -> {dst}"
                        )
                elif node.level == 0 and mod == package_name:
                    for alias in node.names:
                        if alias.name in modules and alias.name != src:
                            edges[src].add(alias.name)
                            locations.append(
                                f"{path.relative_to(ROOT).as_posix()}:{node.lineno}: {src} -> {alias.name}"
                            )
    return edges, locations


class ProxyModuleLayersTests(unittest.TestCase):
    PROXY_DIR = SRC_ROOT / "deployment" / "proxy"
    PROXY_PKG = "tgcloud.deployment.proxy"
    LOWER_MODULES = frozenset({
        "validation",
        "state",
        "external_config",
        "external_certificates",
        "external_entry",
        "rendering",
        "scripts",
        "certificates",
        "webdav_nginx",
    })

    def test_no_proxy_module_cycles(self):
        edges, _ = _collect_package_module_edges(self.PROXY_DIR, self.PROXY_PKG)
        self.assertEqual(_find_sccs(edges), [])

    def test_proxy_validation_is_leaf(self):
        edges, _ = _collect_package_module_edges(self.PROXY_DIR, self.PROXY_PKG)
        self.assertEqual(edges.get("validation", set()), set())

    def test_proxy_lower_modules_do_not_depend_on_manager(self):
        edges, locations = _collect_package_module_edges(self.PROXY_DIR, self.PROXY_PKG)
        violations = [
            item
            for src in sorted(self.LOWER_MODULES)
            if "manager" in edges.get(src, ())
            for item in locations
            if f": {src} -> manager" in item
        ]
        self.assertEqual(violations, [])


class TelegramModuleLayersTests(unittest.TestCase):
    TELEGRAM_DIR = SRC_ROOT / "telegram"
    TELEGRAM_PKG = "tgcloud.telegram"

    def test_no_telegram_module_cycles(self):
        edges, _ = _collect_package_module_edges(self.TELEGRAM_DIR, self.TELEGRAM_PKG)
        self.assertEqual(_find_sccs(edges), [])

    def test_telegram_formatting_and_views_layering(self):
        edges, _ = _collect_package_module_edges(self.TELEGRAM_DIR, self.TELEGRAM_PKG)
        self.assertTrue(edges.get("formatting", set()) <= {"views"})
        self.assertTrue(edges.get("planning_views", set()) <= {"views", "formatting"})


class AllPackagesModuleAcyclicityTests(unittest.TestCase):
    def test_every_package_has_zero_intra_package_module_cycles(self):
        package_dirs = [SRC_ROOT] + sorted(
            path.parent for path in SRC_ROOT.rglob("__init__.py") if path.parent != SRC_ROOT
        )
        violations: dict[str, list[list[str]]] = {}
        for package_dir in package_dirs:
            pkg_name = ".".join(package_dir.relative_to(SRC_ROOT.parent).parts)
            edges, _ = _collect_package_module_edges(package_dir, pkg_name)
            sccs = _find_sccs(edges)
            if sccs:
                violations[pkg_name] = sccs
        self.assertEqual(violations, {})

    def test_runtime_entry_stays_stdlib_only_at_top_level(self):
        runtime_path = SRC_ROOT / "deployment" / "runtime.py"
        tree = ast.parse(runtime_path.read_text(encoding="utf-8"), filename=str(runtime_path))
        top_level_tgcloud_imports: list[str] = []
        for stmt in tree.body:
            for node in ast.walk(stmt) if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else ():
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "tgcloud" or alias.name.startswith("tgcloud."):
                            top_level_tgcloud_imports.append(f"line {node.lineno}: import {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if node.level > 0 or mod == "tgcloud" or mod.startswith("tgcloud."):
                        top_level_tgcloud_imports.append(f"line {node.lineno}: from {mod}")
        self.assertEqual(top_level_tgcloud_imports, [])


class LocalImportHygieneTests(unittest.TestCase):
    EXEMPT_DISPATCHERS = frozenset({
        "deployment/runtime.py",
        "cli/commands.py",
        "cli/wiring.py",
        "cli/management.py",
        "cli/vps.py",
        "addons/external_webdav/cli.py",
    })
    EXEMPT_TOP_LEVEL_MODULES = frozenset({"fcntl", "termios", "psutil", "telethon"})
    EXEMPT_LOCAL_IMPORTS = frozenset({
        ("compose/runtime.py", "tgcloud.domain.classification"),
        ("listening/account.py", "tgcloud.listening.transport"),
        ("transfer/recovery.py", "tgcloud.listening.service"),
    })

    def test_non_exempt_modules_have_no_legacy_function_local_imports(self):
        violations: list[str] = []

        def visit(node: ast.AST, *, in_func: bool, rel: str) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                in_func = True
            elif in_func and isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top not in self.EXEMPT_TOP_LEVEL_MODULES:
                        violations.append(f"{rel}:{node.lineno}: import {alias.name}")
            elif in_func and isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                top = mod.split(".")[0]
                if not (
                    (node.level == 0 and top in self.EXEMPT_TOP_LEVEL_MODULES)
                    or (node.level == 0 and (rel, mod) in self.EXEMPT_LOCAL_IMPORTS)
                ):
                    violations.append(f"{rel}:{node.lineno}: from {'.' * node.level}{mod}")
            for child in ast.iter_child_nodes(node):
                visit(child, in_func=in_func, rel=rel)

        for py in sorted(SRC_ROOT.rglob("*.py")):
            rel = py.relative_to(SRC_ROOT).as_posix()
            if rel in self.EXEMPT_DISPATCHERS:
                continue
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
            visit(tree, in_func=False, rel=rel)
        self.assertEqual(violations, [])

    def test_offline_cli_modules_import_without_telethon(self):
        script = """
import importlib
import sys

class BlockTelethon:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "telethon" or fullname.startswith("telethon."):
            raise ModuleNotFoundError("No module named 'telethon'", name="telethon")
        return None

sys.meta_path.insert(0, BlockTelethon())
for mod in ("tgcloud.listening.account", "tgcloud.transfer.recovery", "tgcloud.transfer.scheduler", "tgcloud.transfer.upload"):
    importlib.import_module(mod)
print("NO_TELETHON_IMPORTS_OK")
"""
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        result = subprocess.run(
            [sys.executable, "-B", "-c", script],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("NO_TELETHON_IMPORTS_OK", result.stdout)


class TypeAnnotationCoverageTests(unittest.TestCase):
    OPTIONAL_FUTURE_EXEMPT = frozenset({"__init__.py", "__main__.py", "version.py"})

    @staticmethod
    def _has_future_annotations(tree: ast.Module) -> bool:
        return any(
            isinstance(node, ast.ImportFrom)
            and node.module == "__future__"
            and any(alias.name == "annotations" for alias in node.names)
            for node in tree.body
        )

    @staticmethod
    def _is_staticmethod(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        return any(
            isinstance(decorator, ast.Name) and decorator.id == "staticmethod"
            for decorator in node.decorator_list
        )

    def test_all_production_modules_enable_future_annotations(self):
        missing: list[str] = []
        for py in sorted(SRC_ROOT.rglob("*.py")):
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
            has_defs = any(
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                for node in tree.body
            )
            if py.name in self.OPTIONAL_FUTURE_EXEMPT and not has_defs:
                continue
            if not self._has_future_annotations(tree):
                missing.append(py.relative_to(SRC_ROOT).as_posix())
        self.assertEqual(missing, [])

    def test_all_top_level_functions_and_methods_have_complete_annotations(self):
        missing: list[str] = []

        def check_callable(
            rel: str,
            qualname: str,
            node: ast.FunctionDef | ast.AsyncFunctionDef,
            *,
            is_method: bool,
        ) -> None:
            args = list(node.args.posonlyargs) + list(node.args.args) + list(node.args.kwonlyargs)
            if is_method and not self._is_staticmethod(node) and args and args[0].arg in {"self", "cls"}:
                args = args[1:]
            if node.args.vararg is not None:
                args.append(node.args.vararg)
            if node.args.kwarg is not None:
                args.append(node.args.kwarg)
            unannotated = [arg.arg for arg in args if arg.annotation is None]
            if unannotated or node.returns is None:
                missing.append(
                    f"{rel}:{node.lineno} {qualname} (args={unannotated}, return={node.returns is not None})"
                )

        for py in sorted(SRC_ROOT.rglob("*.py")):
            rel = py.relative_to(SRC_ROOT).as_posix()
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    check_callable(rel, node.name, node, is_method=False)
                elif isinstance(node, ast.ClassDef):
                    for member in node.body:
                        if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            check_callable(rel, f"{node.name}.{member.name}", member, is_method=True)
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
