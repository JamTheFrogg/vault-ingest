mod engine;
mod log;
mod mic;
mod recorder;

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::Instant;

use engine::{Engine, Info};
use mic::{Backend, Capture, Choice, Source};
use recorder::Recorder;
use serde::Serialize;
use serde_json::{json, Value};
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, Manager, PhysicalPosition, RunEvent, State, WebviewUrl, WebviewWindowBuilder, WindowEvent};
use tauri_plugin_global_shortcut::{GlobalShortcutExt, Shortcut, ShortcutState};

/// Popup sizes from the UX plan, in logical pixels: the bar, the bar folded to its top line, the picker card.
const POPUP_WIDTH: f64 = 360.0;
const POPUP_BAR: f64 = 64.0;
const POPUP_EDGE: i32 = 16;

/// Everything the shell itself holds: the recorder, the Settings meters, the shortcuts the engine asked for.
struct Shell {
    backend: Arc<dyn Backend>,
    recorder: Mutex<Option<Recorder>>,
    preview: Mutex<Option<[Capture; 2]>>,
    shortcuts: Mutex<HashMap<u32, String>>,
    mic: Mutex<Choice>,
}

impl Shell {
    fn new(backend: Arc<dyn Backend>) -> Self {
        Shell { backend, recorder: Mutex::default(), preview: Mutex::default(), shortcuts: Mutex::default(),
            mic: Mutex::default() }
    }

    /// `record start|stop|mark` from the engine, carried out; returns the recorder event to report back.
    fn record_command(&self, name: &str, data: &Value) -> Option<(&'static str, Value)> {
        match name {
            "record start" => {
                let folder = PathBuf::from(data["folder"].as_str().unwrap_or_default());
                let choice: Choice = serde_json::from_value(data["mic"].clone()).unwrap_or_else(|_| self.mic.lock().unwrap().clone());
                if folder.as_os_str().is_empty() {
                    return Some(("error", json!({ "folder": folder, "message": "No folder to record into." })));
                }
                let mut slot = self.recorder.lock().unwrap();
                if let Some(running) = slot.as_ref() {
                    let message = format!("A recording is already running into {}.", running.folder().display());
                    return Some(("error", json!({ "folder": folder, "message": message })));
                }
                match Recorder::start(self.backend.clone(), &folder, choice.clone()) {
                    Ok(rec) => {
                        *slot = Some(rec);
                        log::line(format!("recording into {} (microphone: {choice:?})", folder.display()));
                        Some(("recording", json!({ "folder": folder, "seconds": 0.0 })))
                    }
                    Err(e) => {
                        log::line(format!("could not record into {}: {e}", folder.display()));
                        Some(("error", json!({ "folder": folder, "message": e.to_string() })))
                    }
                }
            }
            "record stop" => {
                let rec = self.recorder.lock().unwrap().take()?;
                let folder = rec.folder().to_path_buf();
                match rec.stop() {
                    Ok(summary) => {
                        log::line(format!("recording stopped: {summary:?}"));
                        Some(("stopped", serde_json::to_value(summary).unwrap_or_default()))
                    }
                    Err(e) => {
                        log::line(format!("recording into {} failed at stop: {e}", folder.display()));
                        Some(("error", json!({ "folder": folder, "message": e.to_string() })))
                    }
                }
            }
            "record mark" => {
                let slot = self.recorder.lock().unwrap();
                let rec = slot.as_ref()?;
                Some(("mark", json!({ "folder": rec.folder(), "at": rec.mark() })))
            }
            _ => None,
        }
    }
}

/// Port and token of the engine, waiting while it starts. The one way the UI learns how to reach it.
#[tauri::command]
async fn engine_info(engine: State<'_, Engine>) -> Result<Info, ()> {
    let engine = engine.inner().clone();
    Ok(tauri::async_runtime::spawn_blocking(move || engine.info()).await.unwrap_or(Info::Stopped {
        error: "The shell could not wait for the engine.".into(),
    }))
}

#[tauri::command]
async fn restart_engine(app: AppHandle, engine: State<'_, Engine>) -> Result<Info, ()> {
    let engine = engine.inner().clone();
    Ok(tauri::async_runtime::spawn_blocking(move || {
        engine.stop();
        start_engine(&app, &engine);
        engine.info()
    })
    .await
    .unwrap_or(Info::Stopped { error: "The shell could not restart the engine.".into() }))
}

