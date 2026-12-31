#!/usr/bin/env bash
# Developer helper: one command per job, same on Windows (Git Bash), macOS and Linux.
#
#   bash scripts/dev.sh check    what is installed, what is missing
#   bash scripts/dev.sh setup    .venv with what dev and test need (no Whisper, no models), and the UI packages
#   bash scripts/dev.sh test     every test suite, lint and typecheck
#   bash scripts/dev.sh dev      run the app against a throwaway vault in .devdata/ (your real vault is not touched)
#   bash scripts/dev.sh build    engine bundle + installer for this system (several GB of disk, 10 to 30 minutes)
#
# Every run also writes its output to .devlogs/<job>.log, so a failed run can be read afterwards.
# setup, test, dev and build first check what they need and, if something is missing, say all of it at once.
set -u
set -o pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd)"
JOB="${1:-help}"
mkdir -p .devlogs
export PATH="$HOME/.cargo/bin:$PATH"

case "$(uname -s)" in
  MINGW*|MSYS*|CYGWIN*) WIN=1; VENV_PY=".venv/Scripts/python.exe" ;;
  *) WIN=0; VENV_PY=".venv/bin/python" ;;
esac

have() { command -v "$1" >/dev/null 2>&1; }

# A Python 3.11 or newer that really runs (on Windows `python3` is often the Microsoft Store stub, which does not).
py_ok() { "$@" -c "import sys; sys.exit(0 if sys.version_info >= (3, 11, 4) else 1)" >/dev/null 2>&1; }
base_python() {
  local c
  for c in "py -3.12" python3.12 python3 python; do
    if py_ok $c; then echo "$c"; return 0; fi
  done
  echo "python"; return 1
}

# ---- prerequisites: collect every problem, print them together ----
PROBLEMS=""
problem() { PROBLEMS="$PROBLEMS\n  - $1"; }

node_ok() {  # Vite 8 needs Node 20.19+ or 22.12+
  node -e 'const [a,b]=process.versions.node.split(".").map(Number); process.exit((a>=23||(a===22&&b>=12)||(a===20&&b>=19))?0:1)' 2>/dev/null
}

need_python() {
  have_py=0; base_python >/dev/null && have_py=1
  if [ "$have_py" = 0 ]; then problem "Python 3.11.4 or newer was not found. Install Python 3.12 from https://www.python.org/downloads/ (tick 'Add python.exe to PATH'), open a new Git Bash and run again."; fi
}

need_venv() {
  if [ ! -f "$VENV_PY" ]; then
    problem "No .venv yet. Run: bash scripts/dev.sh setup"
  elif [ "$WIN" = 1 ] && [ "$("$VENV_PY" -c 'import sys; print(sys.platform)' 2>/dev/null)" != "win32" ]; then
    problem ".venv was made by a Python that is not the normal Windows one (an MSYS or Cygwin Python). Delete the .venv folder, install Python from python.org, and run setup again."
  fi
}

need_node() {
  if ! have node || ! have npm; then problem "Node.js was not found. Install Node 22 LTS from https://nodejs.org/ and open a new Git Bash."
  elif ! node_ok; then problem "Node $(node --version) is too old. Install Node 22 LTS from https://nodejs.org/."; fi
}

need_ui_packages() {
  [ -d app/node_modules ] || problem "The UI packages are not installed. Run: bash scripts/dev.sh setup"
}

need_rust() {
  if ! have rustc || ! have cargo; then
    problem "Rust was not found. Install it from https://rustup.rs/ (accept the defaults) and open a new Git Bash."
    return
  fi
  if [ "$WIN" = 1 ]; then
    case "$(rustc -vV 2>/dev/null | sed -n 's/^host: //p')" in
      *windows-msvc) ;;
      *) problem "Rust is set up for the wrong Windows toolchain ($(rustc -vV 2>/dev/null | sed -n 's/^host: //p')). Run: rustup default stable-x86_64-pc-windows-msvc" ;;
    esac
    local vswhere="/c/Program Files (x86)/Microsoft Visual Studio/Installer/vswhere.exe"
    if [ ! -x "$vswhere" ] || [ -z "$("$vswhere" -products '*' -latest -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath 2>/dev/null | head -1)" ]; then
      problem "The C++ build tools are missing. Install 'Build Tools for Visual Studio 2022' from https://visualstudio.microsoft.com/downloads/ and tick 'Desktop development with C++'."
    fi
  fi
}

