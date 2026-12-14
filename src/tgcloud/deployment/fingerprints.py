"""Recursive code identity shared by TGCloud deployment and its container."""
from __future__ import annotations

import argparse
import hashlib
import os
import stat
from pathlib import Path

V2_PREFIX = "tgcloud-code-v2:sha256:"


def source_files(root: Path) -> tuple[Path, ...]:
    root = root.resolve()
    if not root.is_dir():
        raise ValueError("managed source directory missing")
    paths: list[Path] = []
    stack = [root]
    while stack:
        current = stack.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                entry_path = Path(entry.path)
                if entry.is_symlink() or entry_path.is_symlink():
                    raise ValueError("managed source contains links")
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0):
                    raise ValueError("managed source contains links")
                if stat.S_ISDIR(info.st_mode):
                    if entry_path.suffix == ".py":
                        raise ValueError("managed source is not a regular file")
                    stack.append(entry_path)
                elif entry_path.suffix == ".py":
                    if not stat.S_ISREG(info.st_mode):
                        raise ValueError("managed source is not a regular file")
                    paths.append(entry_path)
    if not paths:
        raise ValueError("managed source is empty")
    return tuple(sorted(paths, key=lambda path: path.relative_to(root).as_posix()))


def fingerprint(root: Path) -> str:
    if root.is_symlink() or root.absolute() != root.resolve():
        raise ValueError("managed source root contains links")
    root = root.resolve()
    paths = source_files(root)
    manifest = "".join(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  app/{path.relative_to(root).as_posix()}\n"
                       for path in paths)
    value = hashlib.sha256(manifest.encode("utf-8")).hexdigest()
    return V2_PREFIX + value


def deployed_fingerprint(app: Path) -> str:
    current = app / "tgcloud/deployment/fingerprints.py"
    if not current.is_file():
        raise ValueError("TGCloud code identity marker missing")
    return fingerprint(app)


def code_fingerprint() -> str:
    return fingerprint(Path(__file__).resolve().parents[2])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only recursive managed code fingerprint")
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args(argv)
    print(fingerprint(args.root))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
