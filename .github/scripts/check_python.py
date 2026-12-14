"""Shared local/CI checks; never build, deploy, or install dependencies."""

from __future__ import annotations

import argparse
import os
import subprocess  # nosec B404
import sys
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CLI_TESTS = (
    "tests.runtime.test_database_paths",
    "tests.deployment.compose.test_compose",
    "tests.deployment.compose.test_compose_access",
    "tests.deployment.compose.test_compose_https",
    "tests.deployment.compose.test_compose_https_bundle",
    "tests.deployment.compose.test_compose_proxy_dependencies",
    "tests.deployment.compose.test_compose_management",
    "tests.deployment.install.test_architecture",
    "tests.deployment.install.test_vps_installer",
    "tests.deployment.install.test_vps_installer_instances",
    "tests.deployment.install.test_lan_installer",
    "tests.deployment.install.test_lan_installer_flows",
    "tests.deployment.install.test_online_installer",
    "tests.deployment.install.test_uninstaller",
    "tests.deployment.proxy.test_proxy_host_compat",
    "tests.repository.test_repository",
    "tests.deployment.install.test_storage_wizard",
    "tests.repository.test_source_release",
    "tests.repository.test_layout_contracts",
    "tests.addons.external_webdav.test_feature",
    "tests.addons.external_webdav.test_feature_runtime",
    "tests.addons.external_webdav.test_http",
    "tests.addons.external_webdav.test_scope",
    "tests.deployment.cli.test_management",
    "tests.deployment.ops.test_family_management",
    "tests.addons.external_webdav.test_users",
    "tests.deployment.proxy.test_external_proxy",
    "tests.deployment.install.test_source_identity",
    "tests.deployment.ops.test_instance_backup",
    "tests.runtime.test_readiness",
    "tests.naming.test_naming_preview",
    "tests.deployment.cli.test_host_bundle",
    "tests.deployment.ops.test_feature_settings",
    "tests.deployment.install.test_install_feedback",
    "tests.deployment.install.test_installer_ui",
    "tests.deployment.cli.test_terminal_layout",
    "tests.deployment.ops.test_container_log_status",
    "tests.bot.test_notifications",
    "tests.deployment.ops.test_diagnostic_report",
    "tests.naming.test_classification",
    "tests.bot.test_member_quotas",
    "tests.runtime.test_progress_metrics",
    "tests.bot.test_listener_observations",
    "tests.deployment.ops.test_restore_rehearsal",
    "tests.deployment.cli.test_management_pages",
    "tests.repository.test_release_preparation",
    "tests.deployment.proxy.test_proxy_rendering",
    "tests.deployment.proxy.test_proxy_certbot_startup",
    "tests.deployment.proxy.test_webdav_entry",
    "tests.deployment.ops.test_listening_host",
    "tests.deployment.proxy.test_webdav_upgrade",
    "tests.deployment.ops.test_listening_login",
    "tests.repository.test_architecture_layers",
)
CLI_PATHS = (
    "src/tgcloud/compose", ".github/scripts/compose_release.py",
    "src/tgcloud/cli", "src/tgcloud/deployment", "src/tgcloud/addons", "src/tgcloud/__init__.py",
    "src/tgcloud/version.py", "src/tgcloud/config.py", "scripts",
    ".github/scripts/check_python.py", ".github/scripts/check_repository.py",
    ".github/scripts/source_release.py",
    "src/tgcloud/domain/naming.py",
    ".github/scripts/maintenance_preflight.py", "src/tgcloud/persistence/rehearsal.py",
    ".github/scripts/prepare_release.py", ".github/scripts/linux_validation.py",
    "src/tgcloud/persistence/backup.py", "src/tgcloud/persistence/bundle.py", "src/tgcloud/persistence/paths.py",
    "src/tgcloud/persistence/private.py", "src/tgcloud/domain/readiness_schema.py",
    "src/tgcloud/monitoring/readiness.py", "src/tgcloud/monitoring/watchdog.py",
    "src/tgcloud/monitoring/progress.py", "src/tgcloud/monitoring/observations.py",
    *(module.replace(".", "/") + ".py" for module in CLI_TESTS if not module.startswith("tests.addons.")),
    "tests/__init__.py",
    "tests/fixtures",
    "tests/addons",
    "tests/integration/test_lan_gateway_docker.py",
)
ARCHITECTURE_TESTS = (
    "tests.repository.test_repository",
    "tests.repository.test_architecture_layers",
    "tests.repository.test_layout_contracts",
    "tests.repository.test_release_preparation",
)
SLOW_TEST_MODULES = frozenset({
    "tests.deployment.proxy.test_webdav_entry",
    "tests.deployment.compose.test_compose_management",
    "tests.repository.test_source_release",
    "tests.addons.external_webdav.test_feature",
    "tests.addons.external_webdav.test_feature_runtime",
    "tests.deployment.compose.test_compose_https_bundle",
    "tests.deployment.proxy.test_webdav_upgrade",
    "tests.deployment.ops.test_restore_rehearsal",
})