/// The recording in progress: time, marks, and both tracks' devices and levels. Polled by the popup.
#[tauri::command]
fn recorder_live(shell: State<'_, Shell>) -> Option<recorder::Live> {
    shell.recorder.lock().unwrap().as_ref().map(Recorder::live)
}

#[derive(Serialize)]
struct Devices {
    devices: Vec<mic::Device>,
    communications: bool,
}

#[tauri::command]
async fn mic_devices(shell: State<'_, Shell>) -> Result<Devices, ()> {
    let backend = shell.backend.clone();
    let devices = tauri::async_runtime::spawn_blocking(move || backend.microphones()).await.unwrap_or_default();
    Ok(Devices { devices, communications: mic::HAS_COMMUNICATIONS })
}

#[derive(Serialize)]
struct Meter {
    level: f32,
    status: mic::Status,
}

/// The Settings meters. A running recording is measured where it is; otherwise `mic_preview` opens streams.
#[tauri::command]
fn mic_levels(shell: State<'_, Shell>) -> Option<[Meter; 2]> {
    if let Some(live) = shell.recorder.lock().unwrap().as_ref().map(Recorder::live) {
        return Some([Meter { level: live.mic_level, status: live.mic }, Meter { level: live.system_level, status: live.system }]);
    }
    shell.preview.lock().unwrap().as_ref().map(|p| p.each_ref().map(|c| Meter { level: c.level(), status: c.status() }))
}

/// Open the meters for Settings (`Some`), or close them (`None`). Does nothing to a running recording.
#[tauri::command]
fn mic_preview(shell: State<'_, Shell>, choice: Option<Choice>) {
    let mut preview = shell.preview.lock().unwrap();
    match (choice, preview.as_ref()) {
        (None, _) => {
            if let Some(old) = preview.take() {
                std::thread::spawn(move || old.map(Capture::stop));
            }
        }
        (Some(choice), Some(running)) => running[0].choose(choice),
        (Some(choice), None) => {
            let start = Instant::now();
            *preview = Some([Capture::start(shell.backend.clone(), Source::Microphone(choice), start, None),
                Capture::start(shell.backend.clone(), Source::System, start, None)]);
        }
    }
}

/// A new pick in Settings: the meters and a running recording switch at once; the engine stores it.
#[tauri::command]
fn mic_select(shell: State<'_, Shell>, choice: Choice) {
    if let Some(rec) = shell.recorder.lock().unwrap().as_ref() {
        rec.choose_mic(choice.clone());
    }
    if let Some(p) = shell.preview.lock().unwrap().as_ref() {
        p[0].choose(choice.clone());
    }
    *shell.mic.lock().unwrap() = choice;
}

/// The popup's own size and whether it may take the keyboard: only the picker card does, and only
/// because the user opened it.
#[tauri::command]
fn popup_layout(app: AppHandle, height: f64, keyboard: bool) {
    let Some(popup) = app.get_webview_window("popup") else { return };
    let size = tauri::LogicalSize::new(POPUP_WIDTH, height);
    // GTK keeps a non-resizable window at least as tall as it was: resizable only for the change, so the bar can fold.
    // Not on Windows: the window library does not know that `show_popup_quietly` showed the popup, and every change of
    // such a flag makes it hide a window it takes for hidden (the popup would vanish when it folds during a call).
    #[cfg(target_os = "linux")]
    let _ = popup.set_resizable(true);
    let _ = popup.set_size(size);
    #[cfg(target_os = "linux")]
    let _ = popup.set_resizable(false);
    keep_on_screen(&popup, height);
    let _ = popup.set_focusable(keyboard);
    if keyboard {
        let _ = popup.show(); // Windows: the window library must know the popup is visible, or it will not focus it
        let _ = popup.set_focus();
    }
}

#[tauri::command]
fn popup_hide(app: AppHandle) {
    if let Some(popup) = app.get_webview_window("popup") {
        log::line("popup hidden");
        let _ = popup.set_focusable(false);
        #[cfg(windows)]
        win::show(&popup, windows::Win32::UI::WindowsAndMessaging::SW_HIDE);
        let _ = popup.hide();
    }
}

