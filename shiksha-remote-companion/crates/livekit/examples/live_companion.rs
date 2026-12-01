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

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use livekit::webrtc::video_frame::{I420Buffer, VideoFrame, VideoRotation};
use livekit::webrtc::video_source::native::NativeVideoSource;
use livekit::webrtc::video_source::VideoResolution;
use livekit::webrtc::native::yuv_helper;
use serde_json::json;
use shiksha_companion_core::adapter::FakeInputAdapter;
use shiksha_companion_core::clock::SystemClock;
use shiksha_companion_core::companion::{Companion, DeviceIdentity, InputOrigin, StopLatch};
use shiksha_companion_core::dpop::ClockOffset;
use shiksha_companion_livekit::share::publish_screen;
use shiksha_companion_livekit::join;
use shiksha_companion_transport::request;
use shiksha_companion_transport::share as share_api;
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

    // ── 3. Share: the owner confirms locally, then we publish ────────────
    // `approve_share` is the only thing that mints a JoinPermit, and it demands
    // InputOrigin::Physical. On Windows that origin comes from a real native
    // dialog; here it is asserted. That substitution is the ONLY safety
    // property this harness does not reproduce, and it is deliberate — the
    // native half is Windows-only and `e2e/run.py` covers it with a person.
    let clock = SystemClock::new();
    let mut co = Companion::new(
        FakeInputAdapter::new(),
        clock,
        OsEntropy,
        StopLatch::new(),
        DeviceIdentity {
            device_id: device.device_id.clone(),
            key_thumbprint: "linux-harness".into(),
        },
    );
    co.set_emergency_stop_ready(true);

    // The display the owner picked. `track_sid` must NOT appear here: the
    // track does not exist until it is published (validate_descriptor).
    let display = json!({
        "display_id": "harness-1", "pixel_width": 1280, "pixel_height": 720,
        "rotation": 0, "dpi_scale": 1.0,
        "desktop_bounds": {"x": 0, "y": 0, "width": 1280, "height": 720},
        "source": "display",
    });
    // The real helper, not a hand-rolled share call: it checks the binding is
    // actually shareable, verifies the returned identity against
    // `expected_identity`, and reads the room name out of the token's own claim.
    //
    // 🔴 That last part is worth knowing when reading `join`'s WrongRoom check.
    // The server never tells the device its LiveKit room name by any other
    // route — `PendingHostBinding` and `HostBindingView` carry `session_id` and
    // a human `room_label`, but no `room_name`. So WrongRoom compares the room
    // we landed in against the room this same token asked for. That catches a
    // swapped token or a server that connects us somewhere else; it cannot
    // catch a server that mints a token for the wrong room outright, because
    // both sides of the comparison come from that token.
    let begun = match share_api::begin(&mut api, &access, &pending.id, display) {
        Ok(v) => v,
        Err(e) => {
            emit("FATAL", &format!("share begin failed: {e:?}"));
            std::process::exit(1);
        }
    };
    step(&format!(
        "share token issued for identity {} into room {}",
        begun.identity, begun.room_name
    ));
    emit("SHARE_TOKEN", &begun.identity);

    let rt = tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .build()
        .expect("tokio runtime");

    let stop_screen = Arc::new(AtomicBool::new(false));
    let published = rt.block_on(async {
        let permit = co
            .approve_share(InputOrigin::Physical, &begun.room_name, &pending.id)
            .map_err(|e| format!("approve_share refused: {e:?}"))?;
        let joined = join(permit, &begun.livekit_url, &begun.token)
            .await
            .map_err(|e| format!("join refused: {e:?}"))?;
        let room = joined.room;
        let sid = room.local_participant().sid().to_string();

        let source = NativeVideoSource::new(VideoResolution { width: 1280, height: 720 }, true);
        spawn_synthetic_screen(source.clone(), stop_screen.clone());
        let p = publish_screen(&room, source)
            .await
            .map_err(|e| format!("publish_screen: {e:?}"))?;
        Ok::<_, String>((sid, p.track_sid, room))
    });
    let (companion_sid, track_sid, _room) = match published {
        Ok(v) => v,
        Err(e) => {
            emit("FATAL", &e);
            std::process::exit(1);
        }
    };
    step(&format!("published screen track {track_sid} as {companion_sid}"));
    emit("PUBLISHED", &track_sid);

    // ── 4. Ready: the server asks LiveKit whether we really published ────
    match api.host_ready(&access, &pending.id, &companion_sid, &track_sid, 1) {
        Ok(_) => {
            step("server accepted ready (it verified the SID against LiveKit)");
            emit("READY", &track_sid);
        }
        Err(e) => {
            emit("FATAL", &format!("host_ready failed: {e:?}"));
            std::process::exit(1);
        }
    }

    // ── 5. The grant: approved -> consent -> activate -> lease ───────────
    // Approval reaches the device on the host-binding heartbeat reply, not a
    // socket. The driver enables assistance, requests and approves while we
    // beat here.
    let deadline = Instant::now() + Duration::from_secs(90);
    let mut grant_id = None;
    while Instant::now() < deadline {
        match share_api::heartbeat(&mut api, &access, &pending.id, &companion_sid, &track_sid, 1) {
            Ok(ids) => {
                if let Some(id) = ids.into_iter().next() {
                    step(&format!("heartbeat carried approved grant {id}"));
                    grant_id = Some(id);
                    break;
                }
            }
            Err(e) => step(&format!("host heartbeat: {e:?}")),
        }
        std::thread::sleep(Duration::from_secs(2));
    }
    let Some(grant_id) = grant_id else {
        emit("FATAL", "no approved grant arrived on the host heartbeat");
        std::process::exit(1);
    };
    emit("APPROVED_GRANT", &grant_id);

    // The device reads the grant itself — including the one-use consent_nonce,
    // which only the device is given.
    let view = match api.get_grant(&access, &grant_id) {
        Ok(v) => v,
        Err(e) => {
            emit("FATAL", &format!("get_grant failed: {e:?}"));
            std::process::exit(1);
        }
    };
    step(&format!(
        "grant {} state={} caps={:?} policy={:?}",
        view.id, view.state, view.capabilities, view.policy
    ));

    // `ready_from` is the real gate: it refuses anything not `approved`, a
    // missing nonce, a capture that moved under us, and — the OD-03 half — a
    // room that is recording or broadcast.
    let ready = match request::ready_from(
        &view,
        request::Context {
            meeting_title: pending.room_label.clone(),
            display_label: "harness-1".into(),
            stop_shortcut: "Ctrl+Alt+Shift+F12".into(),
            local_capture_generation: 1,
        },
    ) {
        Ok(r) => r,
        Err(e) => {
            emit("FATAL", &format!("ready_from refused: {e:?}"));
            std::process::exit(1);
        }
    };
    emit("CONSENT_READY", &ready.grant_id);

    let lease_nonce = uuid_like();
    let activation = match api.activate(
        &access,
        &ready.grant_id,
        &ready.consent_nonce,
        ready.version,
        ready.capture_generation,
        &lease_nonce,
    ) {
        Ok(v) => v,
        Err(e) => {
            emit("FATAL", &format!("activate failed: {e:?}"));
            std::process::exit(1);
        }
    };
    step("activated: holding an activation ticket and the first lease");
    emit("ACTIVATED", &ready.grant_id);

    // 🔴 The ticket is what the core verifies; the lease is what keeps the gate
    // open. Both are real signed tokens from the real server here.
    let _ = &activation.activation_jwt;
    let _ = &activation.lease_jwt;

    // One renewal, to prove the lease loop works against real state rather
    // than only the first lease minted inside activate.
    let view2 = match api.get_grant(&access, &ready.grant_id) {
        Ok(v) => v,
        Err(e) => {
            emit("FATAL", &format!("re-read grant failed: {e:?}"));
            std::process::exit(1);
        }
    };
    // The epoch lives in the activation ticket's claims, and every renewal must
    // echo it — a stale one is refused `stale_epoch`, which is what stops a
    // lease being carried across a re-activation.
    //
    // ⚠ Read here, not verified. The product checks this ticket through
    // `core::ticket::validate_activation` against the server's pinned key; this
    // harness only needs the claim, so it decodes the payload. If you extend
    // this to assert anything ABOUT the ticket, verify it properly first.
    let epoch = jwt_claim(&activation.activation_jwt, "epoch").unwrap_or_default();
    if epoch.is_empty() {
        emit("FATAL", "no epoch in the activation ticket");
        std::process::exit(1);
    }
    match api.lease(&access, &ready.grant_id, &epoch, view2.version, &uuid_like()) {
        Ok(_) => {
            step(&format!("lease renewed on epoch {epoch}"));
            emit("LEASE_RENEWED", &ready.grant_id);
        }
        Err(e) => {
            emit("FATAL", &format!("lease renew refused: {e:?}"));
            std::process::exit(1);
        }
    }

    stop_screen.store(true, Ordering::SeqCst);
    step("reached the end of the implemented flow");
    emit("DONE", "pairing+share+ready+grant+activate");
}

