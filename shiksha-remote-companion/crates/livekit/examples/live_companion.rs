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

use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use livekit::webrtc::video_frame::{I420Buffer, VideoFrame, VideoRotation};
use livekit::webrtc::video_source::native::NativeVideoSource;
use livekit::webrtc::video_source::VideoResolution;
use livekit::webrtc::native::yuv_helper;
use serde_json::json;
use shiksha_companion_core::adapter::FakeInputAdapter;
use shiksha_companion_core::clock::SystemClock;
use shiksha_companion_core::companion::{Capture, Companion, DeviceIdentity, InputOrigin, StopLatch, StopReason, TransportEvent};
use shiksha_companion_core::ticket::KeySet;
use shiksha_companion_core::dpop::ClockOffset;
use shiksha_companion_livekit::share::publish_screen;
use shiksha_companion_livekit::{join, run as lk_run, watchdog_step};
use shiksha_companion_transport::jwt::{self, TrustRoot};
use shiksha_companion_transport::request;
use shiksha_companion_transport::runtime::{self, SharedDriver};
use shiksha_companion_transport::session::{lower, Driver, Effects};
use shiksha_companion_transport::share as share_api;
use shiksha_companion_transport::device_api::{ApiConfig, ApiError, DeviceApi, Proofs};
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
    // The lease loop runs on its own thread and needs its own client on the SAME
    // device key — a second key would be a second device to the server.
    let secret = key.secret_bytes();
    // 🔴 The core compares this against the ticket's. A placeholder here is
    // refused `Ticket(WrongKey)` at activation, and an empty one `WrongDevice`.
    let own_thumbprint = {
        use shiksha_companion_core::dpop::ProofSigner;
        let (x, y) = key.public_xy();
        shiksha_companion_core::dpop::thumbprint(&Sha256Hasher, &x, &y)
    };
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
            key_thumbprint: own_thumbprint.clone(),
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
        let (room, room_events) = (joined.room, joined.events);
        let sid = room.local_participant().sid().to_string();

        let source = NativeVideoSource::new(VideoResolution { width: 1280, height: 720 }, true);
        spawn_synthetic_screen(source.clone(), stop_screen.clone());
        let p = publish_screen(&room, source)
            .await
            .map_err(|e| format!("publish_screen: {e:?}"))?;
        Ok::<_, String>((sid, p.track_sid, room, room_events))
    });
    let (companion_sid, track_sid, room, room_events) = match published {
        Ok(v) => v,
        Err(e) => {
            emit("FATAL", &e);
            std::process::exit(1);
        }
    };
    step(&format!("published screen track {track_sid} as {companion_sid}"));
    emit("PUBLISHED", &track_sid);

    // 🔴 The core has to be told what we published, or activation is refused
    // `NoCapture`. The ticket names a track and a generation, and the core
    // compares them against this — that is what stops a ticket being used
    // against a capture it was not issued for.
    if let Err(e) = co.capture_published(Capture {
        track_sid: track_sid.clone(),
        display_id: "harness-1".into(),
        capture_generation: 1,
        companion_identity: begun.identity.clone(),
        companion_sid: companion_sid.clone(),
    }) {
        emit("FATAL", &format!("capture_published refused: {e:?}"));
        std::process::exit(1);
    }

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

    // ── 5. The grant, driven by the product's own machinery ─────────────
    // From here the harness stops hand-rolling and uses `runtime::activate_grant`,
    // which is what the Windows app calls: it mints the lease nonce from the core,
    // POSTs activate, VERIFIES the returned ticket against the pinned server key,
    // parses its claims, activates the core and adopts the first lease. Doing it
    // by hand would prove the server works and the core works, but not that they
    // agree — which is the only thing this run is for.
    let trust_key = env("E2E_TRUST_KEY", "");
    if trust_key.is_empty() {
        emit("FATAL", "E2E_TRUST_KEY is not set (manage.py print_control_public_key)");
        std::process::exit(1);
    }
    let mut trust = TrustRoot::new();
    let pk = match jwt::public_key_from_b64url(&trust_key) {
        Some(k) => k,
        None => {
            emit("FATAL", "E2E_TRUST_KEY is not a base64url Ed25519 public key");
            std::process::exit(1);
        }
    };
    if let Err(e) = trust.pin_derived(pk) {
        emit("FATAL", &format!("could not pin the server key: {e:?}"));
        std::process::exit(1);
    }
    let trust = Arc::new(trust);

    // The core now lives behind the shared driver the pump and watchdog use.
    let driver: SharedDriver<FakeInputAdapter, SystemClock, OsEntropy> =
        Arc::new(Mutex::new(Driver::new(co)));

    // Approval reaches the device on the host-binding heartbeat reply, not a
    // socket. The driver enables assistance, requests and approves while we beat.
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

    // The real gate: refuses anything not `approved`, a missing nonce, a capture
    // that moved, and — the OD-03 half — a recording or broadcast room.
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

    // 🔴 The SAME clock the Companion was built with. `Mono` values are only
    // comparable within one clock, so a second `SystemClock::new()` here makes
    // the first lease's deadline meaningless and it is rejected `Late` — which
    // reads as a slow server rather than a mismatched clock.
    let effects = match runtime::activate_grant(
        &mut api,
        &driver,
        &clock,
        &trust,
        InputOrigin::Physical,
        runtime::ActivateParams {
            access_token: &access,
            grant_id: &ready.grant_id,
            consent_nonce: &ready.consent_nonce,
            expected_version: ready.version,
            capture_generation: ready.capture_generation,
            approved_capabilities: view.capabilities.clone(),
            wall_now_unix: unix_now(),
            resume: false,
        },
    ) {
        Ok(fx) => fx,
        Err(e) => {
            emit("FATAL", &format!("activate_grant failed: {e:?}"));
            std::process::exit(1);
        }
    };
    step("activated: ticket verified against the pinned key, first lease adopted");
    emit("ACTIVATED", &ready.grant_id);

    // ── 6. The pump: packets in, injection out ──────────────────────────
    let (out_tx, out_rx) = tokio::sync::mpsc::channel::<Effects>(64);
    // Revokes go to the server, as the app's `pump::spawn_revoker` sends them. Before
    // this they were only collected here, so a grant the core had ended stayed
    // `active` on the server and the owner's page kept saying "being controlled" —
    // a harness artefact the app does not have, and one that hid what the server
    // records for every ending except the browser's own terminate.
    let (revoke_tx, revoke_rx) = std::sync::mpsc::channel::<(String, StopReason)>();
    let revoke_tx = Mutex::new(revoke_tx);
    // Queued vs settled, so the run does not exit with a revoke still in flight (a
    // frozen API holds one for up to HTTP_TIMEOUT; the app's process would live on).
    let revokes_queued = Arc::new(AtomicUsize::new(0));
    let revokes_settled = Arc::new(AtomicUsize::new(0));
    {
        let (secret, base, access) = (secret.clone(), base.clone(), access.clone());
        let settled = revokes_settled.clone();
        std::thread::spawn(move || {
            let mut api = DeviceApi::new(
                ApiConfig { canonical_base: base },
                ReqwestHttp::new(false, HTTP_TIMEOUT).expect("http client"),
                Proofs {
                    signer: Box::new(P256Key::from_secret_bytes(&secret).expect("device key")),
                    hasher: Box::new(Sha256Hasher),
                    entropy: Box::new(OsEntropy),
                    offset: ClockOffset::default(),
                },
                Box::new(unix_now),
            );
            while let Ok((gid, reason)) = revoke_rx.recv() {
                let version = api.get_grant(&access, &gid).map(|g| g.version).unwrap_or(0);
                let wire = share_api::server_reason(reason);
                match api.terminate(&access, &gid, wire, version) {
                    Ok(_) => emit("REVOKE_SENT", &format!("{gid} {wire}")),
                    // Like the app's revoker: one attempt, no retry. Reported, so a
                    // lost revoke is visible rather than silent.
                    Err(e) => emit("REVOKE_FAILED", &format!("{gid} {wire} {e:?}")),
                }
                settled.fetch_add(1, Ordering::SeqCst);
            }
        });
    }
    let room = Arc::new(room);
    {
        let (room, driver) = (room.clone(), driver.clone());
        let queued = revokes_queued.clone();
        rt.spawn(async move {
            // E2E_DATA_TRACE=1: log what the SDK hands us before the core sees it —
            // sender, SID, topic and sequence number only, never a payload's content.
            // For the first-packet flake (RESUME-DESIGN.md): it tells "never arrived"
            // apart from "arrived under a sender the core does not recognise".
            let room_events = if std::env::var("E2E_DATA_TRACE").is_ok() {
                let (fwd_tx, fwd_rx) = tokio::sync::mpsc::unbounded_channel();
                let mut src = room_events;
                tokio::spawn(async move {
                    let t0 = Instant::now();
                    while let Some(ev) = src.recv().await {
                        match &ev {
                            livekit::RoomEvent::DataReceived { payload, topic, participant, .. } => {
                                let seq = serde_json::from_slice::<serde_json::Value>(payload)
                                    .ok()
                                    .and_then(|v| v.get("seq").and_then(|x| x.as_u64()));
                                let who = participant.as_ref().map(|p| format!(
                                    "{}@{}", p.identity().as_str(), p.sid().as_str()))
                                    .unwrap_or_else(|| "NONE".into());
                                eprintln!("DATA_IN +{}ms topic={} seq={:?} from={}",
                                    t0.elapsed().as_millis(), topic.as_deref().unwrap_or(""), seq, who);
                            }
                            livekit::RoomEvent::ParticipantConnected(p) => eprintln!(
                                "DATA_IN +{}ms participant_connected {}@{}",
                                t0.elapsed().as_millis(), p.identity().as_str(), p.sid().as_str()),
                            _ => {}
                        }
                        if fwd_tx.send(ev).is_err() {
                            break;
                        }
                    }
                });
                fwd_rx
            } else {
                room_events
            };
            lk_run(&room, room_events, driver, out_rx,
                   Box::new(move |g, r| {
                       queued.fetch_add(1, Ordering::SeqCst);
                       let _ = revoke_tx.lock().unwrap().send((g, r));
                   })).await;
        });
    }
    // The activation's status packets (ready + first challenge) go out the same
    // way everything else does, through the pump.
    let _ = out_tx.blocking_send(effects);

    // The watchdog: tick the core and renew the lease from the REAL server.
    // Off the async runtime, like the app's own watchdog thread.
    let stop_all = Arc::new(AtomicBool::new(false));
    let lease_api_key = P256Key::from_secret_bytes(&secret).expect("device key");
    let mut lease_api = DeviceApi::new(
        ApiConfig { canonical_base: base.clone() },
        ReqwestHttp::new(false, HTTP_TIMEOUT).expect("http client"),
        Proofs {
            signer: Box::new(lease_api_key),
            hasher: Box::new(Sha256Hasher),
            entropy: Box::new(OsEntropy),
            offset: ClockOffset::default(),
        },
        Box::new(unix_now),
    );
    let renewals = Arc::new(AtomicUsize::new(0));
    {
        let (driver, tx, stop, access2, gid) =
            (driver.clone(), out_tx.clone(), stop_all.clone(), access.clone(), ready.grant_id.clone());
        let renewals = renewals.clone();
        let trust = trust.clone();
        // 🔴 The tick has its OWN thread, as the app's watchdog does ("independent of
        // every network thread", `app/src/main.rs`). It used to share this one with the
        // blocking lease call, so a hung API (up to HTTP_TIMEOUT) also froze the tick,
        // and an outage test measured the harness rather than the product.
        {
            let (driver, tx, stop) = (driver.clone(), tx.clone(), stop.clone());
            std::thread::spawn(move || {
                while !stop.load(Ordering::SeqCst) {
                    std::thread::sleep(Duration::from_millis(50));
                    watchdog_step(&driver, &tx);
                }
            });
        }
        // Opt-in trace for the fault rounds: what the adapter has done and whether the
        // gate is open, four times a second. Off by default so the other rounds are
        // byte-for-byte the output they always were.
        if std::env::var("E2E_TRACE").is_ok() {
            let (driver, stop) = (driver.clone(), stop.clone());
            std::thread::spawn(move || {
                while !stop.load(Ordering::SeqCst) {
                    std::thread::sleep(Duration::from_millis(250));
                    let d = runtime::lock_driver(&driver);
                    let n = d.companion().adapter().injected().len();
                    let open = d.companion().is_controlled();
                    drop(d);
                    emit("STATE", &format!("{n} {}", if open { "open" } else { "closed" }));
                }
            });
        }
        std::thread::spawn(move || {
            let mut last = Instant::now();
            let mut last_refusal = String::new();
            while !stop.load(Ordering::SeqCst) {
                std::thread::sleep(Duration::from_millis(50));
                if last.elapsed() < Duration::from_millis(800) {
                    continue;
                }
                last = Instant::now();
                // begin_lease returns None once the core has ended authority —
                // that is the signal to stop renewing, not an error.
                let Some(req) = runtime::lock_driver(&driver).companion_mut().begin_lease() else {
                    continue;
                };
                match lease_api.lease(&access2, &gid, &req.epoch, req.expected_version, &req.nonce) {
                    Ok(jwt_text) => match jwt::verify(&jwt_text, &trust) {
                        Ok(v) => match jwt::lease_claims(&v.payload) {
                            Ok(claims) => {
                                let keys = KeySet::new(trust.kids());
                                let outs = runtime::lock_driver(&driver)
                                    .companion_mut()
                                    .on_lease(&v.header, &keys, &claims);
                                match outs {
                                    Ok(o) => {
                                        renewals.fetch_add(1, Ordering::SeqCst);
                                        let _ = tx.try_send(lower(o));
                                    }
                                    Err(e) => eprintln!("on_lease refused: {e:?}"),
                                }
                            }
                            Err(e) => eprintln!("lease claims: {e:?}"),
                        },
                        Err(e) => eprintln!("lease verify: {e:?}"),
                    },
                    Err(e) => {
                        eprintln!("lease: {e:?}");
                        // Why the server said no, once per distinct answer, so a fault round
                        // can check the refusal is the one its fault should cause.
                        let code = match &e {
                            ApiError::Server { code, .. } => code.clone(),
                            _ => "transport".to_string(),
                        };
                        if code != last_refusal {
                            emit("LEASE_REFUSED", &code);
                            last_refusal = code;
                        }
                        // `not_active` is what a paused grant answers too. Ask which it is, as
                        // the real runtime does, so a pause is held instead of read as a loss.
                        if matches!(&e, ApiError::Server { code, .. } if code == "not_active")
                            && matches!(lease_api.get_grant(&access2, &gid), Ok(g) if g.state == "paused")
                        {
                            let outs = runtime::lock_driver(&driver)
                                .companion_mut()
                                .on_transport(TransportEvent::ServerPaused);
                            let _ = tx.try_send(lower(outs));
                            step("the server says the grant is paused: holding it, not ending it");
                        }
                    }
                }
            }
        });
    }
    // The share keeps heartbeating while a grant is live, as the app's share loop does
    // (`app/src/share.rs`, every 2 s). It used to stop once a grant was approved, so the
    // host binding went stale a few seconds into every grant and the next lease was
    // refused `binding_stale` — invisible in rounds that end quickly, and the first thing
    // any longer one tripped over. `resume` keeps its own loop below, which needs the
    // reply's `resume` list, so it is left exactly as it was.
    if env("E2E_SCENARIO", "owner") != "resume" {
        let (secret, base, access, stop) =
            (secret.clone(), base.clone(), access.clone(), stop_all.clone());
        let (hb_id, hb_sid, hb_track) =
            (pending.id.clone(), companion_sid.clone(), track_sid.clone());
        std::thread::spawn(move || {
            let mut api = DeviceApi::new(
                ApiConfig { canonical_base: base },
                ReqwestHttp::new(false, HTTP_TIMEOUT).expect("http client"),
                Proofs {
                    signer: Box::new(P256Key::from_secret_bytes(&secret).expect("device key")),
                    hasher: Box::new(Sha256Hasher),
                    entropy: Box::new(OsEntropy),
                    offset: ClockOffset::default(),
                },
                Box::new(unix_now),
            );
            while !stop.load(Ordering::SeqCst) {
                if let Err(e) = share_api::heartbeat(&mut api, &access, &hb_id, &hb_sid, &hb_track, 1) {
                    step(&format!("host heartbeat: {e:?}"));
                }
                std::thread::sleep(Duration::from_secs(2));
            }
        });
    }
    emit("PUMP_RUNNING", &ready.grant_id);

    // ── 7. Input, then the ending the driver asks for ───────────────────
    // The driver now sends real wire packets. We report what the adapter saw.
    let scenario = env("E2E_SCENARIO", "owner");
    let deadline = Instant::now() + Duration::from_secs(60);
    let mut reported = false;
    while Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(500));
        let actions = runtime::lock_driver(&driver).companion().adapter().injected().len();
        if actions > 0 && !reported {
            step(&format!("adapter has executed {actions} action(s)"));
            emit("INJECTED", &actions.to_string());
            reported = true;
        }
        if reported && renewals.load(Ordering::SeqCst) > 0 {
            emit("LEASE_RENEWED", &ready.grant_id);
            break;
        }
    }
    if !reported {
        emit("FATAL", "no input ever reached the adapter");
        std::process::exit(1);
    }

    // ── 7b. Resume: pause is held, the owner asks again, consent is given again ──────
    // Scripted consent (there is no dialog on Linux): the protocol is what is under test, the
    // physical-origin requirement is still enforced by the core.
    if scenario == "resume" {
        let gid = ready.grant_id.clone();
        let deadline = Instant::now() + Duration::from_secs(90);
        let mut verified_at: Option<usize> = None;
        let mut offered = false;
        while Instant::now() < deadline {
            // The share's heartbeat has to keep going while we wait: it is also how the
            // device learns that the owner asked to resume.
            match share_api::heartbeat_full(&mut api, &access, &pending.id, &companion_sid, &track_sid, 1) {
                Ok(r) => {
                    if verified_at.is_some() && r.resume.iter().any(|i| *i == gid) {
                        offered = true;
                    }
                }
                Err(e) => step(&format!("host heartbeat: {e:?}")),
            }
            if verified_at.is_none() {
                let d = runtime::lock_driver(&driver);
                if !d.companion().is_controlled() && d.companion().held_grant() == Some(gid.as_str()) {
                    let n = d.companion().adapter().injected().len();
                    verified_at = Some(n);
                    emit("PAUSE_HELD", &format!("{gid} {n}"));
                }
            }
            if offered {
                break;
            }
            std::thread::sleep(Duration::from_millis(700));
        }
        let Some(injected_at_pause) = verified_at else {
            emit("FATAL", "the pause was never held");
            std::process::exit(1);
        };
        if !offered {
            emit("FATAL", "the heartbeat never listed the grant for resume");
            std::process::exit(1);
        }
        emit("RESUME_OFFERED", &gid);

        let view = match api.get_grant(&access, &gid) {
            Ok(v) => v,
            Err(e) => {
                emit("FATAL", &format!("get_grant (resume) failed: {e:?}"));
                std::process::exit(1);
            }
        };
        let ready2 = match request::ready_from(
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
                emit("FATAL", &format!("ready_from refused the resume: {e:?}"));
                std::process::exit(1);
            }
        };
        if !ready2.resume {
            emit("FATAL", "ready_from did not mark a paused grant as a resume");
            std::process::exit(1);
        }
        let held_ok = runtime::lock_driver(&driver).companion().held_grant() == Some(ready2.grant_id.as_str());
        if !held_ok {
            emit("FATAL", "the core was not holding the grant it was asked to resume");
            std::process::exit(1);
        }
        emit("RESUME_READY", &ready2.grant_id);

        let effects2 = match runtime::activate_grant(
            &mut api,
            &driver,
            &clock,
            &trust,
            InputOrigin::Physical,
            runtime::ActivateParams {
                access_token: &access,
                grant_id: &ready2.grant_id,
                consent_nonce: &ready2.consent_nonce,
                expected_version: ready2.version,
                capture_generation: ready2.capture_generation,
                approved_capabilities: view.capabilities.clone(),
                wall_now_unix: unix_now(),
                resume: true,
            },
        ) {
            Ok(fx) => fx,
            Err(e) => {
                emit("FATAL", &format!("resume activation failed: {e:?}"));
                std::process::exit(1);
            }
        };
        let _ = out_tx.blocking_send(effects2);
        emit("RESUMED", &gid);

        let deadline = Instant::now() + Duration::from_secs(40);
        let mut after = injected_at_pause;
        while Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(300));
            after = runtime::lock_driver(&driver).companion().adapter().injected().len();
            if after > injected_at_pause {
                break;
            }
        }
        if after <= injected_at_pause {
            emit("FATAL", "no input reached the adapter after the resume");
            std::process::exit(1);
        }
        emit("INJECTED_AFTER_RESUME", &after.to_string());
    }

    // The ending. Each is a different way authority can stop.
    match scenario.as_str() {
        // The owner presses the Stop chord / status button. Ends the share too.
        "chord" => {
            runtime::lock_driver(&driver).companion().stop_handle().owner_stop();
            let outs = runtime::lock_driver(&driver).companion_mut().sync_after_latch_stop();
            let _ = out_tx.blocking_send(lower(outs));
            step("owner Stop: latch bumped, gate closed");
        }
        // The controller goes quiet: the lease deadline ends it with no help
        // from anyone. Nothing to do but wait.
        "silent" => step("silent controller: waiting for the deadline to end it"),
        // The owner terminates from the browser; the driver does that half.
        _ => step("owner terminate: the browser is ending it"),
    }

    // Whatever the path, the gate must close and injection must stop.
    // 🔴 Snapshot AT the close, not before it: packets already in flight when
    // the ending begins are legitimately still injected, and counting those as
    // "after" makes a working gate look broken.
    let deadline = Instant::now() + Duration::from_secs(40);
    let mut closed = false;
    let mut before = 0usize;
    while Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(250));
        let d = runtime::lock_driver(&driver);
        if !d.companion().is_controlled() {
            before = d.companion().adapter().injected().len();
            closed = true;
            break;
        }
    }
    if !closed {
        emit("FATAL", &format!("the gate never closed after '{scenario}'"));
        std::process::exit(1);
    }
    std::thread::sleep(Duration::from_millis(1500));
    let after = runtime::lock_driver(&driver).companion().adapter().injected().len();
    step(&format!("gate closed; actions {before} -> {after}"));
    emit("ENDED", &format!("{scenario} {before} {after}"));

    // Let any revoke the ending produced reach the server before the process goes.
    let deadline = Instant::now() + Duration::from_secs(30);
    while revokes_settled.load(Ordering::SeqCst) < revokes_queued.load(Ordering::SeqCst)
        && Instant::now() < deadline
    {
        std::thread::sleep(Duration::from_millis(100));
    }

    stop_all.store(true, Ordering::SeqCst);
    stop_screen.store(true, Ordering::SeqCst);
    step("reached the end of the implemented flow");
    emit("DONE", "pairing+share+ready+grant+input+ending");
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
