//! A companion played by the REAL transport code, against the REAL Django server.
//!
//! This is the Linux half of `LINUX-NEXT.md` §4: everything the Windows app does
//! on the wire, with none of its Windows code. No `SendInput`, no native dialogs,
//! no DPAPI — an ephemeral in-memory device key and a fake input adapter.
//!
//! It is driven by `e2e/run_linux.py`, which plays the two browsers. Coordination
//! is over stdout: every line starting `>>` is an event for the driver, and the
//! driver answers by doing the browser-side thing the real UI would do. Anything
//! else on stdout is human-readable progress.
//!
//! Run it through the driver, not directly.

use std::time::Duration;

use shiksha_companion_core::dpop::ClockOffset;
use shiksha_companion_transport::device_api::{ApiConfig, DeviceApi, Proofs};
use shiksha_companion_transport::entropy::OsEntropy;
use shiksha_companion_transport::http::ReqwestHttp;
use shiksha_companion_transport::keys::{P256Key, Sha256Hasher};

const HTTP_TIMEOUT: Duration = Duration::from_secs(20);

fn unix_now() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

/// An event for the Python driver. One line, parsed by prefix.
fn emit(kind: &str, payload: &str) {
    println!(">> {kind} {payload}");
    use std::io::Write;
    let _ = std::io::stdout().flush();
}

fn step(msg: &str) {
    println!("   {msg}");
    use std::io::Write;
    let _ = std::io::stdout().flush();
}

fn env(name: &str, default: &str) -> String {
    std::env::var(name).unwrap_or_else(|_| default.to_string())
}

fn main() {
    let base = env("E2E_BASE", "http://127.0.0.1:8100")
        + "/api/sessions/collaboration/v1";

    // The product holds this in DPAPI. Here it lives for the length of the run:
    // a fresh device every time, which is what we want for a repeatable harness.
    let key = P256Key::generate().expect("generate device key");
    let mut api = DeviceApi::new(
        ApiConfig { canonical_base: base.clone() },
        ReqwestHttp::new(false, HTTP_TIMEOUT).expect("http client"),
        Proofs {
            signer: Box::new(key),
            hasher: Box::new(Sha256Hasher),
            entropy: Box::new(OsEntropy),
            offset: ClockOffset::default(),
        },
        Box::new(unix_now),
    );

    step(&format!("canonical base {base}"));

    // ── 1. Pairing ───────────────────────────────────────────────────────
    // Anonymous + DPoP. The server has never seen this key before.
    let started = match api.create_pairing("linux-harness", "linux", "x64", "0.1.0") {
        Ok(v) => v,
        Err(e) => {
            emit("FATAL", &format!("create_pairing failed: {e:?}"));
            std::process::exit(1);
        }
    };
    step("pairing created");
    // The driver types this into the browser, exactly as the owner would.
    emit("PAIRING_CODE", &started.user_code);

    // Poll until the browser half confirms. The real app shows a spinner here.
    let deadline = std::time::Instant::now() + Duration::from_secs(60);
    let mut confirmed = false;
    while std::time::Instant::now() < deadline {
        match api.poll_pairing(&started.pairing_id, &started.device_secret) {
            Ok(p) => {
                // `browser_confirmed` is the state finalize/ requires
                // (devices.py:418). Nothing else lets the device proceed.
                if p.state == "browser_confirmed" {
                    step(&format!(
                        "browser confirmed (state={}, account={:?})",
                        p.state, p.account_display_name
                    ));
                    confirmed = true;
                    break;
                }
            }
            Err(e) => step(&format!("poll: {e:?}")),
        }
        std::thread::sleep(Duration::from_millis(
            (started.poll_interval_s.max(1) * 1000).min(2000),
        ));
    }
    if !confirmed {
        emit("FATAL", "pairing was never confirmed by the browser");
        std::process::exit(1);
    }

    // `local_confirm: true` stands for the owner clicking Allow on this machine.
    // On Windows that is a real native dialog; the gate it represents is the
    // same one, and the server cannot tell the difference — which is exactly
    // why the native half is the security property, not this call.
    let device = match api.finalize_pairing(&started.pairing_id, &started.device_secret) {
        Ok(v) => v,
        Err(e) => {
            emit("FATAL", &format!("finalize failed: {e:?}"));
            std::process::exit(1);
        }
    };
    step(&format!("paired as device {}", device.device_id));
    emit("PAIRED", &device.device_id);

    // ── 2. Heartbeat, and the pending share it carries ───────────────────
    // There is no device notification socket: this reply is how a device
    // learns the owner's browser asked it to share.
    let mut access = device.access_token.clone();
    let hb = match api.heartbeat(&access, "0.1.0", 1, 1, false) {
        Ok(v) => v,
        Err(e) => {
            emit("FATAL", &format!("heartbeat failed: {e:?}"));
            std::process::exit(1);
        }
    };
    step(&format!(
        "heartbeat ok (server_time={}, disabled={})",
        hb.server_time, hb.disabled
    ));
    emit("HEARTBEAT_OK", if hb.disabled { "disabled" } else { "enabled" });

    // Wait for the owner's browser to request a share.
    let deadline = std::time::Instant::now() + Duration::from_secs(60);
    let mut pending = None;
    while std::time::Instant::now() < deadline {
        match api.heartbeat(&access, "0.1.0", 1, 1, false) {
            Ok(h) => {
                if let Some(p) = h.pending_host_binding {
                    step(&format!(
                        "pending share: binding={} room={:?} owner={:?}",
                        p.id, p.room_label, p.owner_name
                    ));
                    pending = Some(p);
                    break;
                }
            }
            Err(e) => {
                // A credential that expired mid-run is a real possibility.
                step(&format!("heartbeat: {e:?}"));
            }
        }
        std::thread::sleep(Duration::from_secs(2));
    }
    let Some(pending) = pending else {
        emit("FATAL", "no pending_host_binding arrived on the heartbeat");
        std::process::exit(1);
    };
    emit("PENDING_SHARE", &pending.id);

    let _ = &mut access;
    step("reached the end of the implemented flow");
    emit("DONE", "pairing+heartbeat+pending_share");
}