/// Shows the popup without activating it, so the call window keeps the keyboard. Once a window exists, the window
/// library shows it with `SW_SHOW`, which activates it even when it cannot be clicked into focus; on Windows the
/// popup is shown with `SW_SHOWNOACTIVATE` instead.
fn show_popup_quietly(popup: &tauri::WebviewWindow) {
    #[cfg(windows)]
    if win::show(popup, windows::Win32::UI::WindowsAndMessaging::SW_SHOWNOACTIVATE) {
        return;
    }
    let _ = popup.show();
}

#[cfg(windows)]
mod win {
    use windows::Win32::Foundation::HWND;
    use windows::Win32::UI::WindowsAndMessaging::{ShowWindowAsync, SHOW_WINDOW_CMD};

    /// `ShowWindowAsync` on the window's handle (this runs off the window's own thread).
    pub fn show(window: &tauri::WebviewWindow, cmd: SHOW_WINDOW_CMD) -> bool {
        let Ok(hwnd) = window.hwnd() else { return false };
        // SAFETY: a live window handle from the window library; ShowWindowAsync only posts a message to it
        let _ = unsafe { ShowWindowAsync(HWND(hwnd.0 as _), cmd) };
        true
    }
}

/// Bring the main window forward, on the meeting the popup was about.
#[tauri::command]
fn open_main(app: AppHandle, meeting: Option<String>) {
    show_main(&app);
    if let Some(meeting) = meeting {
        let _ = app.emit_to("main", "open-meeting", meeting);
    }
}

#[derive(Serialize)]
struct Platform {
    os: &'static str,
    content_protection: bool,
    shortcuts: bool,
}

#[tauri::command]
fn platform() -> Platform {
    let wayland = cfg!(target_os = "linux") && (std::env::var_os("WAYLAND_DISPLAY").is_some()
        || std::env::var("XDG_SESSION_TYPE").is_ok_and(|t| t == "wayland"));
    Platform { os: std::env::consts::OS, content_protection: !cfg!(target_os = "linux"), shortcuts: !wayland }
}

fn start_engine(app: &AppHandle, engine: &Engine) {
    // development: this checkout, as a plain path (no `\\?\` prefix on Windows, no `..` parts)
    let repo = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let repo = dunce::canonicalize(&repo).unwrap_or(repo);
    let resources = app.path().resource_dir().ok();
    let launch = engine::launch(std::env::var_os(engine::ENGINE_ENV), resources.as_deref(), &repo, std::process::id());
    if launch.bundled {
        // an installed app cannot write next to its program files: settings live in the per-user app folder
        let home = app.path().app_local_data_dir().ok();
        if let Some(dir) = &home {
            let _ = std::fs::create_dir_all(dir);
        }
        engine.start(launch, home.clone(), home);
    } else {
        engine.start(launch, Some(repo), None);
    }
}

