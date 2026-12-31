# vault-ingest

vault-ingest is a desktop app that records your calls, transcribes them on your own computer and writes the notes as plain Markdown files into an [Obsidian](https://obsidian.md) vault. When a call starts, a small popup appears and you press Record in it. Afterwards the app shows your meetings, their notes, a graph and a search, and it can also import voice recordings from a phone or a folder. Speech recognition (Whisper) and the language model both run on your machine; the Claude API is an optional alternative for the notes.

It is open source (MIT). Status: pre-release. The Windows version is the supported one and has had little testing on real machines so far; macOS and Linux are experimental. [docs/STATUS.md](docs/STATUS.md) lists what has been checked and what has not.

## Download and install

Get the installer for your system from the [Releases page](https://github.com/JamTheFrogg/vault-ingest/releases) (the newest release, under "Assets"). The installers are not signed yet, so your system will warn you the first time. This is expected; see below.

| System | File | Support |
|---|---|---|
| Windows 10 and 11 (64-bit) | `vault-ingest_<version>_x64-setup.exe` | Supported |
| macOS 14.6 or newer, Apple Silicon | `vault-ingest_<version>_aarch64.dmg` | Experimental |
| Linux, 64-bit | `vault-ingest_<version>_amd64.AppImage` or `.deb` | Experimental |

**Windows.** Run the `.exe`. It installs for your user only, into `%LOCALAPPDATA%`, and does not ask for administrator rights. Because the file is unsigned, Windows SmartScreen shows a blue window, "Windows protected your PC". Click **More info**, then **Run anyway**. If the browser blocks the download itself, choose **Keep** in its download list. The installer needs the Microsoft Edge WebView2 runtime, which Windows 11 and current Windows 10 already have; the installer fetches it if it is missing. To update, quit the app first (tray icon > **Quit**), then run the new installer over the old version.

**macOS.** Open the `.dmg` and drag the app to Applications. On the first start macOS says the app "cannot be opened" because it is from an unidentified developer. Open **System Settings > Privacy & Security**, scroll down to the message about vault-ingest and click **Open Anyway**, then confirm. Alternatively run `xattr -dr com.apple.quarantine /Applications/vault-ingest.app` once in Terminal. The first recording asks for microphone and screen-recording permission.

**Linux.** For the AppImage: `chmod +x vault-ingest_*.AppImage`, then run it. For the `.deb`: `sudo apt install ./vault-ingest_*.deb`. Neither is signed; there is nothing to click past.

The app is large because it carries its own Python and Whisper runtime. The AI models are not in the installer; they are downloaded on first run.

## First run

1. **Vault.** Choose an existing Obsidian vault folder, or let the app create one. The app creates `00_Inbox`, `Clients` and `_System` inside it if they are missing.
2. **You.** Your name (it labels your voice in the transcript) and the language of your calls.
3. **AI.** The app looks at your graphics card and offers a built-in model, or you can use the Claude API with your own key. Downloads run in the background and the app is usable while they run. Their sizes are roughly: chat model 5 to 7 GB, Whisper large-v3 3.1 GB, NVIDIA CUDA libraries 1.25 GB (NVIDIA cards only), the llama.cpp program 25 to 700 MB depending on the build.
4. **Test.** "Test my setup" asks the model for one answer and loads Whisper once.
5. **Optional.** Start at login, connect AI tools, phone import.

To use it: when a call starts in Zoom, Google Meet, Teams, WhatsApp or similar, a popup appears at the right edge of the screen. Press Record in it. When you stop, the audio is transcribed and a note appears under the client you chose.

## What works on which system

| | Windows | macOS | Linux |
|---|---|---|---|
| Support level | Supported | Experimental | Experimental |
| Call detection and popup | Yes | Needs Screen Recording permission | X11 and XWayland windows only |
| Recording the microphone and the other side | Yes | System audio capture has not been tried | Through PulseAudio or PipeWire |
| Whisper on an NVIDIA graphics card | Yes (CUDA libraries are downloaded) | No NVIDIA; runs on the CPU | Not set up by the app; runs on the CPU |
| Built-in language model | CUDA, Vulkan or CPU build | Metal build | Vulkan or CPU build |
| Phone import over USB | Android only (File transfer / MTP) | No | No |
| Import from a folder or from files | Yes | Yes | Yes |
| Global hotkeys | Yes | Needs Accessibility permission | X11 sessions only |

"Experimental" means the package is built and published, but nobody has used it daily, and parts may not work. iPhone import does not exist. A graphics card with 8 GB or less cannot hold the largest model together with Whisper, so the app only loads one of them at a time and unloads them when a game is detected; this is checked on one machine only (see [docs/STATUS.md](docs/STATUS.md)).

## Where your data is

- **Your vault** is a normal folder of Markdown files that you choose. The app writes only what the pipeline produces: new audio goes into `00_Inbox`, notes under `Clients/<client>/`, bookkeeping under `_System`. It never deletes anything without you confirming it in the app. You can open the same folder in Obsidian at any time.
- **Settings, downloaded models and the search index** are in one folder per user:
  - Windows: `%LOCALAPPDATA%\io.github.jamthefrogg.vault-ingest\`
  - macOS: `~/Library/Application Support/io.github.jamthefrogg.vault-ingest/`
  - Linux: `~/.local/share/io.github.jamthefrogg.vault-ingest/`

  It holds `.env` (your settings, and the Claude API key if you use one, as plain text), `companion.toml` (detection rules, edited by hand), `models/`, `index.sqlite` and `logs/`. Uninstalling the app leaves this folder and your vault alone.
- **Recordings** are kept in a folder you can change in Settings (default `Music/vault-ingest` in your user folder), as separate microphone and system-audio tracks.
- **A phone is only read.** Nothing is written to, renamed on or deleted from it.

Nothing leaves your computer unless you choose the Claude API for the notes (then the transcript text is sent to Anthropic), or while the app downloads models from GitHub, Hugging Face and PyPI.

## Connecting your AI tools

Settings > **Connect AI tools** adds a small local server named `vault` to Claude Desktop, Cursor or Codex, so those tools can search, read and (when you let them) write notes in your vault. Writes stay inside the vault and never delete a file; the tools keep a backup of a note before changing it. The app first makes a backup copy of the tool's configuration file (`<file>.bak-<time>`), changes only its own `vault` entry and leaves everything else as it was. Restart the tool afterwards. The same page can remove the entry again. The server runs on your computer; your notes go only to the AI tool you use it from, under that tool's own terms.

## Building from source

You need Python 3.12 (3.11.4 or newer works for the tools), Node.js 22, and Rust with the platform's build tools: on Windows the "Desktop development with C++" part of Build Tools for Visual Studio 2022; on Linux the packages listed in `.github/workflows/build-packages.yml`. Use Git Bash on Windows. All commands run from the repository folder through one script:

```bash
bash scripts/dev.sh check     # what is installed and what is missing
bash scripts/dev.sh setup     # .venv (without Whisper or models) and the UI packages
bash scripts/dev.sh test      # Python tests, UI typecheck, lint and tests, Rust tests
bash scripts/dev.sh dev       # run the app against a throwaway vault in .devdata/
bash scripts/dev.sh build     # the installer for this system (several GB of disk, 10 to 30 minutes)
```

Every command writes its output to `.devlogs/<command>.log`. `build` makes the bundled Python in `app/src-tauri/engine/` (downloaded from the python-build-standalone project, checked against a pinned hash) and then the installer under `app/src-tauri/target/release/bundle/`.

GitHub Actions does the same on every push (`ci.yml`), can build all installers by hand (`installers.yml`), and builds a draft release when a tag such as `v1.0.0` is pushed (`release.yml`). The version must be the same in `pyproject.toml`, `app/package.json` and `app/src-tauri/Cargo.toml`; `python scripts/check_version.py v1.0.0` checks it.

## The command line, and the older setup

The engine can still be run without the app: `vault-ingest run`, `watch`, `companion`, `serve`, the Windows scheduled tasks and the Obsidian MCP server. That is documented in [SETUP.md](SETUP.md), together with every setting in `.env` and `companion.toml`. Do not run the old background tasks and the app on the same vault at once.

## Licence and other people's software

vault-ingest is released under the [MIT licence](LICENSE). The libraries it is built from, and the models and programs it downloads, have their own licences; they are listed in [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md). Note that the default chat model is distributed under Google's Gemma terms, not an open-source licence.