need_long_paths() {  # Windows stops at 260 characters unless long paths are on; the bundled Python has deep folders
  [ "$WIN" = 1 ] || return 0
  local win_root; win_root="$(cygpath -w "$ROOT")"
  local on; on="$(reg query 'HKLM\SYSTEM\CurrentControlSet\Control\FileSystem' //v LongPathsEnabled 2>/dev/null | tr -d '\r' | awk '/LongPathsEnabled/ {print $3}')"
  if [ "${#win_root}" -gt 70 ] && [ "$on" != "0x1" ]; then
    problem "This folder is ${#win_root} characters long ($win_root) and Windows long paths are off, so the build can fail on deep files. Move the project to a shorter folder such as C:\\vi, or turn on long paths (run as administrator: reg add HKLM\\SYSTEM\\CurrentControlSet\\Control\\FileSystem /v LongPathsEnabled /t REG_DWORD /d 1 /f)."
  fi
}

need_disk() {  # GB
  local free_kb; free_kb="$(df -Pk . 2>/dev/null | awk 'NR==2 {print $4}')"
  if [ -n "$free_kb" ] && [ "$free_kb" -lt $(($1 * 1024 * 1024)) ]; then
    problem "Less than $1 GB of free disk space ($((free_kb / 1024 / 1024)) GB free). The build needs several GB."
  fi
}

need_app_closed() {  # a running vault-ingest.exe from a former build cannot be overwritten
  [ "$WIN" = 1 ] || return 0
  if tasklist //FI "IMAGENAME eq vault-ingest.exe" 2>/dev/null | grep -qi "vault-ingest.exe"; then
    problem "vault-ingest.exe is running. Quit it (tray icon > Quit, or Task Manager) and run again."
  fi
}

need_github() {  # the interpreter archive, the NSIS tools and the WebView2 installer come from the internet
  if ! curl -fsSL -o /dev/null --max-time 15 https://github.com/ 2>/dev/null; then
    problem "github.com cannot be reached. The build downloads Python and the installer tools from there."
  fi
}

verify() {  # JOB: run the checks the job needs, stop with all problems listed
  PROBLEMS=""
  case "$1" in
    setup) need_python; need_node ;;
    test)  need_venv; need_node; need_ui_packages ;;
    dev)   need_venv; need_node; need_ui_packages; need_rust ;;
    build) need_venv; need_node; need_ui_packages; need_rust; need_long_paths; need_disk 8; need_app_closed
           [ -f app/src-tauri/engine/engine.json ] || need_github ;;
  esac
  if [ -n "$PROBLEMS" ]; then
    printf 'Cannot run "%s" yet:%b\n\nFix these, then run the same command again. "bash scripts/dev.sh check" lists the state of everything.\n' "$1" "$PROBLEMS" >&2
    exit 1
  fi
}

line() { printf '%-22s %s\n' "$1" "$2"; }

check() {
  echo "== vault-ingest toolchain check: $(date '+%Y-%m-%d %H:%M') =="
  line "system" "$(uname -sm)"
  line "git" "$(git --version 2>&1 | head -1)"
  line "branch" "$(git branch --show-current 2>&1)"
  line "python" "$($(base_python) --version 2>&1 | head -1)"
  line "node" "$(node --version 2>&1 | head -1)"
  line "npm" "$(npm --version 2>&1 | head -1)"
  if have rustc; then
    line "rustc" "$(rustc --version 2>&1 | head -1)"
    line "cargo" "$(cargo --version 2>&1 | head -1)"
    line "rust toolchain" "$(rustup default 2>&1 | head -1)"
  else
    line "rustc" "MISSING"
  fi
  if [ "$WIN" = 1 ]; then
    VSWHERE="/c/Program Files (x86)/Microsoft Visual Studio/Installer/vswhere.exe"
    if [ -x "$VSWHERE" ]; then
      VC="$("$VSWHERE" -products '*' -latest -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property displayName 2>/dev/null | head -1)"
      line "C++ build tools" "${VC:-MISSING (Visual Studio is installed, but not the C++ tools)}"
    else
      line "C++ build tools" "MISSING"
    fi
    if reg query 'HKLM\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}' //v pv >/dev/null 2>&1 \
       || reg query 'HKCU\Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}' //v pv >/dev/null 2>&1; then
      line "WebView2" "installed"
    else
      line "WebView2" "MISSING"
    fi
    if have nvidia-smi; then
      line "graphics card" "$(nvidia-smi --query-gpu=name,memory.total,memory.used --format=csv,noheader 2>&1 | head -1)"
    else
      line "graphics card" "no nvidia-smi"
    fi
  fi
  line ".venv" "$([ -f "$VENV_PY" ] && "$VENV_PY" --version 2>&1 || echo 'not set up (run: bash scripts/dev.sh setup)')"
  line "UI dependencies" "$([ -d app/node_modules ] && echo installed || echo 'not installed (run: bash scripts/dev.sh setup)')"
  line "free disk" "$(df -h . 2>/dev/null | awk 'NR==2 {print $4}')"
}