fn show_main(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

/// Right edge of the screen, vertically centred, 16 px in: clear of the call buttons Meet and Zoom keep
/// along the bottom and Teams along the top.
fn place_popup(popup: &tauri::WebviewWindow, height: f64) {
    let Ok(Some(monitor)) = popup.current_monitor().or_else(|_| popup.primary_monitor()) else { return };
    let area = monitor.work_area();
    let scale = monitor.scale_factor();
    let (w, h) = ((POPUP_WIDTH * scale) as i32, (height * scale) as i32);
    let x = area.position.x + area.size.width as i32 - w - (POPUP_EDGE as f64 * scale) as i32;
    let y = area.position.y + (area.size.height as i32 - h) / 2;
    let _ = popup.set_position(PhysicalPosition::new(x, y));
}

/// The popup keeps its top edge when it grows or folds (it must not move under the pointer); it moves up only
/// as far as needed to stay on the screen.
fn keep_on_screen(popup: &tauri::WebviewWindow, height: f64) {
    let (Ok(Some(monitor)), Ok(pos)) = (popup.current_monitor(), popup.outer_position()) else { return };
    let area = monitor.work_area();
    let bottom = area.position.y + area.size.height as i32 - (POPUP_EDGE as f64 * monitor.scale_factor()) as i32;
    let h = (height * monitor.scale_factor()) as i32;
    if pos.y + h > bottom {
        let _ = popup.set_position(PhysicalPosition::new(pos.x, (bottom - h).max(area.position.y)));
    }
}

fn quit(app: &AppHandle) {
    app.state::<Engine>().stop();
    app.exit(0);
}

/// A recorder event for the engine (it decides what follows) and the windows (they redraw).
fn report(app: &AppHandle, state: &str, data: Value) {
    app.state::<Engine>().send(&format!("recorder {state} {data}"));
    let _ = app.emit("recorder", json!({ "state": state, "data": data }));
}

/// The engine's `@@` lines. It decides; the shell carries out.
fn on_engine(app: &AppHandle, name: &str, data: Value) {
    let shell = app.state::<Shell>();
    match name {
        "ready" => {
            // a recording outlives an engine restart: tell the new engine about it
            if let Some(live) = shell.recorder.lock().unwrap().as_ref().map(Recorder::live) {
                report(app, "recording", json!({ "folder": live.folder, "seconds": live.seconds }));
            }
        }
        "config" => apply_config(app, &data),
        "popup show" => {
            let Some(popup) = app.get_webview_window("popup") else { return };
            if !popup.is_visible().unwrap_or(false) {
                let height = popup.inner_size().ok().and_then(|s| popup.scale_factor().ok().map(|f| s.height as f64 / f))
                    .unwrap_or(POPUP_BAR);
                place_popup(&popup, height);
            }
            let activate = data["activate"].as_bool().unwrap_or(false);
            let _ = popup.set_focusable(activate);
            if activate {
                let _ = popup.show();
                let _ = popup.set_focus();
            } else {
                show_popup_quietly(&popup);
            }
            // Windows can give a hidden-then-shown window its taskbar button back: take it away again each time
            let _ = popup.set_skip_taskbar(true);
            log::line(if activate { "popup shown with the keyboard" } else { "popup shown without focus" });
            let _ = app.emit_to("popup", "popup-show", data);
        }
        "popup hide" => popup_hide(app.clone()),
        "main show" => show_main(app),
        "record start" | "record stop" | "record mark" => {
            if let Some((state, data)) = shell.record_command(name, &data) {
                report(app, state, data);
            }
        }
        _ => {}
    }
}

/// `@@ config {"hotkeys": {action: combo}, "content_protected": bool, "mic": choice}`. Shortcuts that cannot
/// be registered go back to the engine, which shows them in Settings.
fn apply_config(app: &AppHandle, data: &Value) {
    let shell = app.state::<Shell>();
    if let Ok(choice) = serde_json::from_value::<Choice>(data["mic"].clone()) {
        *shell.mic.lock().unwrap() = choice;
    }
    if let Some(popup) = app.get_webview_window("popup") {
        let _ = popup.set_content_protected(data["content_protected"].as_bool().unwrap_or(true));
    }
    let keys = app.global_shortcut();
    let _ = keys.unregister_all();
    let mut map = shell.shortcuts.lock().unwrap();
    map.clear();
    let mut failed = serde_json::Map::new();
    for (action, combo) in data["hotkeys"].as_object().into_iter().flatten() {
        let Some(combo) = combo.as_str().filter(|c| !c.trim().is_empty()) else { continue };
        let result = combo.parse::<Shortcut>().map_err(|e| e.to_string())
            .and_then(|s| keys.register(s).map(|_| s).map_err(|e| e.to_string()));
        match result {
            Ok(shortcut) => {
                map.insert(shortcut.id(), action.clone());
            }
            Err(e) => {
                failed.insert(action.clone(), e.into());
            }
        }
    }
    drop(map);
    app.state::<Engine>().send(&format!("shortcuts {}", json!({ "failed": failed })));
}

pub fn run() {
    tauri::Builder::default()
        // first: a second launch only brings the running window forward
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| show_main(app)))
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_dialog::init())
        // start at login: the app starts hidden in the tray (`--hidden`)
        .plugin(tauri_plugin_autostart::init(tauri_plugin_autostart::MacosLauncher::LaunchAgent, Some(vec!["--hidden"])))
        .plugin(tauri_plugin_global_shortcut::Builder::new()
            .with_handler(|app, shortcut, event| {
                if event.state() == ShortcutState::Pressed {
                    let action = app.state::<Shell>().shortcuts.lock().unwrap().get(&shortcut.id()).cloned();
                    if let Some(action) = action {
                        app.state::<Engine>().send(&format!("hotkey {action}"));
                    }
                }
            })
            .build())
        .manage(Engine::default())
        .invoke_handler(tauri::generate_handler![engine_info, restart_engine, recorder_live, mic_devices, mic_levels,
            mic_preview, mic_select, popup_layout, popup_hide, open_main, platform])
        .setup(|app| {
            let handle = app.handle();
            if let Ok(dir) = handle.path().app_log_dir() {
                log::init(&dir);
            }
            let hidden = std::env::args().any(|a| a == "--hidden");
            log::line(format!("vault-ingest {} on {} starting{}", env!("CARGO_PKG_VERSION"), std::env::consts::OS,
                if hidden { " in the tray (--hidden)" } else { "" }));
            app.manage(Shell::new(Arc::new(mic::Cpal::default())));
            // The main window is created hidden and without focus (tauri.conf.json), so start at login leaves the app in
            // the tray. Without `focus: false` the web view takes the keyboard although nothing is on the screen.
            if !hidden {
                show_main(handle);
            }
            // Created hidden, never focused on its own; it may take the keyboard only when the user opens the picker.
            WebviewWindowBuilder::new(handle, "popup", WebviewUrl::App("index.html".into()))
                .title("vault-ingest call")
                .inner_size(POPUP_WIDTH, POPUP_BAR)
                .resizable(false)
                .decorations(false)
                .always_on_top(true)
                .skip_taskbar(true)
                .visible(false)
                .focused(false)
                .focusable(false)
                .content_protected(true)
                .background_color(tauri::window::Color(0x21, 0x1c, 0x19, 0xff))
                .build()?;

            let link = handle.clone();
            app.state::<Engine>().set_handler(Arc::new(move |name, data| on_engine(&link, name, data)));
            start_engine(handle, &app.state::<Engine>());

            let open = MenuItem::with_id(handle, "open", "Open vault-ingest", true, None::<&str>)?;
            let popup = MenuItem::with_id(handle, "popup", "Show call popup", true, None::<&str>)?;
            let quit_item = MenuItem::with_id(handle, "quit", "Quit", true, None::<&str>)?;
            let menu = Menu::with_items(handle, &[&open, &popup, &PredefinedMenuItem::separator(handle)?, &quit_item])?;
            let mut tray = TrayIconBuilder::with_id("main")
                .tooltip("vault-ingest")
                .menu(&menu)
                .show_menu_on_left_click(false)
                .on_menu_event(|app, event| match event.id().as_ref() {
                    "open" => show_main(app),
                    "popup" => app.state::<Engine>().send("tray click popup"),
                    "quit" => quit(app),
                    _ => {}
                })
                .on_tray_icon_event(|tray, event| {
                    if let TrayIconEvent::Click { button: MouseButton::Left, button_state: MouseButtonState::Up, .. } = event {
                        show_main(tray.app_handle());
                    }
                });
            if let Some(icon) = handle.default_window_icon() {
                tray = tray.icon(icon.clone());
            }
            tray.build(handle)?;
            Ok(())
        })
        .on_window_event(|window, event| {
            // closing the window keeps the app in the tray, so it can keep noticing calls; Quit is in the tray menu
            if let WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                let _ = window.hide();
            }
        })
        .build(tauri::generate_context!())
        .expect("error while building the app")
        .run(|app, event| {
            if let RunEvent::Exit = event {
                // a recording in progress is finished cleanly before the app goes
                if let Some(rec) = app.state::<Shell>().recorder.lock().unwrap().take() {
                    let _ = rec.stop();
                }
                app.state::<Engine>().stop(); // also on log-off or when the OS ends the app
            }
        });
}

