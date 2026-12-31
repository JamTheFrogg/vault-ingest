"""Assemble the bundled Python engine: a relocatable CPython, the locked dependencies, the vault_ingest package.

    python scripts/build_engine.py [--out DIR]           build the folder for this OS (default: build/engine)
    python scripts/build_engine.py --check [--out DIR]   only run the self-check on a folder that is already built

Run again on a folder this script built, it keeps the interpreter and the packages while requirements-app.txt is
unchanged and replaces only the copy of this repository's code in it (`app/`). A folder built from another lock
file, or one a failed run left half done, is not touched: the script says so and stops.

The NVIDIA CUDA wheels are not in the folder; the app downloads them on first run.
After changing dependencies in pyproject.toml, regenerate the lock file:

    echo faster-whisper | uv pip compile pyproject.toml - --extra app --universal --python-version 3.12 --generate-hashes -o requirements-app.txt
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LOCK = REPO / "requirements-app.txt"
APP_FILES = ("vault_ingest", "prompts", "configs", "companion.toml")
STAMP = "engine.json"  # in the engine folder, written once the packages are in: what the folder was built from

# https://github.com/astral-sh/python-build-standalone/releases/tag/20261110 (hashes from its SHA256SUMS)
PBS_TAG = "20261110"
PYTHON = "3.12.16"
PBS_URL = ("https://github.com/astral-sh/python-build-standalone/releases/download/"
           "{tag}/cpython-{python}+{tag}-{target}-install_only_stripped.tar.gz")
TARGETS = {  # (sys.platform, machine) -> (target, sha256 of the archive)
    ("win32", "amd64"): ("x86_64-pc-windows-msvc", "355ee61b8207b91574491b1c6dc9b0ebb4408fc56bfafe498f3ef439314b52dc"),
    ("linux", "x86_64"): ("x86_64-unknown-linux-gnu", "6a9e62dad033790aef722dbd370e0ce76ce17b73627ba3ae679f537049350b39"),
    ("darwin", "arm64"): ("aarch64-apple-darwin", "2f11b8aa3726bdbd87dd9eb76568412faddf4f47e26913fa45d6a2e424972acd"),
}

# Runs inside the engine: every dependency pyproject.toml declares for this OS must be installed.
LOCK_COVERS_PYPROJECT = """
import sys, tomllib
from importlib.metadata import PackageNotFoundError, version
from pip._vendor.packaging.requirements import Requirement

project = tomllib.load(open(sys.argv[1], "rb"))["project"]
extras = project.get("optional-dependencies", {})
missing = []
for line in project["dependencies"] + [dep for name in extras if name != "dev" for dep in extras[name]]:
    req = Requirement(line)
    if req.name.startswith("nvidia-") or (req.marker and not req.marker.evaluate()):
        continue
    try:
        found = req.specifier.contains(version(req.name), prereleases=True)
    except PackageNotFoundError:
        found = False
    if not found:
        missing.append(line)
if missing:
    sys.exit("requirements-app.txt is out of date (see the top of scripts/build_engine.py); not covered: "
             + ", ".join(missing))