/// A random, uuid-shaped nonce. The server only requires uniqueness.
fn uuid_like() -> String {
    use shiksha_companion_core::clock::Entropy;
    OsEntropy.bytes16().iter().map(|x| format!("{x:02x}")).collect()
}

/// A moving picture, so the track carries real frames rather than a still.
fn spawn_synthetic_screen(source: NativeVideoSource, stop: Arc<AtomicBool>) {
    const W: u32 = 1280;
    const H: u32 = 720;
    tokio::spawn(async move {
        let t0 = Instant::now();
        let mut bgra = vec![0u8; (W * H * 4) as usize];
        while !stop.load(Ordering::SeqCst) {
            let shift = (t0.elapsed().as_millis() / 20) as u32;
            for y in 0..H {
                for x in 0..W {
                    let i = ((y * W + x) * 4) as usize;
                    let v = ((x + shift) % 256) as u8;
                    bgra[i] = v;
                    bgra[i + 1] = (y % 256) as u8;
                    bgra[i + 2] = 255 - v;
                    bgra[i + 3] = 255;
                }
            }
            let mut buf = I420Buffer::new(W, H);
            let (sy, su, sv) = buf.strides();
            let (dy, du, dv) = buf.data_mut();
            yuv_helper::argb_to_i420(&bgra, W * 4, dy, sy, du, su, dv, sv, W as i32, H as i32);
            let mut frame = VideoFrame::new(VideoRotation::VideoRotation0, buf);
            frame.timestamp_us = t0.elapsed().as_micros() as i64;
            source.capture_frame(&frame);
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
    });
}

/// One claim out of a JWT payload. Decode only — see the call site.
fn jwt_claim(jwt: &str, name: &str) -> Option<String> {
    use base64::Engine;
    let payload = jwt.split('.').nth(1)?;
    let raw = base64::engine::general_purpose::URL_SAFE_NO_PAD.decode(payload).ok()?;
    let v: serde_json::Value = serde_json::from_slice(&raw).ok()?;
    v.get(name)?.as_str().map(str::to_owned)
}