#[cfg(test)]
mod tests {
    use super::*;
    use mic::fake::{dev, FakeBackend};
    use std::time::Duration;

    fn wait_for(what: &str, mut ok: impl FnMut() -> bool) {
        let deadline = Instant::now() + Duration::from_secs(5);
        while !ok() {
            assert!(Instant::now() < deadline, "timed out waiting for {what}");
            std::thread::sleep(Duration::from_millis(10));
        }
    }

    /// The "driver" of one fake device: audio into, or a failure of, the newest stream opened on it.
    fn newest(backend: &FakeBackend, id: &str) -> mic::fake::Opened {
        let opened = backend.opened.lock().unwrap();
        let (i, d, e) = opened.iter().rev().find(|(i, _, _)| i == id).expect("not opened");
        (i.clone(), d.clone(), e.clone())
    }

    fn feed(backend: &FakeBackend, id: &str, value: f32) {
        let (_, data, _) = newest(backend, id);
        (data.lock().unwrap())(48_000, 2, &vec![value; 9_600]); // 100 ms of 48 kHz stereo
    }

    fn peak(path: &Path) -> i16 {
        hound::WavReader::open(path).unwrap().samples::<i16>().map(|s| s.unwrap().saturating_abs()).max().unwrap_or(0)
    }

    /// Record in the popup -> the engine's `record start` -> two WAV files; a second call, the default microphone
    /// and the default output changing mid-recording, then Stop.
    #[test]
    fn records_both_tracks_from_the_engine_commands() {
        let root = std::env::temp_dir().join(format!("vi-shell-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        let folder = root.join("Müşteri görüşme").join("2026-12-20 10-00-00 Google Meet"); // spaces, non-ASCII
        let backend = FakeBackend::with(vec![dev("array", "Microphone Array", true, false), dev("headset", "Headset", false, false)]);
        *backend.output.lock().unwrap() = Some(dev("speakers", "Speakers", true, false));
        let shell = Shell::new(backend.clone());

        let start = json!({ "folder": folder, "mic": { "kind": "default" } });
        assert_eq!(shell.record_command("record start", &start).unwrap().0, "recording");
        wait_for("both streams", || { let o = backend.opens(); o.contains(&"array".into()) && o.contains(&"speakers".into()) });

        // a second call starts during the recording: the engine asks again, the shell refuses, the first goes on
        let second = root.join("second");
        let (state, data) = shell.record_command("record start", &json!({ "folder": second })).unwrap();
        assert_eq!(state, "error");
        assert!(data["message"].as_str().unwrap().contains("already running") && !second.join("mic.wav").exists());

        for _ in 0..3 {
            feed(&backend, "array", 0.2);
            feed(&backend, "speakers", 0.3);
            std::thread::sleep(Duration::from_millis(100));
        }
        // the headset becomes the default microphone; the array's stream is invalidated
        *backend.mics.lock().unwrap() = vec![dev("array", "Microphone Array", false, false), dev("headset", "Headset", true, false)];
        (newest(&backend, "array").2.lock().unwrap())(mic::Fault::Lost("StreamInvalidated".into()));
        // the default output changes too (speakers to HDMI); the next device check moves the system track
        *backend.output.lock().unwrap() = Some(dev("hdmi", "HDMI Audio", true, false));
        wait_for("the new devices", || { let o = backend.opens(); o.contains(&"headset".into()) && o.contains(&"hdmi".into()) });
        for _ in 0..3 {
            feed(&backend, "headset", 0.25);
            feed(&backend, "hdmi", 0.35);
            std::thread::sleep(Duration::from_millis(100));
        }
        let (state, mark) = shell.record_command("record mark", &Value::Null).unwrap();
        assert!(state == "mark" && mark["at"].as_f64().unwrap() > 0.5);

        let (state, summary) = shell.record_command("record stop", &Value::Null).unwrap();
        assert_eq!(state, "stopped");
        assert_eq!(summary["samples"][0], summary["samples"][1]);
        assert!(summary["seconds"].as_f64().unwrap() > 2.0);
        let length = |n: &str| hound::WavReader::open(folder.join(n)).unwrap().duration();
        assert_eq!(length("mic.wav"), length("system.wav"));
        assert_eq!(u64::from(length("mic.wav")), summary["samples"][0].as_u64().unwrap());
        assert!(peak(&folder.join("mic.wav")) > 1000 && peak(&folder.join("system.wav")) > 1000, "a track is silent");
        let info: Value = serde_json::from_slice(&std::fs::read(folder.join(recorder::INFO_FILE)).unwrap()).unwrap();
        assert_eq!((&info["finished"], &info["mic"], &info["system"]), (&json!(true), &json!("Headset"), &json!("HDMI Audio")));
        assert_eq!(info["marks"].as_array().unwrap().len(), 1);

        assert!(shell.record_command("record stop", &Value::Null).is_none()); // Stop twice: nothing to do
        assert!(shell.record_command("record mark", &Value::Null).is_none());
        // and the next call records again, into its own folder
        assert_eq!(shell.record_command("record start", &json!({ "folder": second })).unwrap().0, "recording");
        assert_eq!(shell.record_command("record stop", &Value::Null).unwrap().0, "stopped");
        std::fs::remove_dir_all(root).unwrap();
    }
}