def discover_test_modules(scope: str, preset: str = "full", root: Path = ROOT) -> list[str]:
    if preset == "architecture":
        return list(ARCHITECTURE_TESTS)
    if scope == "cli":
        modules = list(CLI_TESTS)
    else:
        tests_dir = root / "tests"
        modules = [
            "tests." + ".".join(path.relative_to(tests_dir).with_suffix("").parts)
            for path in sorted(tests_dir.rglob("test*.py"))
            if "__pycache__" not in path.parts
        ]
    if preset == "fast":
        return [module for module in modules if module not in SLOW_TEST_MODULES]
    return modules


def run_parallel_tests(
    modules: Sequence[str], *, jobs: int, env: dict[str, str], verbose: bool = False,
) -> int:
    total = len(modules)
    if total == 0:
        return 0
    verbosity = ("-v",) if verbose else ()

    def run_one(module: str) -> tuple[str, int, str, str, float]:
        started = time.monotonic()
        command = [sys.executable, "-B", "-m", "unittest", module, *verbosity]
        result = subprocess.run(  # nosec B603
            command, cwd=ROOT, check=False, shell=False, env=env,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        return module, result.returncode, result.stdout, result.stderr, time.monotonic() - started

    failures: list[tuple[str, int, str, str]] = []
    done = 0
    with ThreadPoolExecutor(max_workers=min(jobs, total)) as pool:
        futures = {pool.submit(run_one, module): module for module in modules}
        for future in as_completed(futures):
            done += 1
            module, code, stdout, stderr, elapsed = future.result()
            status = "PASS" if code == 0 else "FAIL"
            print(f"[{done}/{total}] {status} {module} ({elapsed:.1f}s)", flush=True)
            if code != 0:
                failures.append((module, code, stdout, stderr))
    if failures:
        for module, code, stdout, stderr in failures:
            print(f"\n--- FAILED: {module} (exit {code}) ---", file=sys.stderr)
            if stdout.strip():
                print(stdout.rstrip(), file=sys.stderr)
            if stderr.strip():
                print(stderr.rstrip(), file=sys.stderr)
        return failures[0][1]
    return 0


def _test_environment() -> dict[str, str]:
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + environment.get("PYTHONPATH", "")
    return environment


def _run_test_selection(args: argparse.Namespace, environment: dict[str, str]) -> int:
    modules = discover_test_modules(args.scope, args.preset)
    if args.jobs > 1:
        return run_parallel_tests(modules, jobs=args.jobs, env=environment, verbose=args.verbose)
    for module in modules:
        command = [sys.executable, "-B", "-m", "unittest", module, *(["-v"] if args.verbose else [])]
        print("+ " + " ".join(command), flush=True)
        result = subprocess.run(command, cwd=ROOT, check=False, shell=False, env=environment)  # nosec B603
        if result.returncode:
            return result.returncode
    return 0


def source_paths(scope: str) -> tuple[str, ...]:
    if scope == "cli":
        return CLI_PATHS
    return (
        *(path.name for path in sorted(ROOT.glob("*.py"))),
        ".github/scripts", "src", "packaging/compat", "scripts", "tests",
    )


def commands(task: str, scope: str) -> list[list[str]]:
    tasks = ("repository", "test", "lint", "compile") if task == "all" else (task,)
    result: list[list[str]] = []
    for selected in tasks:
        if selected == "repository":
            result.append([sys.executable, "-B", ".github/scripts/check_repository.py"])
        elif selected == "test":
            unittest = [sys.executable, "-B", "-m", "unittest"]
            if scope == "cli":
                result.extend([*unittest, module, "-v"] for module in CLI_TESTS)
            else:
                result.append([*unittest, "discover", "-s", "tests", "-t", ".", "-p", "test*.py", "-v"])
        elif selected == "lint":
            paths = CLI_PATHS if scope == "cli" else (".",)
            result.append([sys.executable, "-m", "ruff", "check", *paths])
        elif selected == "compile":
            # Keep development bytecode out of the payload/PyInstaller inputs.
            result.append([
                sys.executable, "-X", f"pycache_prefix={ROOT / 'build/check-pycache'}",
                "-m", "compileall", "-q", *source_paths(scope),
            ])
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", choices=("all", "repository", "test", "lint", "compile"))
    parser.add_argument("--scope", choices=("all", "cli"), default="all")
    parser.add_argument("-j", "--jobs", type=int, default=1, help="parallel worker count for test execution")
    parser.add_argument("--preset", choices=("full", "fast", "architecture"), default="full")
    parser.add_argument("-v", "--verbose", action="store_true", help="pass -v when running preset or parallel tests")
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error("--jobs must be >= 1")
    environment = _test_environment()
    if args.jobs == 1 and args.preset == "full":
        for command in commands(args.task, args.scope):
            print("+ " + " ".join(command), flush=True)
            # Commands use the current Python, fixed module names and validated choices;
            # no user-provided command text is executed by a shell.
            result = subprocess.run(command, cwd=ROOT, check=False, shell=False, env=environment)  # nosec B603
            if result.returncode:
                return result.returncode
        return 0
    selected_tasks = ("repository", "test", "lint", "compile") if args.task == "all" else (args.task,)
    for selected in selected_tasks:
        if selected == "test":
            code = _run_test_selection(args, environment)
            if code:
                return code
        else:
            for command in commands(selected, args.scope):
                print("+ " + " ".join(command), flush=True)
                result = subprocess.run(command, cwd=ROOT, check=False, shell=False, env=environment)  # nosec B603
                if result.returncode:
                    return result.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
