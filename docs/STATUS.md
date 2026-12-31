# Status

As of 2026-12-31, branch `feat/desktop-app` (not yet released). This page separates three things: what has been
seen working on real hardware, what has only been tested with stand-ins (fake devices, fake servers, fake
processes), and what is known not to work. If a line is not here, nobody has checked it.

"Real hardware" here means the owner's daily setup: Windows 11, an NVIDIA card with 8 GB, an Android phone over USB.

## Verified on real hardware

| What | How it was checked |
|---|---|
| The command-line engine: transcript and audio to notes in the vault (`run`, `watch`, `reprocess`, `check`) | In daily use on Windows 11 before the desktop app existed |
| Whisper on the NVIDIA card, a local chat model through LM Studio, the Claude API | Same |
| The older meeting companion: window and microphone detection, client popup, screenshots | Same |
| Importing the newest recording from an Android phone over USB (MTP), read-only | Same, one file at a time |
| The desktop app starts on Windows 11: shell, WASAPI host, engine ready after 7 s | Started once from source on 2026-12-21 and left running for 20 minutes with no error in the logs. No call was detected and nothing was recorded; what the window showed was not written down. |
| The call popup's window on Windows 11: appears without taking the keyboard, folds to one line after ten seconds and stays visible; a start in the tray leaves the keyboard alone | The debug build on the owner's PC on 2026-12-31, with a recording that was only pretended (no call, no sound). The windows' state was read from Windows several times a second. |
| Every test suite on Windows 11: Python, UI (tests, type check, lint, build), Rust shell | Run on the owner's PC on 2026-12-31, all pass. They use the stand-ins below, so this says that the code runs on Windows, not that the devices work. |
| Linux packages build: bundled Python, UI, shell, `.deb` and AppImage | Built on a Linux machine from this branch (see "Linux build" below). Not installed or started. |

## Tested only with stand-ins

These pass automated tests, but no test touched the real thing. Counts are from the last run on Windows with Python
3.12 and Node 22: 633 Python tests (7 skipped), 66 UI tests and 18 Rust tests pass.

| What | Stand-in used |
|---|---|
| Local API (`vault-ingest serve`), events, token check | Test client in-process |
| Recorder (two WAV tracks, level meters, lengths equal) | Fake audio backend in the Rust tests; the real sound devices were not used in the app |
| Call popup, Record in the popup | UI tests and browser screenshots against a stub engine; the real window only with a pretended recording, never over a real call |
| Built-in model download, checksum and resume; llama-server start and stop | Local stub servers; no real download |
| GPU pause when a game runs, 8 GB rules | Fake process lists |
| Memory guard: refuses a model that does not fit, stops the work when memory runs out, stays stopped until Resume | Faked memory readings; never with a real model on a real card. The stop, its explanation and Resume were seen in the app's screens in a browser. |
| First-run setup, Settings > General, bringing settings over from an older install, start at login | Temporary folders and a fake task scheduler; no real older install was moved |
| Notes, graph, search, embeddings index | Small fixture vault; semantic search with a stub embedding server |
| MCP server and "Connect AI tools" (Claude Desktop, Cursor, Codex config files) | Temporary config files; the real tools were not started |
| Bulk phone import (several recordings, client per recording) | Fake phone; the real phone and Windows were not used |
| All test suites on macOS, and on GitHub's machines | Configured in CI (`ci.yml`) but **never run**: the workflows have not been pushed to GitHub yet |
| Dropping files on the window (any screen opens Import with them) | Type-checked only; dropping needs the real window |

## Known not to work, or not done

| What | Detail |
|---|---|
| The Windows installer | It has never been built. `bash scripts/dev.sh build` on Windows is the first attempt; expect fixes. |
| The Tauri shell on Windows, beyond starting | Tray menu, global hotkeys, the popup over a real call, the real recorder and system-audio capture (WASAPI) have not been tried on Windows. `docs/windows-first-run.md` is the checklist, from step 1. |
| The release and installer workflows | Written and checked with `actionlint`, never run. |
| Signing | Nothing is signed. Windows shows a SmartScreen warning, macOS asks to be allowed in Privacy & Security. |
| macOS | Never built or run. System-audio capture (Core Audio loopback) is written but has never run, and may need permissions the app does not yet ask for. Apple Silicon only. |
| Linux desktop | Never started. Call detection sees X11 and XWayland windows only; global shortcuts need an X11 session. |
| Phone import | Android on Windows only. No iPhone, no macOS, no Linux. |
| Whisper on a GPU other than NVIDIA | Not supported by the app; it falls back to the CPU, which is slow. |
| Auto-update | Off in 1.0. Install a new version over the old one by hand. |
| Size of the installer | Not measured. Estimates in the plan (150 to 200 MB for Windows) are unverified. The Linux bundle is 250 to 280 MB. |
| Antivirus | Nobody has checked how Windows Defender treats the bundled `python.exe` and an unsigned installer. |

## Linux build, 2026-12-20

`python scripts/build_engine.py` (705 MB engine folder, 16,789 files, 2 minutes), then
`npm run tauri build -- --config src-tauri/tauri.bundle.json --bundles deb,appimage` on a 2-core Linux machine:
both packages were made (`.deb` 253 MiB, AppImage 285 MiB). The `.deb` has the interpreter at
`usr/lib/vault-ingest/engine/bin/python3`, where the shell looks for it. Two things seen: the packager copies
the interpreter twice (`python3` and `python3.12` were links; about 31 MB extra), and three Linux-only files of
the `evdev` package contain the build folder's path. Neither stops anything from working. Nothing was installed
or started.

## How to move a line up this table

Run the app on the real system, write down what you did and what you saw, and change the row. A row moves to
"verified" only when someone has done the thing on real hardware, not when a test with a stand-in passes.