setup() {
  set -e
  [ -f "$VENV_PY" ] || $(base_python) -m venv .venv
  "$VENV_PY" -m pip install --quiet --upgrade pip
  # [dev] is pytest plus the engine's app extras (API server, MCP). Not faster-whisper, torch or any model:
  # the tests use fakes and `dev` runs the UI against the engine without transcription.
  "$VENV_PY" -m pip install --quiet -e ".[dev]"
  (cd app && npm ci)
  echo "setup done. Next: bash scripts/dev.sh test"
  have cargo || echo "note: Rust is not installed; 'dev' and 'build' need it (https://rustup.rs/), 'test' skips the Rust tests."
}

run_step() {  # name, command...
  local name="$1"; shift
  echo; echo "---- $name ----"
  if "$@"; then RESULTS="$RESULTS\n  ok    $name"; else RESULTS="$RESULTS\n  FAIL  $name"; FAILED=1; fi
}

tests() {
  RESULTS=""; FAILED=0
  run_step "pytest" "$VENV_PY" -m pytest -q
  run_step "ui typecheck" npm --prefix app run -s typecheck
  run_step "ui lint" npm --prefix app run -s lint
  run_step "ui tests" npm --prefix app run -s test
  if have cargo; then
    run_step "ui build (the Rust tests need it)" npm --prefix app run -s build
    run_step "cargo test" cargo test --manifest-path app/src-tauri/Cargo.toml
  else
    RESULTS="$RESULTS\n  skip  cargo test (Rust is not installed)"
  fi
  echo; echo "== summary =="; printf '%b\n' "$RESULTS"
  return $FAILED
}

dev() {
  # A separate settings folder and an empty test vault, so nothing here touches a real vault or a running install.
  export VAULT_INGEST_HOME="$ROOT/.devdata/home"
  [ "$WIN" = 1 ] && export VAULT_INGEST_HOME="$(cygpath -w "$ROOT/.devdata/home")"
  mkdir -p "$ROOT/.devdata/home" "$ROOT/.devdata/vault/00_Inbox" "$ROOT/.devdata/vault/Clients" "$ROOT/.devdata/recordings"
  if [ ! -f "$ROOT/.devdata/home/.env" ]; then
    if [ "$WIN" = 1 ]; then V="$(cygpath -w "$ROOT/.devdata/vault")"; R="$(cygpath -w "$ROOT/.devdata/recordings")"
    else V="$ROOT/.devdata/vault"; R="$ROOT/.devdata/recordings"; fi
    printf 'VAULT_PATH=%s\nRECORDINGS_FOLDER=%s\nLLM_MODE=local\n' "$V" "$R" > "$ROOT/.devdata/home/.env"
  fi
  (cd app && npm run tauri dev)
}

build() {
  set -e
  case "$(uname -s)" in
    MINGW*|MSYS*|CYGWIN*) BUNDLES="nsis"; PATTERN='*-setup.exe' ;;
    Darwin) BUNDLES="app,dmg"; PATTERN='*.dmg' ;;
    *) BUNDLES="appimage,deb"; PATTERN='*.AppImage' ;;
  esac
  echo "== 1/2 engine folder (Python and its packages) =="
  "$VENV_PY" scripts/build_engine.py --out app/src-tauri/engine
  [ -f "app/src-tauri/engine/$([ "$WIN" = 1 ] && echo python.exe || echo bin/python3)" ] \
    || { echo "The engine folder has no interpreter in it; see the output above." >&2; exit 1; }
  echo; echo "== 2/2 installer ($BUNDLES) =="
  (cd app && npm run tauri build -- --config src-tauri/tauri.bundle.json --bundles "$BUNDLES")
  echo; echo "installer:"
  FOUND="$(find app/src-tauri/target/release/bundle -maxdepth 2 -type f \( -name "$PATTERN" -o -name '*.deb' \) 2>/dev/null)"
  if [ -z "$FOUND" ]; then echo "No installer was produced; see the output above." >&2; exit 1; fi
  echo "$FOUND" | while read -r f; do printf '  %s (%s MB)\n' "$f" "$(( $(wc -c < "$f") / 1048576 ))"; done
}

run_job() {  # JOB FUNCTION: check the prerequisites, run it, keep its output in .devlogs/JOB.log and its exit code
  local job="$1" fn="$2"
  verify "$job"
  "$fn" 2>&1 | tee ".devlogs/$job.log"
  local code=${PIPESTATUS[0]}
  if [ "$code" != 0 ]; then echo; echo "'$job' failed (exit code $code). The full output is in .devlogs/$job.log" >&2; fi
  exit "$code"
}

case "$JOB" in
  check) check 2>&1 | tee .devlogs/check.log ;;
  setup) run_job setup setup ;;
  test)  run_job test tests ;;
  dev)   run_job dev dev ;;
  build) run_job build build ;;
  *) sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//' ;;
esac
