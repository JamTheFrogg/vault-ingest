"""Check that the version in every file that carries one is the same, and (optionally) equals a release tag.

    python scripts/check_version.py [v1.2.3]

Files: pyproject.toml, app/package.json, app/src-tauri/Cargo.toml. tauri.conf.json has no version of its own,
so the app takes it from app/package.json.
"""
from __future__ import annotations

import json
import re
import sys
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def versions() -> dict[str, str]:
    found = {
        "pyproject.toml": tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"],
        "app/package.json": json.loads((REPO / "app/package.json").read_text(encoding="utf-8"))["version"],
        "app/src-tauri/Cargo.toml":
            tomllib.loads((REPO / "app/src-tauri/Cargo.toml").read_text(encoding="utf-8"))["package"]["version"],
    }
    conf = json.loads((REPO / "app/src-tauri/tauri.conf.json").read_text(encoding="utf-8"))
    if "version" in conf:
        found["app/src-tauri/tauri.conf.json"] = conf["version"]
    return found


def main(argv: list[str]) -> int:
    found = versions()
    for name, version in found.items():
        print(f"{name:32} {version}")
    wanted = set(found.values())
    if len(wanted) != 1:
        print("The version differs between these files; make them the same.", file=sys.stderr)
        return 1
    if argv:
        tag = argv[0]
        match = re.fullmatch(r"v(\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?)", tag)
        if not match:
            print(f"The tag {tag!r} is not of the form v1.2.3 (or v1.2.3-beta.1).", file=sys.stderr)
            return 1
        if match.group(1) not in wanted:
            print(f"The tag is {tag} but the files say {wanted.pop()}. Change the files, commit, and tag again.",
                  file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
