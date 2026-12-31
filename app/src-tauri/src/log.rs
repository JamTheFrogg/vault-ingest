//! The shell's own log: `shell.log` in the app's log folder, and the same lines on stderr (the terminal
//! of `tauri dev`). It says which sound system and devices are used, when the popup was shown, what each
//! recording wrote and why the engine stopped. The engine's log is the vault's `_System/companion.log`.

use std::fs::{File, OpenOptions};
use std::io::Write;
use std::path::Path;
use std::sync::{Mutex, OnceLock};
use std::time::{SystemTime, UNIX_EPOCH};

pub const NAME: &str = "shell.log";
const KEEP_BYTES: u64 = 1_000_000;

static FILE: OnceLock<Mutex<File>> = OnceLock::new();

/// Open the file; until then lines go to stderr only. A file over 1 MB is kept once as `shell.log.old`.
pub fn init(dir: &Path) {
    let path = dir.join(NAME);
    if std::fs::create_dir_all(dir).is_err() {
        return;
    }
    if std::fs::metadata(&path).is_ok_and(|m| m.len() > KEEP_BYTES) {
        let _ = std::fs::rename(&path, dir.join(format!("{NAME}.old")));
    }
    if let Ok(file) = OpenOptions::new().create(true).append(true).open(&path) {
        let _ = FILE.set(Mutex::new(file));
    }
}

pub fn line(text: impl AsRef<str>) {
    let row = format!("{} {}", stamp(SystemTime::now()), text.as_ref());
    eprintln!("{row}");
    if let Some(file) = FILE.get() {
        let mut file = file.lock().unwrap();
        let _ = writeln!(file, "{row}").and_then(|_| file.flush());
    }
}

/// `2026-11-15 14:05:09Z`. UTC, because the standard library does not know the local time zone.
fn stamp(at: SystemTime) -> String {
    let secs = at.duration_since(UNIX_EPOCH).map_or(0, |d| d.as_secs());
    let (days, rest) = (secs / 86_400, secs % 86_400);
    // days since 1970-01-01 to a calendar date (Howard Hinnant's civil_from_days)
    let z = days as i64 + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1_460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let (day, month) = (doy - (153 * mp + 2) / 5 + 1, if mp < 10 { mp + 3 } else { mp - 9 });
    let year = yoe + era * 400 + i64::from(month <= 2);
    format!("{year:04}-{month:02}-{day:02} {:02}:{:02}:{:02}Z", rest / 3_600, rest % 3_600 / 60, rest % 60)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    #[test]
    fn stamps_in_utc() {
        let at = |secs| stamp(UNIX_EPOCH + Duration::from_secs(secs));
        assert_eq!(at(0), "1970-01-01 00:00:00Z");
        assert_eq!(at(1_794_751_509), "2026-11-15 14:05:09Z");
        assert_eq!(at(1_709_251_199), "2024-02-29 23:59:59Z"); // a leap day
        assert_eq!(at(1_735_689_600), "2025-01-01 00:00:00Z");
    }
}
