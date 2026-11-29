"""Keep the newest three stable GitHub releases after a successful publication."""

from __future__ import annotations

import json
import os
import subprocess
import sys

from release_metadata import TAG


def retain_stable_releases(repository: str, published_tag: str) -> None:
    pages = json.loads(subprocess.check_output(
        ["gh", "api", "--paginate", "--slurp", f"repos/{repository}/releases?per_page=100"],
        encoding="utf-8",
    ))
    versions = {}
    for page in pages:
        for release in page:
            if release["draft"] or release["prerelease"]:
                continue
            tag = release["tag_name"]
            match = TAG.fullmatch(tag)
            if match and match[2] is None:
                versions[tag] = tuple(map(int, match[1].split(".")))

    tags = sorted(versions, key=versions.__getitem__, reverse=True)
    keep = tags[:3]
    if published_tag not in keep:
        raise SystemExit(f"Published stable release {published_tag} is outside the retained versions")
    print("Retaining releases: " + ", ".join(keep), flush=True)
    for tag in tags[3:]:
        print(f"Removing old release and tag {tag}", flush=True)
        subprocess.run(["gh", "release", "delete", tag, "--cleanup-tag", "--yes", "--repo", repository], check=True)


if __name__ == "__main__":
    retain_stable_releases(os.environ["GITHUB_REPOSITORY"], sys.argv[1])
