# First run of the desktop app on Windows

The shell (Rust), the recorder and the call popup were written on Linux. On Windows every test suite passes and the app
starts, and the popup's window behaves with a pretended recording (2026-12-31), but recording, the tray, the shortcuts and a
real call have not been tried there. This page is that first run: what to do, what you should see, and what to send back when something differs.

All commands are for Git Bash, from the repo folder.

## What to send back

When a step does not look like the text says, send:

1. **The step number** and what you saw instead (a screenshot of the whole screen, not only the window).
2. **`shell.log`**: `%LOCALAPPDATA%\io.github.jamthefrogg.vault-ingest\logs\shell.log`
   (Git Bash: `cat "$LOCALAPPDATA/io.github.jamthefrogg.vault-ingest/logs/shell.log"`). It says which sound system
   and devices were used, when the popup was shown, how the engine started or why it stopped, and what each recording
   wrote.
3. **The engine log**: `.devdata/vault/_System/companion.log` (in a dev run; the vault's `_System/companion.log` in an
   installed app).
4. **The terminal output**: `.devlogs/dev.log` (every dev run writes it).

## Most likely failures, and what they look like

| What you see | Likely cause | Send |
|---|---|---|
| `bash scripts/dev.sh dev` stops while compiling, with a linker or `rc.exe` error | the C++ build tools or the Windows SDK are missing | the last 40 lines of `.devlogs/dev.log`, and `bash scripts/dev.sh check` |
| The window opens and says the engine stopped: "Could not start ..." | `.venv` is missing or was made for another Python | `bash scripts/dev.sh check`, `shell.log` |
| The window says the engine stopped: "It exited (code 1): ... already running" | the old meeting companion (or another `serve`) holds the vault lock | stop the old companion (step 0), then Restart in the window |
| The rail says "Starting the engine" for more than 30 seconds | the shell did not read the engine's ready line | `shell.log` (is there an `engine: ready on port` line?), `companion.log` (is there `API on`?) |
| A black console window flashes when the app starts | the engine was started with a console | a screenshot, `shell.log` |
| The popup takes the keyboard from the call (typing in Meet stops working when it appears) | the no-activate show did not work | a screenshot, `shell.log` (look for "popup shown without focus") |
| The popup has a button in the taskbar | Windows gave the hidden window its taskbar button back | a screenshot of the taskbar |
| Record shows "Could not record: ..." | a device could not be opened, or the folder exists | the message, `shell.log` |
| `system.wav` is silent while sound was playing | WASAPI loopback did not open on the default output | `shell.log` (the "audio:" and "recording" lines), the output device name |
| Settings lists some shortcuts as not registered | the old companion still holds the same shortcuts (Ctrl+Alt+C, S, R, G) | nothing, if the old companion is running; otherwise the Settings screenshot |

## 0. Before the first run

```bash
bash scripts/dev.sh check     # every line should say a version or "installed", none MISSING
bash scripts/dev.sh setup     # .venv, Python packages, UI packages
bash scripts/dev.sh test      # pytest, UI tests, cargo test: all "ok"
```

If one of them fails, stop here and send `.devlogs/test.log`.

The dev run uses its own settings and an empty vault in `.devdata/`; your real vault and your `.env` are not touched.
The old meeting companion keeps working next to it, but both would notice the same call and both want the same
shortcuts. For the call test (step 4), stop the old companion first:

```bash
MSYS_NO_PATHCONV=1 schtasks /End /TN "Meeting companion"
```

(Start it again afterwards with `/Run` instead of `/End`.)

## 1. The microphone and the system sound, without the app

This records 20 seconds straight from the recorder code, so a sound problem is found before the windows are involved.

```bash
mkdir -p .devdata/probe && rm -f .devdata/probe/*.wav .devdata/probe/recording.json
cd app/src-tauri
VI_RECORD_DIR="$(cygpath -w ../../.devdata/probe)" VI_RECORD_SECONDS=20 \
  cargo test real_devices -- --ignored --nocapture
cd ../..
```

While it runs: play a YouTube video (any speech) and talk into the microphone. At about 10 seconds, switch the output
(headset to speakers, or the other way) in the Windows sound menu.

**Expected**: the first lines name your microphone and your output device; a line appears when the output switch
happened (`rebuilds=` goes up or the device name changes); the last line says `MATCH`.

Then check both files (both should be about 20 s, with the system track not silent):

