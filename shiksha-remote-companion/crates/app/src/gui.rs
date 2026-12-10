//! Windowed start: what happens when a person double-clicks `shiksha-companion.exe`.
//!
//! * Server: production unless `api-base.txt` sits next to the exe (testing only).
//! * Server signing key (needed for remote control): `trust-key.txt` next to the exe, or the
//!   key built in with `SHIKSHA_TRUST_KEY` at build time.
//! * Not paired with that server: the window offers "Pair this computer". Pairing still ends
//!   in the native confirmation window, which only a real person can answer.
//! * Paired: runs exactly as the command line does, and the window shows the state.
//!
//! Closing the window ends the companion, as closing the old console window did.

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

use shiksha_companion_platform_windows::app_window::{
    another_instance_running, friendly_error, message_box, pairing_failed, run_app_window, AppView, Phase,
};

use crate::{pair_now, run_device, Args, Ctx, Status};

pub const DEFAULT_API_BASE: &str = "https://api.shikshacom.com/api/sessions/collaboration/v1";

/// The production signing key, when the build was given one.
const BUILT_IN_TRUST_KEY: Option<&str> = option_env!("SHIKSHA_TRUST_KEY");

fn exe_dir() -> Option<PathBuf> {
    std::env::current_exe().ok()?.parent().map(|p| p.to_path_buf())
}

fn first_line(name: &str) -> Option<String> {
    let text = std::fs::read_to_string(exe_dir()?.join(name)).ok()?;
    let line = text.lines().next()?.trim().trim_start_matches('\u{feff}').to_string();
    (!line.is_empty()).then_some(line)
}

/// Plain HTTP is allowed only to this computer itself (a developer's local server).
fn is_loopback_http(base: &str) -> bool {
    ["http://127.0.0.1", "http://localhost", "http://[::1]"]
        .iter()
        .any(|p| base.strip_prefix(p).map_or(false, |rest| rest.is_empty() || rest.starts_with(':') || rest.starts_with('/')))
}

fn settings() -> Args {
    let api_base = first_line("api-base.txt").unwrap_or_else(|| DEFAULT_API_BASE.to_string());
    let trust = first_line("trust-key.txt").or_else(|| BUILT_IN_TRUST_KEY.map(str::to_string));
    Args {
        dev_http: is_loopback_http(&api_base),
        api_base,
        pair: false,
        trust_keys: trust.into_iter().collect(),
    }
}

pub fn run() -> ! {
    if another_instance_running() {
        message_box("Shiksha Companion is already running. Look for its window on the taskbar.");
        std::process::exit(0);
    }
    let view = Arc::new(Mutex::new(AppView::starting()));
    let pair = Arc::new(AtomicBool::new(false));
    let status = Status(Some(view.clone()));
    {
        let (status, pair) = (status.clone(), pair.clone());
        let spawned = thread::Builder::new().name("companion".into()).spawn(move || {
            if let Err(e) = companion(&status, &pair) {
                let msg = friendly_error(&e);
                status.update(|v| {
                    v.phase = Phase::Stopped(msg);
                    v.note.clear();
                });
            }
        });
        if spawned.is_err() {
            message_box("Shiksha Companion could not start.");
            std::process::exit(1);
        }
    }
    if let Err(e) = run_app_window(view, pair) {
        message_box(&format!("Shiksha Companion could not open its window: {e}"));
        std::process::exit(1);
    }
    std::process::exit(0);
}

fn companion(status: &Status, pair: &AtomicBool) -> Result<(), String> {
    let ctx = Ctx::open(settings())?;
    while ctx.pairing(true)?.is_none() {
        status.update(|v| v.phase = Phase::NotPaired);
        while !pair.load(Ordering::SeqCst) {
            thread::sleep(Duration::from_millis(150));
        }
        status.update(|v| {
            v.phase = Phase::Pairing { code: None };
            v.note.clear();
        });
        let outcome = pair_now(&ctx, status);
        pair.store(false, Ordering::SeqCst);
        let note = match outcome {
            Ok(None) => String::new(),
            Ok(Some(why)) => format!("Paired, but the link will not last ({why}). Pair again."),
            Err(e) => pairing_failed(&e),
        };
        status.update(|v| v.note = note);
    }
    status.update(|v| v.phase = Phase::Starting);
    run_device(ctx, status.clone())
}

#[cfg(test)]
mod tests {
    use super::is_loopback_http;

    #[test]
    fn plain_http_only_to_this_computer() {
        assert!(is_loopback_http("http://127.0.0.1:8000/api/sessions/collaboration/v1"));
        assert!(is_loopback_http("http://localhost:8000/x"));
        assert!(!is_loopback_http("http://localhost.evil.com/x"));
        assert!(!is_loopback_http("http://api.shikshacom.com/x"));
        assert!(!is_loopback_http("https://127.0.0.1/x"));
    }
}