"""


def python_exe(engine: Path) -> Path:
    return engine / "python.exe" if os.name == "nt" else engine / "bin" / "python3"


def scripts_dir(engine: Path) -> Path:
    return engine / "Scripts" if os.name == "nt" else engine / "bin"


def site_packages(engine: Path) -> Path:
    if os.name == "nt":
        return engine / "Lib" / "site-packages"
    return engine / "lib" / f"python{PYTHON.rsplit('.', 1)[0]}" / "site-packages"


def run_engine(engine: Path, *args: str) -> None:
    # -I: no PYTHON* variables, no user site-packages, no current directory on sys.path.
    # Without it a check started in the repo would import the repo's vault_ingest, not the bundled one.
    code = subprocess.run([str(python_exe(engine)), "-I", *args]).returncode
    if code:
        raise SystemExit(code)  # the engine has already printed why


def target() -> tuple[str, str]:
    key = (sys.platform, platform.machine().lower())
    if key not in TARGETS:
        raise SystemExit(f"No pinned interpreter for {key}. Add it to TARGETS in {Path(__file__).name}.")
    return TARGETS[key]


def stamp() -> dict:
    """What decides the interpreter and the packages in the folder. The same stamp means both can be kept."""
    return {"python": PYTHON, "release": PBS_TAG, "target": target()[0],
            "lock_sha256": hashlib.sha256(LOCK.read_bytes()).hexdigest()}


def fetch_python(engine: Path) -> None:
    """Download the pinned interpreter archive, verify its SHA-256, unpack it as `engine`."""
    name, expected = target()
    url = PBS_URL.format(tag=PBS_TAG, python=PYTHON, target=name)
    engine.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=engine.parent) as tmp:
        archive = Path(tmp) / "python.tar.gz"
        print(f"Downloading {url}", flush=True)
        digest = hashlib.sha256()
        try:
            with urllib.request.urlopen(url, timeout=120) as response, open(archive, "wb") as fh:
                while block := response.read(1 << 20):
                    digest.update(block)
                    fh.write(block)
        except OSError as e:
            raise SystemExit(f"Could not download the interpreter ({e}). This step needs github.com; "
                             "nothing was written, run the command again when the network is back.")
        if digest.hexdigest() != expected:
            raise SystemExit(f"SHA-256 mismatch for {url}: got {digest.hexdigest()}, expected {expected}")
        with tarfile.open(archive) as tar:
            tar.extractall(tmp, filter="data")
        (Path(tmp) / "python").rename(engine)  # the archive holds one top folder, `python/`


def sign_macos(engine: Path) -> None:
    """An ad-hoc signature on every Mach-O file: Apple Silicon runs no unsigned code, and the app bundle is
    sealed over these files as they are."""
    mach_o = {b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"}
    signed = 0
    for path in sorted(engine.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        with open(path, "rb") as fh:
            if fh.read(4) not in mach_o:
                continue
        done = subprocess.run(["codesign", "--force", "--sign", "-", str(path)], capture_output=True, text=True)
        if done.returncode:
            raise SystemExit(f"codesign failed for {path}: {done.stderr.strip()}")
        signed += 1
    print(f"Signed {signed} files (ad hoc)", flush=True)


def install_packages(engine: Path) -> None:
    scripts = scripts_dir(engine)
    before = {p.name for p in scripts.iterdir()} if scripts.is_dir() else set()
    # --no-compile: compile_all() below writes every .pyc, the same way on every system
    run_engine(engine, "-m", "pip", "install", "--require-hashes", "--no-compile", "--disable-pip-version-check",
               "--no-warn-script-location", "-r", str(LOCK))
    if (site_packages(engine) / "nvidia").exists():
        raise SystemExit("NVIDIA wheels are in requirements-app.txt; they are downloaded on first run, not bundled.")
    # The command-line launchers pip has just made (uvicorn, mcp, httpx...) hold the full path of this build
    # folder. They are not used, would not run from an installed copy, and would put that path in the installer.
    for path in scripts.iterdir() if scripts.is_dir() else ():
        if path.name not in before and path.is_file():
            path.unlink()
    if sys.platform == "darwin":
        sign_macos(engine)


def copy_app(engine: Path) -> None:
    # config.PROJECT_DIR is the parent of the package: prompts/ and companion.toml must sit beside it.
    app = engine / "app"
    for name in APP_FILES:
        source = REPO / name
        if source.is_dir():
            shutil.copytree(source, app / name, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copy2(source, app / name)
    # A relative .pth entry keeps the folder relocatable; a venv or an editable install would not be.
    (site_packages(engine) / "vault_ingest.pth").write_text(os.path.relpath(app, site_packages(engine)) + "\n",
                                                             encoding="utf-8")


def compile_all(engine: Path, *folders: Path) -> None:
    """Write the .pyc files now. An installed copy cannot always be written to (AppImage, /usr/lib), and what
    Python wrote into a Windows install later, the uninstaller would leave behind.
    unchecked-hash: valid whatever the file times become on the way into an installer.
    -s: file names in the .pyc are relative to the engine, so the path of this build folder is not in them."""
    subprocess.run([str(python_exe(engine)), "-I", "-m", "compileall", "-qq", "-f", "-j", "0",
                    "--invalidation-mode", "unchecked-hash", "-s", str(engine), *map(str, folders)])
    # the exit code is not used: a few packages ship files that are not meant to compile (templates, old syntax)
    made = any((engine / "app" / "vault_ingest" / "__pycache__").glob("cli.*.pyc"))
    if not made:
        raise SystemExit("compileall wrote no .pyc files; see its output above.")


def build(engine: Path) -> None:
    want = stamp()
    if engine.is_dir() and not any(engine.iterdir()):
        engine.rmdir()                     # an empty folder is not a half-finished build
    if not engine.exists():
        fetch_python(engine)
        install_packages(engine)
        (engine / STAMP).write_text(json.dumps(want, indent=2) + "\n", encoding="utf-8")
        fresh = True
    else:
        try:
            have = json.loads((engine / STAMP).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            have = None
        if have is None:
            raise SystemExit(f"{engine} exists but was not finished by this script (no {STAMP} in it). "
                             "Remove the folder and run again; this script does not delete it.")
        if have != want:
            changed = ", ".join(k for k in want if have.get(k) != want[k])
            raise SystemExit(f"{engine} was built from something else ({changed} differ). "
                             "Remove the folder and run again; this script does not delete it.")
        print(f"Keeping the interpreter and packages in {engine} (requirements-app.txt is unchanged)", flush=True)
        shutil.rmtree(engine / "app")  # this script's own copy of the repository's code, made again below
        fresh = False
    run_engine(engine, "-c", LOCK_COVERS_PYPROJECT, str(REPO / "pyproject.toml"))
    copy_app(engine)
    library = site_packages(engine).parent
    compile_all(engine, *([library] if fresh else []), engine / "app")


def check(engine: Path) -> None:
    """Imports that need native libraries, then the CLI: `--help` touches no settings, vault or network."""
    if not python_exe(engine).is_file():
        raise SystemExit(f"No engine at {engine}. Build it first: python scripts/build_engine.py")
    run_engine(engine, "-c", "import ctranslate2, faster_whisper, vault_ingest.cli")
    # the AI tools start the vault server with this interpreter: its SDK and numpy must import from here
    run_engine(engine, "-c", "import mcp.server.mcpserver, numpy, vault_ingest.mcp_server, vault_ingest.connect")
    # the note index works without FTS5, but search is slower and unranked: a build without it is a mistake
    run_engine(engine, "-c", "import sqlite3; sqlite3.connect(':memory:').execute(\"CREATE VIRTUAL TABLE t USING "
                             "fts5(x, tokenize='unicode61 remove_diacritics 2')\")")
    run_engine(engine, "-m", "vault_ingest", "--help")

    files = [p for p in engine.rglob("*") if p.is_file() and not p.is_symlink()]
    # The folder goes into a public installer: the path it was built in (a user name, on most computers) must
    # not be in any file. Checked in the three ways a path gets written: as is, with /, and escaped as in JSON.
    here = str(engine)
    needles = {n.encode() for n in (here, here.replace("\\", "/"), here.replace("\\", "\\\\"))}
    leaks = []
    for path in files:
        data = path.read_bytes()
        if any(n in data for n in needles):
            leaks.append(str(path.relative_to(engine)))
    if leaks:
        print(f"WARNING: {len(leaks)} files in the engine contain the path of this build folder ({here}), "
              "for example: " + ", ".join(leaks[:5]) + ". An installer built from it carries that path.", flush=True)
    size = sum(p.stat().st_size for p in files)
    longest = max(len(str(p.relative_to(engine))) for p in files)
    print(f"Engine OK: {engine} ({size / 1e6:.0f} MB, {len(files)} files, longest path inside it {longest} characters)")


def main() -> int:
    ap = argparse.ArgumentParser(description="Assemble the bundled Python engine folder.")
    ap.add_argument("--out", type=Path, default=REPO / "build" / "engine", help="engine folder (default: build/engine)")
    ap.add_argument("--check", action="store_true", help="only run the self-check on an existing folder")
    args = ap.parse_args()
    if sys.version_info < (3, 11, 4):
        raise SystemExit(f"This script needs Python 3.11.4 or newer to run; this is {platform.python_version()}.")
    engine = args.out.resolve()
    if not args.check:
        build(engine)
    check(engine)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
