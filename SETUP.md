# Command-line use and background services

This file is for running vault-ingest **without the desktop app**: the `vault-ingest` command, the Windows scheduled
tasks (or macOS/Linux autostart entries), and the Obsidian MCP server. It is the way the project worked before the
desktop app. The README describes the app, which is the recommended way to use vault-ingest.

The command line and the app share the same engine and the same vault format. Do not run both at once on one
vault: stop the "Meeting companion" and "Vault ingest watcher" scheduled tasks before you start the app.

Contents: [Setup checklist](#setup-checklist) first, then the [Reference](#reference) (commands, settings, how a
call becomes a note, GPU and game mode, the meeting companion, macOS and Linux, the client picker).

# Setup checklist

Paths in this guide are examples; substitute your own:

- Vault: `C:\Users\<you>\Documents\MyVault`
- This tool: `C:\path\to\vault-ingest`

These are the steps only you can do. Do them in order. Total time is about 15 minutes.

---

## 1. Install the tool

> **On macOS or Linux?** Run `bash unix/install.sh` and later `bash unix/register-startup.sh` instead of the PowerShell scripts below, and see [macOS and Linux](#macos-and-linux) for the permissions and packages each needs. The rest of this checklist is the same.

Open **PowerShell** in this folder. In File Explorer, open the folder, click the address bar, type `powershell`, and press Enter. Then run:

```powershell
powershell -ExecutionPolicy Bypass -File .\windows\install.ps1
```

If it says Python is missing, install Python 3.12 from <https://www.python.org/downloads/>. Tick **"Add python.exe to PATH"** during setup, then run the command again. The installer ends with `Installed OK.` once the self-tests pass.

## 2. Download the Obsidian MCP server

1. Go to <https://github.com/lstpsche/obsidian-mcp/releases/latest>
2. Download the file ending in **`x86_64-pc-windows-msvc.zip`**. If there is also an `obsidian-semanticd-...-windows...zip`, download that too.
3. Extract **all `.exe` files** into this tool's `bin` folder, so you end up with `vault-ingest\bin\obsidian-mcp.exe`.

Windows may warn that the program is unrecognized the first time it runs. It's an unsigned open-source tool, so click *More info → Run anyway*.

## 3. Add your Anthropic API key

1. Create a key at <https://console.anthropic.com/> under *API Keys*. The API is billed separately from a Claude subscription. Each call summary costs a few cents.
2. Open the `.env` file in this folder with Notepad and paste the key after `ANTHROPIC_API_KEY=`. Don't share this file.
3. Check that everything is connected:

```powershell
.\.venv\Scripts\vault-ingest check
```

You want to see all ✔ and `LLM answered`.

## 4. Start both background services (runs at every login)

```powershell
powershell -ExecutionPolicy Bypass -File .\windows\register-startup.ps1
```

This starts the **Obsidian MCP server**, which your AIs use to search, read, and write the vault. It also starts the **ingest watcher**, which processes new transcripts, and the **Meeting companion**. It should end with `Obsidian MCP server is up`.

### Phone recordings

Plug the phone in and choose **File transfer**, not charging only. The Meeting companion then watches `Internal storage/Recordings/Voice Recorder` on My Phone. Settings are the `[phone]` block in `companion.toml` (device name, USB id, folder, and how often to look). A new recording opens the client picker. The hash ledger is `state/phone_imports.json` in this folder. Delete that file and restart the companion to rebuild it from `_System/audio`.

## 5. Connect your AI apps

The ready-made config files are in the `configs` folder.

**Cursor**: Settings → *MCP* → *Add new global MCP server*. This opens `C:\Users\<you>\.cursor\mcp.json`. Paste the `obsidian` entry from `configs\cursor-mcp.json` into its `mcpServers` section.

**Claude Code**: run once in any terminal:
```
claude mcp add --transport http --scope user obsidian http://127.0.0.1:37842/mcp
```

**Claude Desktop**: Settings → *Developer* → *Edit Config*. This opens `%APPDATA%\Claude\claude_desktop_config.json`. Merge in the `obsidian` entry from `configs\claude_desktop_config.json`, then fully quit Claude Desktop (tray icon → Quit) and reopen it.

**Claude Cowork** uses that same Desktop connector. No second MCP config. Connect the vault folder as in step 6.

**Codex**: open `C:\Users\<you>\.codex\config.toml` and paste the block from `configs\codex-config.toml` at the end.

If a config file already has other `mcpServers`, add `"obsidian": {...}` next to them. Don't replace the whole file.

## 6. Tell each AI to use the vault

Paste the sentence from `configs\standing-instruction.txt` into:

| App | Where |
|---|---|
| Claude Desktop | Settings → the *personal preferences* box |
| Claude Code | `C:\Users\<you>\.claude\CLAUDE.md` (create it if missing) |
| Cursor | Settings → *Rules* → *User Rules* |
| Codex | `C:\Users\<you>\.codex\AGENTS.md` (create it if missing) |

The real rules live in the vault at `_System/AI-Instructions.md`. To change how every AI behaves, edit only that file.

### Claude Cowork

Cowork works on a folder you connect. Point it at the vault, not at this tool.

1. `configs\vault-CLAUDE.md` is already copied to `MyVault\CLAUDE.md`. Cowork reads that file whenever the vault folder is connected. It tells Cowork how to find client context and what not to touch. If you ever replace the vault copy, copy this file again.
2. In Claude Desktop, open **Projects** → **+** → **Use an existing folder**, and choose `C:\Users\<you>\Documents\MyVault`. Name the project `Vault`.
3. In that project's **Instructions**, paste `configs\cowork-instructions.txt`. In **Description**, put: `My client vault. Read CLAUDE.md and _System/AI-Instructions.md before answering.`
4. Start tasks from that project. In the task's **+** menu, leave the **obsidian** connector on so Cowork can search the vault, not only open files it already knows.
5. If your message box has no Chat / Cowork switch, you already have the combined Claude. Same project, same folder. Tasks that need the vault still need Claude Desktop open on this PC.

For tasks you start outside that project, also paste `configs\cowork-instructions.txt` into **Settings → Cowork → Global instructions**. If that page is gone, use **Settings → General → Instructions for Claude** instead. Global instructions apply to every conversation, so prefer the project when you can.

Cowork does not process transcripts. Dropping a file in `00_Inbox` is still how a call gets ingested. Keep the desktop app open for the whole task if it is using local files.

## 7. Test it

1. Name your transcript file like this and drop it into `MyVault\00_Inbox\`:
   **`<Client> - YYYY-MM-DD - <Title>.txt`**, for example `Acme - 2026-09-30 - Kickoff.txt`.
   `.txt`, `.md`, `.vtt`, `.srt`, and `.docx` all work. A new client name creates the client folder automatically.
2. Wait about a minute. The file moves to `Clients\Acme\Transcripts\raw\`, and you get:
   - `Clients\Acme\Calls\2026-09-30 Kickoff.md`, the call summary
   - `Clients\Acme\Transcripts\2026-09-30 Kickoff\...Part 01.md` and the other parts, the searchable pieces
   - an updated `Clients\Acme\Acme.md` profile. Fill in its **Snapshot** section yourself once.
3. Open a **new** chat in Claude Desktop, Cursor, or Codex — or a task in the Cowork **Vault** project — and ask: *"Where are we with Acme and what do I owe them?"*

If a file ends up in `00_Inbox\_needs-review\`, open the `.why.md` note next to it. It explains the problem, which is usually that the file name doesn't say which client the call was with.

## If something doesn't work

- Watcher log: `MyVault\_System\ingest.log`
- MCP server log: `%LOCALAPPDATA%\obsidian-mcp\obsidian-mcp.log`
- Is the server up? Open <http://127.0.0.1:37842/health> in a browser.
- Restart both services: log out and back in, or in Task Scheduler right-click each task → *Run*.

---

# Reference

vault-ingest turns call transcripts or meeting audio into Obsidian notes. It watches an inbox folder in your vault, transcribes audio locally with Whisper (faster-whisper), and uses an LLM (local through LM Studio or Ollama, or the Claude API) to write a call summary, searchable transcript parts and a living client profile. It runs on Windows 10/11 with Python 3.11 or newer.

By Faris Srnja — case study: [faris.srnja.com/work/vault-ingest](https://faris.srnja.com/work/vault-ingest)

> **Requirements**
> - **Windows 10/11.** The helper scripts, background tasks and meeting companion are Windows-only.
> - **Python 3.11 or newer.**
> - **Obsidian**, with a vault folder.
> - **An LLM:** LM Studio (local, with its `lms` CLI on PATH) or Ollama / any OpenAI-compatible server, or an Anthropic API key for cloud mode.
> - **Transcription (optional):** `faster-whisper` (Whisper `large-v3`), installed with the `transcribe` extra. An **NVIDIA GPU** (CUDA) is recommended; it falls back to CPU (int8), which is much slower. You can skip it if you already have text transcripts.
> - **Obsidian MCP server (optional):** the `obsidian-mcp` and `obsidian-semanticd` binaries are not included; see step 2 of the checklist above. Upstream: <https://github.com/lstpsche/obsidian-mcp/releases>.

## Quick start

```powershell
git clone https://github.com/JamTheFrogg/vault-ingest.git
cd vault-ingest
python -m venv .venv
.\.venv\Scripts\python -m pip install -e ".[dev]"       # add ,transcribe for local Whisper: ".[dev,transcribe]"
copy .env.example .env                                    # then edit .env: VAULT_PATH, LLM_MODE, ANTHROPIC_API_KEY (cloud mode)
.\.venv\Scripts\vault-ingest check                       # verify settings, folders and the AI connection
```

First run: copy a transcript named `<Client> - YYYY-MM-DD - <Title>.txt` into `<your vault>\00_Inbox\`, then run `.\.venv\Scripts\vault-ingest run` (or `watch` to keep running). For background services, the Obsidian MCP server and AI-tool setup, follow the checklist above.

**First time? Follow the checklist above.** Claude Cowork uses the vault folder plus `configs/vault-CLAUDE.md` — the steps are in SETUP, under Claude Cowork.

## What happens to a transcript

```
00_Inbox/Acme - 2026-09-30 - Kickoff.txt
        │  parse (.txt .md .vtt .srt .docx) → speaker turns, filler removed
        │  chunk → ~600–900 words per part, split only between speaker turns, ~100 words overlap
        │  AI: one "Context" line + key points per part
        │  AI: call note (summary, decisions, action items, open questions, numbers)
        │  AI: profile update (Current Status rewritten; items/decisions/log appended)
        ▼
Clients/Acme/
├── Acme.md                                   ← living profile (updated)
├── Calls/2026-09-30 Kickoff.md               ← call summary, links to every part
└── Transcripts/
    ├── 2026-09-30 Kickoff/…Part 01.md …      ← searchable parts (type: transcript-chunk)
    └── raw/Acme - 2026-09-30 - Kickoff.txt   ← the original, moved here
```

The AI steps all run **before** anything is written. If one fails, the vault is untouched and the file goes to `00_Inbox/_needs-review/` with a `.why.md` note explaining what went wrong.

## Commands

Run these from this folder:

```
.\.venv\Scripts\vault-ingest check              # settings, folders, AI connection
.\.venv\Scripts\vault-ingest run --dry-run      # preview what would happen (no AI calls, no writes)
.\.venv\Scripts\vault-ingest run                # process the inbox once
.\.venv\Scripts\vault-ingest watch              # keep running (the startup task does this)
.\.venv\Scripts\vault-ingest reprocess "Clients\Acme\Transcripts\raw\Acme - 2026-09-30 - Kickoff.txt"
.\.venv\Scripts\vault-ingest reprocess --all-local  # redo every call that was made in local mode
.\.venv\Scripts\vault-ingest mode               # show the current mode (cloud / local) and model
.\.venv\Scripts\vault-ingest mode local         # switch to LM Studio, then test the connection
.\.venv\Scripts\vault-ingest mode cloud         # switch back to the Claude API, then test the connection
.\.venv\Scripts\vault-ingest companion          # meeting companion in the foreground (the startup task runs it hidden)
.\.venv\Scripts\vault-ingest serve              # local API for the desktop app; also runs meeting detection and watch
.\.venv\Scripts\vault-ingest clients            # list client folders
.\.venv\Scripts\vault-ingest clients add "Acme" --contact "Alex" --alias "Acme d.o.o."
.\.venv\Scripts\vault-ingest clients find "alex"                    # fuzzy matches, with scores
.\.venv\Scripts\vault-ingest transcribe "C:\path\call.mp4"          # transcript only; prints timing and the first 30 lines
.\.venv\Scripts\vault-ingest transcribe "C:\path\call.mp4" --compare hr,bs   # first 5 minutes in both languages
.\.venv\Scripts\vault-ingest gpu status         # what is loaded, VRAM, queue, paused or not
.\.venv\Scripts\vault-ingest gpu free           # unload the chat model and pause until you resume
.\.venv\Scripts\vault-ingest gpu free --for 1h  # same, for one hour
.\.venv\Scripts\vault-ingest gpu resume         # clear the pause
```

`reprocess` redoes one call, for example after you edit the prompts. It overwrites that call's note and parts, and it won't duplicate lines in the profile. `reprocess --from-audio` transcribes the call's audio again first, so a change to how timestamps are written actually shows up, then redoes the notes. The previous run's profile lines are replaced, except anything in Snapshot.

`reprocess --all-local` finds every call in `_System/ingest-log.json` that was written in local mode, tells you how many there are, and asks before doing anything. It uses the **current** mode, so run `mode cloud` first if you want Claude to redo them.

`serve` is the engine for the desktop app: a local API on `127.0.0.1` (a free port, chosen at start) with a live event stream. It runs meeting detection without the popup and tray, and starts `watch` itself, so stop the "Meeting companion" and "Vault ingest watcher" tasks first. When it is ready it prints `@@ ready {"port": 51181, "token": "..."}`. Every request needs that token in a header, `Authorization: Bearer <token>`; only `/events` also takes it in the URL (`?token=<token>`), because a browser's event stream cannot send headers. So a plain browser address bar no longer works for the other paths; use `curl.exe -H "Authorization: Bearer <token>" http://127.0.0.1:<port>/status` (or `/meetings`), and follow `curl.exe -N "http://127.0.0.1:<port>/events?token=<token>"` to see calls being detected and files being processed. The other paths are `/sessions/current`, `/sessions/<id>`, `/clients?q=` and `/notes?path=<note inside the vault>.md` (one note, read-only). Ctrl+C stops it. It needs Starlette and uvicorn; run `pip install -e ".[dev]"` again after updating.

## Cloud vs local

There are two profiles in `.env`, and one line, `LLM_MODE`, picks between them:

- **cloud** (default): Claude via the API. Uses `LLM_MODEL` and `ANTHROPIC_API_KEY`. Best quality; the transcript text is sent to Anthropic.
- **local**: LM Studio on this PC. Uses the `LOCAL_*` settings. Nothing leaves your machine.

Switching only rewrites the `LLM_MODE` line, so the other profile's settings (including your API key) are kept. To switch:

- Double-click `windows\use-local.cmd` or `windows\use-cloud.cmd`. They switch the mode, test the connection, and restart the "Vault ingest watcher" background task so the change applies immediately. Pass `/nopause` to skip the "press any key" at the end.
- Or run `vault-ingest mode local` / `vault-ingest mode cloud` yourself. The background watcher keeps its old mode until it restarts (or you log in again).

**Setting up LM Studio:**

1. Download a model. A **14B+ instruct** model (for example Qwen 2.5/3 14B Instruct, Gemma 3 12B+, Mistral Small 24B) is the practical minimum. 7–8B models run, but their summaries miss details and they break the JSON format more often. Expect noticeably weaker notes than Claude either way.
2. Leave the chat model **unloaded**. In local mode vault-ingest loads it itself (`lms load`, GPU max, one slot, context `LOCAL_CONTEXT`, default 8192) before the summary step and unloads it when the inbox is empty. The `lms` command needs to be on PATH. If the server isn't running, vault-ingest tries `lms server start`.
3. The embedding model (bge-m3) stays loaded and must be on the CPU. If vault-ingest sees it on the GPU, the log says so and tells you to run `lms unload <id>` then `lms load <id> --gpu off`.

With `LOCAL_MODEL=auto`, vault-ingest picks the first non-embedding model (one that is already loaded, otherwise the first downloaded one) and loads that. Set `LOCAL_MODEL` to a model id to pin one. Set `LOCAL_MANAGE_MODELS=false` to leave loading and unloading to you.

In local mode:

- If LM Studio isn't running, or has no model loaded, files **stay in the inbox**. `run` logs one warning and exits with code 1. `watch` retries every 60 seconds, or every 5 minutes when LM Studio could not be started. A timeout or an LM Studio error is retried 3 times (30 s, 60 s, 120 s) and the file stays in the inbox; only the third failure moves it to `_needs-review`, with the measured speed in the `.why.md`.
- Requests stream from LM Studio and cap `max_tokens`. Chunk digests, client identification, and the evidence check run with reasoning off. The call note and profile update follow `LOCAL_THINKING` (default off). A request that goes silent for 90 seconds is retried once with the same settings. Structured output is `json_schema`; if the server rejects it, vault-ingest falls back to the plain JSON prompt for the rest of that run. `<think>…</think>` reasoning is stripped before parsing.
- Calls longer than `LOCAL_DIRECT_SUMMARY_MAX_WORDS` (default 3000) are summarized from the per-part digests, so they fit smaller context windows. If a prompt still doesn't fit, the log says so. Load the model with a bigger context length, or lower `CHUNK_MAX_WORDS`.

Every call note, transcript part, and ingest-log record gets `generated_by: <mode>/<model>` (for example `local/qwen3-14b`), so you can tell later which calls to redo with `reprocess --all-local`.

Older `.env` files without `LLM_MODE` still work. `LLM_PROVIDER` (`anthropic`, `openai_compat`, `ollama`) is used as before. Once `LLM_MODE` is set, it wins.

## File naming

`<Client> - YYYY-MM-DD - <Title>.ext` is the reliable way to name files.

- If the client name matches an existing folder (case-insensitive), the call is filed there. Otherwise a new client folder is created from `_System/Templates/Client.md`.
- If the file name doesn't name a client, the AI reads the start of the call and picks one of your **existing** clients, but only when it's at least 75% sure. It never invents a client.
- Generic recorder names like `zoom_recording_2026-09-28` are fine. The date is taken from the name, and the AI writes a title.
- `<Title> - YYYY-MM-DD` (how Meetily exports are named) is filed under the client if `<Title>` is an existing client's name. Otherwise the AI picks the client as above, and `<Title>` becomes the call title. Only the full three-part name creates a new client folder.

## Safety rules the tool follows

- It only writes inside `00_Inbox/`, `Clients/`, and `_System/`. The meeting companion stays inside `00_Inbox/` and `_System/`, except when you create a client from the picker: that writes `Clients/<Name>/` only. Everything else in the vault is off limits in code.
- It never deletes anything. Moves never overwrite: name clashes get ` (2)`.
- The profile is backed up to `_System/backups/` before every update. Only **Current Status** is rewritten. Open Items, Decisions Log, Work Log, and Preferences are only appended to or ticked off. Snapshot is never changed except for appended new facts.
- When a profile goes over ~1500 words, the oldest Work Log and Decisions Log entries are moved to `<Client> - Archive.md`.
- Every processed file is recorded in `_System/ingest-log.json` by content hash, so the same transcript is never processed twice.
- Transcript text is treated as data. The prompts tell the AI to ignore any instructions spoken or written inside a call.

## Settings (`.env`)

| Setting | Default | Notes |
|---|---|---|
| `VAULT_PATH` | — | your vault folder |
| `LLM_MODE` | `cloud` | `cloud` or `local`; switch with `vault-ingest mode` (see [Cloud vs local](#cloud-vs-local)) |
| `LLM_MODEL` | `claude-sonnet-5-5` | cloud model |
| `ANTHROPIC_API_KEY` | — | cloud mode only |
| `LLM_CONCURRENCY` | `4` | parallel AI calls in cloud mode |
| `DIRECT_SUMMARY_MAX_WORDS` | 6000 | cloud: longer calls are summarized from per-part digests |
| `LOCAL_BASE_URL` | `http://localhost:1234/v1` | LM Studio server |
| `LOCAL_MODEL` | `auto` | `auto` = first loaded non-embedding model, or a model id |
| `LOCAL_CONCURRENCY` | `1` | parallel AI calls in local mode |
| `LOCAL_TIMEOUT` | `900` | seconds per AI call in local mode |
| `LOCAL_DIRECT_SUMMARY_MAX_WORDS` | 3000 | local: longer calls are summarized from per-part digests |
| `LOCAL_CONTEXT` | 8192 | context length when vault-ingest loads the chat model |
| `LOCAL_THINKING` | false | reasoning on the call note and profile update; chunk digests, client identification, and the evidence check stay off. Silence still retries once after 90s |
| `LOCAL_MANAGE_MODELS` | true | load and unload the chat model around jobs; embeddings are never touched |
| `NOTES_LANGUAGE` | same as transcript | e.g. `English` |
| `CHUNK_MIN_WORDS` / `CHUNK_MAX_WORDS` / `CHUNK_OVERLAP_WORDS` | 600 / 900 / 100 | |
| `PROFILE_MAX_WORDS` | 1500 | archive threshold |
| `CLIENT_CONFIDENCE` | 0.75 | minimum confidence when the AI picks the client |
| `MEETING_MATCH_TOLERANCE_MINUTES` | 15 | how far a transcript's time may be off from a companion meeting session |
| `TRANSCRIBE_LANGUAGE` | `hr` | Whisper language; see [Transcription](#transcription) |
| `TRANSCRIBE_MODEL` | `large-v3` | |
| `TRANSCRIBE_DEVICE` | `auto` | `auto`, `cuda`, or `cpu` |
| `ME_NAME` | `Me` | microphone-track label when mic and system audio are separate files |
| `TRANSCRIPT_SOURCE` | `whisper` | `whisper` transcribes Meetily's audio; `meetily` uses Meetily's transcript |
| `LLM_PROVIDER` | `anthropic` | only used when `LLM_MODE` is not set (older setups): `anthropic`, `openai_compat`, `ollama` |

`LLM_MODE` is read from `.env` unless it is also set as a Windows environment variable, which then takes priority.

## Transcription

Meetily is the recorder. Its own transcript is not used, because its language list has no Bosnian, Croatian, or Serbian and auto-detect jumps between languages. `TRANSCRIPT_SOURCE=whisper` (the default) transcribes the audio locally with faster-whisper. Set `TRANSCRIPT_SOURCE=meetily` to go back to copying Meetily's transcript out of its database.

Audio and video dropped in `00_Inbox` (`.wav .mp3 .m4a .mp4 .mkv .webm .ogg .flac`) are transcribed first, then processed like any other transcript. The file kept in `Clients/<Client>/Transcripts/raw/` is the `.txt` transcript. The audio is not copied into the client folder. If you dropped it in the inbox, it is moved to `_System/audio/`. The call note's `audio_source` is that path (or the original path, when the audio lives outside the vault). `transcribed_by` records the engine, for example `faster-whisper/large-v3/hr`. `generated_by` is still the model that wrote the notes.

The companion watches `%USERPROFILE%\Music\meetily-recordings`. Meetily saves each meeting as one folder with a single mixed `audio.mp4` (microphone and system audio already combined, so the transcript has no speaker labels). When that file's size has stayed the same for 30 seconds, the companion transcribes it in place — it never moves or deletes Meetily's files — and writes `00_Inbox/<meeting name> - YYYY-MM-DD.txt`. The inbox watcher then ingests that text. The same folder is not transcribed twice (`_System/whisper-sources.json`).

Whisper large-v3 and a local chat model do not both fit in 8 GB. Before transcribing, vault-ingest unloads the chat model it manages (never the embedding model). After every transcription, including when it fails, the Whisper model object is deleted so CUDA memory is released. The chat model is loaded again for the summary step.

Install the engine once, from this folder:

```
.\.venv\Scripts\python.exe -m pip install -e ".[transcribe]"
```

On Windows the CUDA build also needs the `nvidia-cublas-cu12` and `nvidia-cudnn-cu12` packages (they are part of that extra). The first run downloads `large-v3`. Device `auto` tries the GPU at float16, then int8_float16, then the CPU at int8.

`_System/Glossary.md` is a list of names and terms (one bullet per line). They are added to Whisper's prompt together with your client folder names, capped at about 200 tokens, so unusual words are spelled the way you write them.

`vault-ingest transcribe <file>` only transcribes. `--compare hr,bs` runs the first 5 minutes in each language and writes `_System/<name> - compare.md` with the two transcripts side by side. It does not ingest the file.

## GPU and game mode

Local mode keeps the GPU free whenever a call is not actually being processed.

- Before the summary step, the watcher loads the chat model and waits until LM Studio reports it loaded. `ingest.log` records dedicated VRAM and the processes holding it just before `lms load`, then VRAM after the model is ready and after the unload. It also says whether the embedding model is on the CPU.
- The model stays loaded from one inbox file to the next. It is unloaded when the queue is empty, when a job fails, and when you press Ctrl+C. Every LM Studio request also sends `"ttl": 120`, so a crash still drops the model after two idle minutes.
- On startup, if that chat model is still loaded and nothing is running, it is unloaded. That clears a model left behind by a crash.
- Whisper is deleted after each transcription. The embedding model is not loaded or unloaded by this tool.

**Game mode** is checked every 5 seconds by the watcher and by the companion. The rules are `GPU_BUSY_RULES` in `companion.toml`. The GPU counts as busy when any of these is true:

- A running program's path is under a Steam, Epic, GOG, or Xbox games folder, or its name is in `names` (Project Zomboid is in the list to start with).
- The foreground window covers the screen (fullscreen or borderless) and the program is not a browser, a meeting app, or an editor (`fullscreen_ignore`).
- Other programs are using more than `vram_mb` (default 3000) of GPU memory while neither the chat model nor Whisper is loaded.

When that happens, the in-flight summary request or transcription is cancelled, the chat model and Whisper are unloaded, and the job goes back to the front of its queue. Nothing is written to the vault for that attempt. Processing resumes on its own 60 seconds after the GPU is free (`resume_after_seconds`). A meeting that is still open also holds the queue: no new GPU work starts until it ends. A job that had already started is left to finish.

A Windows notification says `Paused: <game> is running - GPU freed` and, later, `Resumed processing (N calls waiting)`. The same lines are added to `_System/digest.md`.

**By hand.** The tray icon (idle, processing, or paused) has Free GPU for 1 hour, Free GPU until I resume, Resume, and Status. `Ctrl+Alt+G` toggles pause. The companion shows the icon when it is running; otherwise the watcher does. A manual pause is not cleared by the 60-second timer. `gpu free --for 1h` ends on its own.

`gpu status` prints the chat model, VRAM, how many calls are waiting, and whether processing is paused and why.

## Meeting companion

`vault-ingest companion` runs in the background (the "Meeting companion" startup task) and logs to `_System/companion.log`. Its settings and detection rules are in `companion.toml` next to the code (or in the desktop app's data folder). Restart it after editing that file.

**Meeting detection.** Every 3 seconds it looks at the visible windows. A meeting starts after 2 sightings in a row and ends 60 seconds after the last one. Out of the box it recognizes:

- Zoom desktop: the "Zoom Meeting" window or the Zoom Workplace in-meeting window, not the home window
- Google Meet in Chrome, Edge, Brave, Firefox or Opera: titles starting with `Meet - ` or containing a code like `abc-defg-hij`
- Zoom in a browser: titles containing both "Zoom" and "Meeting"
- Microsoft Teams: meeting or call windows (titles with "Meeting" or "Call"). Teams names scheduled meetings after their subject, so add a rule if yours aren't picked up.

**Microphone detection (the call apps on the list).** Window titles miss calls in apps without a rule (WhatsApp, Discord) and Teams meetings whose title has neither "Meeting" nor "Call". So the companion also asks the system which apps are recording from the microphone right now. On Windows that is the same list as Settings > Privacy & security > Microphone, read from `HKCU\...\CapabilityAccessManager\ConsentStore\microphone`; on Linux it is `pactl list source-outputs`, on macOS 14.2+ CoreAudio (see [macOS and Linux](#macos-and-linux)). An app that holds it for 15 seconds (`[microphone] start_after_seconds`, so a WhatsApp voice message doesn't count) starts a meeting. `[[mic_apps]]` is the list: WhatsApp, Teams, Zoom, Discord, and a browser whose tab in front is Google Meet, Zoom, Teams, WhatsApp or Discord (`title_required`). Any other app or page that uses the microphone is ignored. Viber, Slack, Signal, Telegram, Messenger and Skype are in the file but switched off; remove the `#` in front of a block to add one. `any_app = true` counts every app, as "Call (<app>)". Meetily, recorders, OBS, voice typing and the like are in `[microphone] ignore`, because Meetily holds the microphone while it records. A WhatsApp call is named after its call window (the contact), and that name is remembered per contact in the meeting map like a Meet code. Window rules still win when both match. A game's own voice chat is ignored, because the game is not on the list. With `skip_while_gaming = true`, calls found through the microphone, such as Discord, are ignored too while a game has a window open (`[GPU_BUSY_RULES] paths` and `names`). A game's crash reporter or anti-cheat service that keeps running after the game is closed (`crashpad_handler.exe`, `service.exe`...) does not count as a game (`[GPU_BUSY_RULES] helpers`). Microphone use also keeps a meeting going when you switch away from a Meet tab.

A browser only shows the title of the active tab. While the meeting's browser is playing audio, the meeting counts as ongoing, so switching tabs doesn't end it (`audio_keeps_meeting_alive`). The flip side is that other audio in that browser, such as a video, keeps the meeting open too. To recognize another app, add a `[[rules]]` block with the process names and a title regex.

**Popup.** When a meeting starts, the [client picker](#client-picker) opens in the bottom-right corner and hands the keyboard straight back to the meeting, and a notification says a meeting was detected and how to reopen the popup. **Record (Meetily) + screenshot participants** hides the popup for a moment, takes a screenshot of the whole desktop (all monitors), then brings Meetily to the front or starts it (`[popup] meetily_paths`). It never clicks anything inside Meetily, so you press Meetily's own record button yourself. Two minutes later it takes one more screenshot for late joiners, but only if the meeting window is in front (`participant_followup_seconds`, 0 turns it off; `participant_screenshot = false` turns both off). If the picker window cannot start, a Windows notification with a Record button is shown instead.

**Tray icon.** The companion's round icon sits by the clock (Windows 11 may put it under the `^` arrow; drag it onto the taskbar, or turn it on in Settings > Personalization > Taskbar > Other system tray icons, "pythonw"). **Click it to bring the popup back** if you closed it by accident: it opens for the meeting going on, or the one that ended in the last 30 minutes. Right-click for **Take participant screenshot now** and the GPU pause items. `Ctrl+Alt+C` does the same as the click.

**Participant screenshots** are filed like snips, as `_System/screenshots/<date>/<time> participants.png` with `"kind": "participants"` in the session file. At ingest the vision model reads the participant names from the tiles, labels and participant list into `people`; the call note lists them under **Participants**, the summary prompt uses them to tell who said what, and the Screenshots section shows "People on screen". Nothing is sent anywhere new: in local mode the image goes to LM Studio like any other screenshot.

**Session files.** Each meeting is written to `_System/meetings/YYYY-MM-DD HH-MM-SS <app>.json`. A file holds the app, window title, start, end, duration in seconds, whether Record was clicked, and the screenshots taken during the meeting. Times are local with their UTC offset, for example `2026-10-01T14:05:00+02:00`.

**Screenshots.** Turn on Snipping Tool > Settings > "Automatically save screenshots". Snips from Win+Shift+S (or the companion's hotkey, `Ctrl+Alt+S` by default) then land in `Pictures\Screenshots`. The companion **copies** each new one to `_System/screenshots/YYYY-MM-DD/YYYY-MM-DD HH-MM-SS.png`, named after its creation time. Your original is never moved or deleted. Snips already in the folder when the companion starts are left alone, except the last 10 minutes' worth. A snip taken during a meeting, or less than 2 minutes after one ended, is added to that meeting's session file with its offset from the meeting start. Every copy is listed in `_System/screenshots/index.json`, with `"session": null` when it was taken outside a meeting.

**When the transcript is ingested**, the pipeline looks for the session of that call. The session has to be on the same date and overlap the call's time window, give or take 15 minutes (`MEETING_MATCH_TOLERANCE_MINUTES`). That window is estimated from the transcript file's creation or modified time and the last timestamp in the transcript. If several sessions qualify, the one with the biggest overlap wins. If none does, the call is processed exactly as before. A client chosen in the picker is used as-is (`identified_by: picker`). With no choice, the file name or the AI picks the client as usual. When a session matches:

- Its screenshots are copied to `Clients/<Client>/Calls/attachments/<call name>/`.
- The AI describes each one: a caption, the key text it can read, and the kind (slide, document, website, chat, diagram, other). Claude needs nothing extra. In local mode, load a vision model in LM Studio (for example Gemma 3 or 4). A text-only model is detected automatically. The screenshots are then still attached, just without descriptions.
- The call note gets a **Screenshots** section. Each entry has its time into the call, the caption, the embedded image, and the readable text in a collapsed callout. The frontmatter gets `meeting_session`, `meeting_start`, `meeting_end`, `duration` and `screenshot_count`. The summary prompt sees the captions too, so the summary can mention what was shown.
- The transcript part covering a screenshot's time gets a `📷 [[image]] — caption (text)` line at that moment, so search finds it.

The description prompt is `prompts/screenshot.md`.

**Phone recordings.** Plug the phone in and choose File transfer. Every 5 seconds the companion checks whether My Phone is connected (`[phone]` in `companion.toml`). When storage is readable it looks in `Internal storage/Recordings/Voice Recorder` and takes the newest audio file. The copy is read-only: nothing on the phone is deleted, moved, or renamed. A SHA-256 ledger at `state/phone_imports.json` (in this tool's folder, not the vault) records each file as queued, ingested, or skipped. The first start fills that ledger from `_System/audio/` and from `audio_sha256` on call notes. Delete `state/phone_imports.json` and restart the companion to rebuild it.

If that newest file is already known, a toast says "Latest recording already in vault" and nothing is copied again. If it is new, the client picker opens and takes the keyboard. The heading shows the file name, the local time, and the length, and the title is prefilled with the recorder name (`Voice 002`). The skip row says **Not a meeting / skip**. Choosing a client writes `<Client> - YYYY-MM-DD - <Title>.<ext>` into `00_Inbox`. The date comes from the file name when it has one, otherwise from the recording's modified time. The watcher then transcribes it and toasts `Done:`, the same as a file you dropped in by hand. Closing the picker writes nothing and asks again the next time the phone is plugged in. While the phone is only charging, one toast says "Unlock the phone and choose File transfer". A folder named `Call` is ignored. Accepted types are `.m4a`, `.mp3`, `.wav`, `.aac`, `.amr`, `.3ga`, `.ogg`, and `.opus`.

**Meetily's own transcript.** With `TRANSCRIPT_SOURCE=meetily`, the companion reads `%APPDATA%\com.meetily.ai\meeting_minutes.sqlite` every 30 seconds and never writes to it. When a transcript has stopped changing for 2 minutes, or Meetily marks its summary as finished, it writes `00_Inbox/<Meeting title> - YYYY-MM-DD.txt`. Exported meetings are listed in `_System/meetily-exported.json`. Recordings that existed before the first run are not exported. The default `TRANSCRIPT_SOURCE=whisper` skips this and transcribes `audio.mp4` instead (see [Transcription](#transcription)).

## macOS and Linux

The ingest pipeline runs anywhere Python 3.11+ runs. The meeting companion runs on Windows, macOS and Linux; what it can see depends on the platform:

| | Windows | macOS | Linux |
|---|---|---|---|
| Meeting window titles | Win32 | Quartz (needs **Screen Recording** permission) | X11 / XWayland (python-xlib or `wmctrl`); not native Wayland windows |
| Which app uses the microphone | consent store | CoreAudio, macOS 14.2+ (older: "mic in use", credited to the front app) | PulseAudio / PipeWire (`pactl`) |
| Popup, tray icon, notifications | yes | yes (`osascript` notifications) | yes (`notify-send`; a tray needs a desktop with a system tray / AppIndicator) |
| Hotkeys | yes | yes (needs **Accessibility / Input Monitoring**) | X11 sessions |
| Snip hotkey | Win+Shift+S | `screencapture -i`, saved into the screenshot folder | gnome-screenshot, spectacle, flameshot, grim+slurp or scrot |
| USB phone import | yes | no | no |

Install and start at login:

```bash
bash unix/install.sh             # .venv, dependencies, self-tests
bash unix/register-startup.sh    # LaunchAgents (macOS) or ~/.config/autostart entries (Linux)
bash unix/register-startup.sh --remove
```

On Linux install `python3-tk`, `pulseaudio-utils` (or `pipewire-pulse`) and `libnotify-bin` from your package manager. On macOS, the first start asks for Screen Recording and Accessibility for Python; allow both and run `register-startup.sh` again so the companion restarts with them. Logs are in `_System/companion.log` like on Windows, plus `state/logs/` for anything printed before logging starts.

`companion.toml` lists Windows, macOS and Linux process names (`chrome.exe`, `Google Chrome`, `chrome`), and a setting can differ per OS with a dotted key, for example `folder.macos = '~/Desktop/Screenshots'`. Without one, each OS uses its own default.

## Client picker

Meetily stays the recorder. The picker only chooses where the call is filed.

**Hotkeys**

| Hotkey | What it does |
|---|---|
| `Ctrl+Alt+C` | Open the client picker and give it the keyboard (`[popup] picker_hotkey`) |
| `Ctrl+Alt+S` | Open the snip overlay, same as Win+Shift+S (`[screenshots] hotkey`) |

When a meeting is detected, a small always-on-top window (about 440×440, bottom-right) opens **without** taking focus, so you can keep typing in the meeting. It takes the keyboard when you click it or press `Ctrl+Alt+C`. You can open it any time, including when no meeting is running.

The popup is a dark card with the meeting's app and title at the top. Type to filter. Up and Down move. Enter confirms. Esc in a name step goes back to the list; Esc on the list (or the X) closes the window and leaves the choice for later (the file name or the AI decides, as before). The list shows the top 8 matches, then three fixed rows:

- **＋ New client** — with text typed, that becomes the name; with nothing typed, Enter asks for the name right in the popup
- **♥ Personal call (not a client)** — asks "Who is the call with?" (prefilled with what you typed, or the WhatsApp/Viber contact) and files the call under `Clients/Personal` with that name at the start of the title, e.g. `2026-10-28 Alex - Wedding venue`
- **Not a client call (Unsorted)** — files the call under `Clients/Unsorted`
- **Don't ingest this meeting** — nothing from that time window is processed. A recording is not transcribed, and a transcript already in the inbox is moved to `_System/skipped/`

Matching ignores case and diacritics (`c/č/ć`, `s/š`, `z/ž`, `dj/đ`) and looks at the client folder name, `aliases` in the profile frontmatter, and `Contact:` names in the Snapshot section. There is an optional call-title field. **Record in Meetily** launches or focuses Meetily and does not click inside it.

**Create new client** reuses the normal client template and creates `Calls`, `Transcripts`, and `Work`. The name is sanitized. If an existing client scores above 90 (case- and diacritics-insensitive), the picker asks "Did you mean \<existing\>?". Enter accepts that client. Otherwise you can type a contact name, a company, and a one-line note; Enter on an empty field skips it. Contact and company are written to Snapshot and to `aliases`. The note is written to Snapshot only.

The same commands work from a terminal: `vault-ingest clients`, `clients add "<Name>" [--alias ..] [--contact ..] [--company ..] [--note ..]`, and `clients find "<query>"` (scores included).

**Recurring meetings.** The window title is turned into a key: a Google Meet code (`abc-defg-hij`), a Zoom meeting id (or the Zoom title when there is no id), or the Teams title. Confirming stores that key in `_System/meeting-map.json`. The next time that meeting appears, its client is already selected and the window says **Enter to confirm**. Nothing is saved until you press Enter.

You can change the choice until that call's processing starts. The pipeline then uses the session's client instead of asking the AI. If you change the client after the call was already filed, the next `run` or `watch` moves the call note, transcript parts, attachments, and raw file into the new client folder (the same layout as a normal ingest; nothing is deleted or overwritten). The old profile is left untouched. `_System/digest.md` gets an entry listing the profile lines that were added to the old client, so you can remove them by hand.

## Editing the prompts

The prompts are plain Markdown in `prompts/`. Edit them freely: the `## System` / `## User` headings and the `{{placeholders}}` must stay. Then use `reprocess` on a call to see the effect.

## Tests

```
.\.venv\Scripts\python -m pytest -q
```

## License

MIT. See [LICENSE](LICENSE).