```bash
.venv/Scripts/python - .devdata/probe <<'EOF'
import sys, wave, array, pathlib
for name in ("mic.wav", "system.wav"):
    with wave.open(str(pathlib.Path(sys.argv[1]) / name)) as w:
        a = array.array("h", w.readframes(w.getnframes()))
        print(f"{name}: {w.getnframes() / w.getframerate():.2f} s, {w.getframerate()} Hz, peak {max(map(abs, a), default=0)}")
EOF
```

**Expected**: two equal lengths, 16000 Hz, and a peak in the thousands on both. A system peak under 100 means the
loopback recorded silence. Listen to both files as well.

## 2. Start the app

```bash
bash scripts/dev.sh dev
```

The first build takes several minutes.

**Expected**:
- one window, "vault-ingest", dark; no console window flashing anywhere;
- a vault-ingest icon in the tray (it may sit in the hidden-icons overflow);
- after a few seconds the window shows the (empty) Meetings screen, not an engine error;
- `shell.log` has `starting`, `audio: Wasapi host`, `engine: started ...` and `engine: ready on port ...`.

Then:
1. Close the window with the X. **Expected**: the window goes, the tray icon stays, the app keeps running.
2. Left-click the tray icon. **Expected**: the window comes back.
3. Run `bash scripts/dev.sh dev` a second time in another terminal while the first runs. **Expected**: no second
   window; the first one comes to the front (single instance). Stop the second terminal with Ctrl+C.
4. Settings → Recording: the microphone list shows your devices; both meters move when you talk and when sound plays.
5. Tray menu → **Show call popup**. **Expected**: a small dark bar at the right edge of the screen, vertically centred,
   always on top, **no taskbar button**. Press Win+Shift+S (or start a Teams/Meet screen share preview): the popup
   should not appear in the capture (it is hidden from screen sharing by default).

## 3. Record from the main window (no call)

Click Record in the left rail. **Expected**: the rail button turns into Stop with a running clock, and the Meetings
list shows a "Recording" row. With no call there is no popup; Ctrl+Alt+C (or tray → Show call popup) opens it on this
recording, with two meters (mic, system). Play sound and talk for 30 seconds, then click **Stop** in the rail.

**Expected**: the row says it is waiting to transcribe; `.devdata/recordings/<date time> Recording/` holds
`mic.wav`, `system.wav`, `recording.json` (with `"finished": true`) and `metadata.json`. Check the two WAVs with the
script from step 1 (point it at that folder). Nothing else opened: no Meetily, no other program.

## 4. A real call: the one-click path

Old companion stopped (step 0), app running.

1. Start or join a call (Google Meet in the browser is enough; a test meeting with yourself works).
   **Expected**: within about 15 seconds the popup appears at the right edge. **The call window keeps the keyboard**:
   type in the Meet chat right after the popup appears; the letters must go to Meet.
2. Click **Record in the popup**. **Expected**: it records at once, in the popup. Nothing else opens (no Meetily, no
   second window). The clock runs; the mic meter moves when you talk, the system meter when the other side talks or a
   video plays.
3. During the recording, unplug the headset (or switch the default output and input in the Windows sound menu).
   **Expected**: the popup may show a problem line for a second or two, then both meters move again on the new
   devices. `shell.log` shows the switch.
4. Click **Stop in the popup**, or leave the call (the recording stops by itself about a minute after the call window
   closes).
5. **Expected**: the popup follows the recording: waiting to transcribe, transcribing, writing notes, note ready.
   The recording folder has both tracks with equal length (step 1's script), the system track not silent and audible
   where the other side spoke. The transcript has your lines labelled as you and the other side's as the other side.

Transcription needs the speech model; if the popup says it cannot transcribe, open Settings → AI engine and download
what it lists, then send `companion.log` if it still fails.

## 5. Start at login

Settings → General → start at login on. Sign out and in again. **Expected**: no window opens; the tray icon is there
and the popup still appears on the next call. `shell.log` has `starting in the tray (--hidden)`.

## What was checked before this page was written

- On Windows 11: the Python, UI and Rust tests pass, and the app starts from source (window, WASAPI host, engine).
- On Linux: the shell's record path from the engine's `record start` to two equal WAV files, with a second call during
  the recording and both default devices changing mid-recording (`records_both_tracks_from_the_engine_commands`); the
  engine side from the popup's Record and Stop and the rail's Record to a transcript in the inbox, with Meetily and every
  other program start refused (`tests/test_recording.py`).
- On Windows, with a pretended recording: the popup appears without taking the keyboard, folds and stays visible, and a start
  in the tray leaves the keyboard alone.
- Not checked anywhere: WASAPI loopback, the popup over a real call and its taskbar behaviour, screen-capture exclusion, global
  shortcuts, the tray, single instance and start at login on Windows. That is what steps 1 to 5 are for.
