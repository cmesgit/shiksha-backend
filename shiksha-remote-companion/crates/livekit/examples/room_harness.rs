//! Round trip through a **real LiveKit server**: a companion and a controller in one room.
//!
//! ```text
//! livekit-server --dev            # key "devkey", secret "secret", ws://127.0.0.1:7880
//! cargo run -p shiksha-companion-livekit --features testkit --example room_harness
//! ```
//!
//! No Windows, no backend, no screen: the "screen" is a synthetic moving picture and the
//! backend's tokens are minted locally with the dev key (`testkit`). What *is* real is
//! everything the companion's room code does: `join` (with its room and identity checks),
//! `publish_screen`, the event pump `run`, directed status, and the core's gate with its
//! activation, lease and challenge protocol. The harness plays the server (activation and
//! lease claims are built directly, as the gate's own tests do) and the controller (a second
//! participant speaking the wire protocol).
//!
//! It prints PASS or FAIL per check and exits non-zero if any failed. **It has not been run
//! against a server yet** (none was available when it was written): the first run is the
//! first real evidence, and a FAIL may be a harness mistake as easily as a product one.
//!
//! Environment: `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` (defaults above).

use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use futures_util::StreamExt;
use livekit::options::TrackPublishOptions;
use livekit::prelude::*;
use livekit::webrtc::native::yuv_helper;
use livekit::webrtc::video_frame::{I420Buffer, VideoFrame, VideoRotation};
use livekit::webrtc::video_source::native::NativeVideoSource;
use livekit::webrtc::video_source::{RtcVideoSource, VideoResolution};
use livekit::webrtc::video_stream::native::NativeVideoStream;
use serde_json::{json, Value};
use shiksha_companion_core::adapter::{Action, FakeInputAdapter};
use shiksha_companion_core::clock::{Entropy, MonotonicClock, SystemClock};
use shiksha_companion_core::companion::{Capture, Companion, DeviceIdentity, InputOrigin, Outbound, StopReason};
use shiksha_companion_core::ticket::{
    ActivationClaims, KeySet, LeaseClaims, VerifiedHeader, ACTIVATION_TYP, AUDIENCE, LEASE_TYP,
};
use shiksha_companion_core::wire::{TOPIC_INPUT, TOPIC_MOTION, TOPIC_STATUS};
use shiksha_companion_livekit::share::publish_screen;
use shiksha_companion_livekit::testkit::{companion_grants, mint_token, participant_grants, publisher_grants};
use shiksha_companion_livekit::{join, run, LiveRoom};
use shiksha_companion_transport::entropy::OsEntropy;
use shiksha_companion_transport::session::{lower, Driver, Effects};

type Core = Arc<Mutex<Driver<FakeInputAdapter, SystemClock, OsEntropy>>>;

const W: u32 = 640;
const H: u32 = 360;

// ── Reporting ─────────────────────────────────────────────────────────────

#[derive(Default)]
struct Report {
    failed: Vec<String>,
}

impl Report {
    fn check(&mut self, name: &str, ok: bool, detail: &str) {
        println!("{}  {name}{}", if ok { "PASS" } else { "FAIL" }, if detail.is_empty() { String::new() } else { format!("  ({detail})") });
        if !ok {
            self.failed.push(name.to_string());
        }
    }
}

fn rand_hex() -> String {
    OsEntropy.bytes16().iter().take(4).map(|b| format!("{b:02x}")).collect()
}

fn unix_now() -> u64 {
    std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0)
}

// ── A synthetic "screen" ──────────────────────────────────────────────────

/// A moving gradient, so a viewer can tell frames are live. Runs until `stop`.
fn spawn_synthetic_screen(source: NativeVideoSource, stop: Arc<AtomicBool>) {
    tokio::spawn(async move {
        let t0 = Instant::now();
        let mut bgra = vec![0u8; (W * H * 4) as usize];
        while !stop.load(Ordering::SeqCst) {
            let shift = (t0.elapsed().as_millis() / 20) as u32;
            for y in 0..H {
                for x in 0..W {
                    let i = ((y * W + x) * 4) as usize;
                    let v = ((x + shift) % 256) as u8;
                    bgra[i] = v; // B
                    bgra[i + 1] = (y % 256) as u8; // G
                    bgra[i + 2] = 255 - v; // R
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

// ── The controller's view of the world ────────────────────────────────────

#[derive(Default)]
struct Seen {
    ready: bool,
    nonces: Vec<String>,
    stopped: Option<String>,
    errors: Vec<String>,
    status_packets: u32,
}

fn parse_status(payload: &[u8], seen: &Mutex<Seen>) {
    let Ok(v) = serde_json::from_slice::<Value>(payload) else { return };
    let mut s = seen.lock().unwrap();
    s.status_packets += 1;
    match v["kind"].as_str() {
        Some("ready") => s.ready = true,
        Some("challenge") => {
            if let Some(n) = v["body"]["nonce"].as_str() {
                s.nonces.push(n.to_string());
                let n = s.nonces.len();
                if n > 4 {
                    s.nonces.drain(0..n - 4); // the gate keeps four live
                }
            }
        }
        Some("stopped") => s.stopped = Some(v["body"]["reason"].as_str().unwrap_or("").to_string()),
        Some("error") => s.errors.push(v["body"]["code"].as_str().unwrap_or("").to_string()),
        _ => {}
    }
}

struct Wire {
    grant: String,
    epoch: String,
    seq: AtomicU64,
    motion_seq: AtomicU64,
}

impl Wire {
    fn envelope(&self, kind: &str, body: Value, challenge: &str, seq: u64) -> Vec<u8> {
        json!({
            "v": 1, "grant_id": self.grant, "epoch": self.epoch, "seq": seq,
            "challenge": challenge, "capture_generation": 1, "kind": kind, "body": body
        })
        .to_string()
        .into_bytes()
    }
    fn next_seq(&self) -> u64 {
        self.seq.fetch_add(1, Ordering::SeqCst) + 1
    }
    fn next_motion(&self) -> u64 {
        self.motion_seq.fetch_add(1, Ordering::SeqCst) + 1
    }
}

async fn send_to(room: &Room, to: &str, topic: &str, reliable: bool, payload: Vec<u8>) {
    let mut p = DataPacket::default();
    p.reliable = reliable;
    p.topic = Some(topic.to_string());
    p.payload = payload;
    p.destination_identities = vec![ParticipantIdentity::from(to.to_string())];
    let _ = room.local_participant().publish_data(p).await;
}

async fn wait_for<F: Fn() -> bool>(secs: u64, f: F) -> bool {
    let end = Instant::now() + Duration::from_secs(secs);
    while Instant::now() < end {
        if f() {
            return true;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    f()
}

fn injected(core: &Core) -> Vec<Action> {
    core.lock().unwrap().companion().adapter().injected().into_iter().cloned().collect()
}

fn hdr(typ: &str) -> VerifiedHeader {
    VerifiedHeader { alg: "EdDSA".into(), typ: typ.into(), kid: "k1".into() }
}

// ── The run ───────────────────────────────────────────────────────────────

#[tokio::main]
async fn main() {
    let url = std::env::var("LIVEKIT_URL").unwrap_or_else(|_| "ws://127.0.0.1:7880".into());
    let key = std::env::var("LIVEKIT_API_KEY").unwrap_or_else(|_| "devkey".into());
    let secret = std::env::var("LIVEKIT_API_SECRET").unwrap_or_else(|_| "secret".into());
    let mut report = Report::default();

    let suffix = rand_hex();
    let room_name = format!("harness-{suffix}");
    let hb = format!("hb-{suffix}");
    let companion_identity = format!("rcdev_{hb}");
    let controller_identity = format!("ctrl-{suffix}");
    let stranger_identity = format!("stranger-{suffix}");
    let token = |identity: &str, grants| mint_token(&key, &secret, identity, identity, &grants, unix_now(), 300);

    println!("room {room_name} on {url}");

    // 1. Controller first: its LiveKit SID is what the activation ticket must name.
    let (c_room, mut c_events) = match Room::connect(&url, &token(&controller_identity, participant_grants(&room_name)), RoomOptions::default()).await {
        Ok(x) => x,
        Err(e) => {
            println!("FAIL  controller could not join ({e:?}). Is a LiveKit server running at {url}?");
            std::process::exit(2);
        }
    };
    let c_room = Arc::new(c_room);
    let controller_sid = c_room.local_participant().sid().to_string();
    report.check("controller joined", !controller_sid.is_empty(), &controller_sid);

    // 2. The companion: the real core, the real join (with its room/identity checks).
    let clock = SystemClock::new();
    let mut co = Companion::new(
        FakeInputAdapter::new(),
        clock,
        OsEntropy,
        shiksha_companion_core::companion::StopLatch::new(),
        DeviceIdentity { device_id: "dev-1".into(), key_thumbprint: "thumb".into() },
    );
    co.set_emergency_stop_ready(true);
    let permit = co.approve_share(InputOrigin::Physical, &room_name, &hb).expect("approve_share");
    let joined = match join(permit, &url, &token(&companion_identity, companion_grants(&room_name))).await {
        Ok(j) => j,
        Err(e) => {
            println!("FAIL  the companion's own join refused or failed: {e:?}");
            std::process::exit(2);
        }
    };
    let room: Arc<LiveRoom> = Arc::new(joined.room);
    let events = joined.events;
    let companion_sid = room.local_participant().sid().to_string();
    report.check("companion joined under its own identity, in the approved room", true, &companion_sid);

    // 3. A synthetic screen, published as a screen-share track.
    let stop_screen = Arc::new(AtomicBool::new(false));
    let source = NativeVideoSource::new(VideoResolution { width: W, height: H }, true);
    spawn_synthetic_screen(source.clone(), stop_screen.clone());
    let published = match publish_screen(&room, source).await {
        Ok(p) => p,
        Err(e) => {
            println!("FAIL  publish_screen: {e:?}");
            std::process::exit(2);
        }
    };
    report.check("screen track published", !published.track_sid.is_empty(), &published.track_sid);
    co.capture_published(Capture {
        track_sid: published.track_sid.clone(),
        display_id: "harness".into(),
        capture_generation: 1,
        companion_identity: companion_identity.clone(),
        companion_sid: companion_sid.clone(),
    })
    .expect("capture_published");

    // 4. A stranger who publishes a track: the companion must not subscribe to it.
    let (s_room, mut s_events) =
        Room::connect(&url, &token(&stranger_identity, publisher_grants(&room_name)), RoomOptions::default()).await.expect("stranger joins");
    let s_source = NativeVideoSource::new(VideoResolution { width: 160, height: 90 }, false);
    let s_track = LocalVideoTrack::create_video_track("stranger-cam", RtcVideoSource::Native(s_source.clone()));
    let _ = s_room.local_participant().publish_track(LocalTrack::Video(s_track), TrackPublishOptions::default()).await;
    let stranger_status = Arc::new(Mutex::new(Seen::default()));
    {
        let seen = stranger_status.clone();
        tokio::spawn(async move {
            while let Some(ev) = s_events.recv().await {
                if let RoomEvent::DataReceived { payload, topic, .. } = ev {
                    if topic.as_deref() == Some(TOPIC_STATUS) {
                        parse_status(&payload, &seen);
                    }
                }
            }
        });
    }
    let s_frame = {
        let b = I420Buffer::new(160, 90);
        VideoFrame::new(VideoRotation::VideoRotation0, b)
    };
    s_source.capture_frame(&s_frame);

    // 5. Activate the grant, with the claims the server would sign. The gate's own tests do
    //    the same; what is real here is everything the room layer does with the result.
    let grant_id = "00000000-0000-4000-8000-0000000000a1".to_string();
    let epoch = "00000000-0000-4000-8000-0000000000e1".to_string();
    let caps: Vec<String> = ["pointer.move", "keyboard.physical"].iter().map(|s| s.to_string()).collect();
    let wall = unix_now() as i64;
    let claims = ActivationClaims {
        aud: AUDIENCE.into(),
        protocol: 1,
        grant_id: grant_id.clone(),
        grant_version: 2,
        epoch: epoch.clone(),
        room_name: room_name.clone(),
        controller_identity: controller_identity.clone(),
        controller_sid: controller_sid.clone(),
        companion_identity: companion_identity.clone(),
        companion_sid: companion_sid.clone(),
        device_id: "dev-1".into(),
        device_thumbprint: "thumb".into(),
        host_binding_id: hb.clone(),
        capabilities: caps.clone(),
        capture_generation: 1,
        track_sid: published.track_sid.clone(),
        display_id: "harness".into(),
        nbf: wall - 5,
        exp: wall + 600,
    };
    let keys = KeySet::new(vec!["k1".into()]);
    let sent = clock.now();
    let activated = co.activate(InputOrigin::Physical, &hdr(ACTIVATION_TYP), &keys, claims, "hash".into(), caps, wall, sent);
    report.check("the core accepted the activation", activated.is_ok(), &format!("{activated:?}"));
    let lease_nonce_ok = co.adopt_activation_lease(String::from("harness-lease-nonce-0000"), sent);
    report.check("the activation lease was adopted", lease_nonce_ok, "");

    // The first lease, as the server would have signed it.
    let lease_seq = 1u64;
    let mut outs: Vec<Outbound> = Vec::new();
    let give_lease = |co: &mut Companion<FakeInputAdapter, SystemClock, OsEntropy>, nonce: String, seq: u64| -> Vec<Outbound> {
        let now = unix_now() as i64;
        let lc = LeaseClaims {
            aud: AUDIENCE.into(),
            protocol: 1,
            grant_id: grant_id.clone(),
            grant_version: 2,
            epoch: epoch.clone(),
            device_id: "dev-1".into(),
            lease_seq: seq,
            nonce,
            activation_hash: "hash".into(),
            iat: now,
            exp: now + 3,
        };
        co.on_lease(&hdr(LEASE_TYP), &keys, &lc).unwrap_or_default()
    };
    outs.extend(give_lease(&mut co, "harness-lease-nonce-0000".into(), lease_seq));
    let first_fx: Effects = lower(outs);

    // 6. The core, the pump and the watchdog.
    let core: Core = Arc::new(Mutex::new(Driver::new(co)));
    let (out_tx, out_rx) = tokio::sync::mpsc::channel::<Effects>(64);
    let revokes = Arc::new(Mutex::new(Vec::<(String, StopReason)>::new()));
    {
        let (room, core, revokes) = (room.clone(), core.clone(), revokes.clone());
        tokio::spawn(async move {
            run(&room, events, core, out_rx, Box::new(move |g, r| revokes.lock().unwrap().push((g, r)))).await;
        });
    }
    let _ = out_tx.send(first_fx).await; // `ready` and the first challenge
    let stop_all = Arc::new(AtomicBool::new(false));
    {
        // The watchdog tick and the lease renewal, off the async runtime like the app's.
        let (core, tx, stop) = (core.clone(), out_tx.clone(), stop_all.clone());
        let (grant_id, epoch) = (grant_id.clone(), epoch.clone());
        let keys = KeySet::new(vec!["k1".into()]);
        std::thread::spawn(move || {
            let mut last_lease = Instant::now();
            let mut seq = lease_seq;
            while !stop.load(Ordering::SeqCst) {
                std::thread::sleep(Duration::from_millis(50));
                let mut d = core.lock().unwrap();
                let mut fx = d.tick();
                if last_lease.elapsed() >= Duration::from_millis(1000) {
                    last_lease = Instant::now();
                    if let Some(req) = d.companion_mut().begin_lease() {
                        seq += 1;
                        let now = unix_now() as i64;
                        let lc = LeaseClaims {
                            aud: AUDIENCE.into(),
                            protocol: 1,
                            grant_id: grant_id.clone(),
                            grant_version: 2,
                            epoch: epoch.clone(),
                            device_id: "dev-1".into(),
                            lease_seq: seq,
                            nonce: req.nonce,
                            activation_hash: "hash".into(),
                            iat: now,
                            exp: now + 3,
                        };
                        if let Ok(outs) = d.companion_mut().on_lease(&hdr(LEASE_TYP), &keys, &lc) {
                            fx.extend(lower(outs));
                        }
                    }
                }
                drop(d);
                if !fx.is_empty() {
                    let _ = tx.try_send(fx);
                }
            }
        });
    }

    // 7. The controller: listens for status, subscribes to the screen, then speaks the protocol.
    let seen = Arc::new(Mutex::new(Seen::default()));
    let subscribed_screen = Arc::new(Mutex::new(None::<RemoteVideoTrack>));
    {
        let (seen, sub, companion_identity) = (seen.clone(), subscribed_screen.clone(), companion_identity.clone());
        tokio::spawn(async move {
            while let Some(ev) = c_events.recv().await {
                match ev {
                    RoomEvent::DataReceived { payload, topic, .. } if topic.as_deref() == Some(TOPIC_STATUS) => {
                        parse_status(&payload, &seen)
                    }
                    RoomEvent::TrackSubscribed { track: RemoteTrack::Video(t), publication, participant }
                        if participant.identity().as_str() == companion_identity && publication.source() == TrackSource::Screenshare =>
                    {
                        *sub.lock().unwrap() = Some(t);
                    }
                    _ => {}
                }
            }
        });
    }

    // ── Checks ────────────────────────────────────────────────────────────
    let got_ready = wait_for(10, || seen.lock().unwrap().ready).await;
    report.check("controller received `ready` from the companion", got_ready, "");
    let got_challenge = wait_for(10, || !seen.lock().unwrap().nonces.is_empty()).await;
    report.check("controller received a freshness challenge", got_challenge, "");

    // Subscription: does the controller actually receive the published screen?
    let got_track = wait_for(15, || subscribed_screen.lock().unwrap().is_some()).await;
    report.check("controller subscribed to the companion's screen track", got_track, "");
    if got_track {
        let track = subscribed_screen.lock().unwrap().clone().unwrap();
        let mut stream = NativeVideoStream::new(track.rtc_track());
        let mut frames = 0u32;
        let mut dims = (0u32, 0u32);
        let end = Instant::now() + Duration::from_secs(4);
        while Instant::now() < end {
            match tokio::time::timeout(Duration::from_millis(500), stream.next()).await {
                Ok(Some(f)) => {
                    frames += 1;
                    dims = (f.buffer.width(), f.buffer.height());
                }
                _ => {}
            }
        }
        report.check("the controller decoded real frames of the screen", frames >= 5, &format!("{frames} frames, {}x{}", dims.0, dims.1));
    }

    // Isolation: the companion joined with auto-subscribe off. It must hold no subscription,
    // including to the stranger's published track.
    tokio::time::sleep(Duration::from_secs(2)).await;
    let mut subscribed_to_anything = false;
    let mut saw_stranger_track = false;
    for (_, p) in room.remote_participants() {
        for (_, publication) in p.track_publications() {
            if p.identity().as_str() == stranger_identity {
                saw_stranger_track = true;
            }
            if publication.is_subscribed() {
                subscribed_to_anything = true;
            }
        }
    }
    report.check("the stranger's track is visible to the companion (so the next check means something)", saw_stranger_track, "");
    report.check("the companion subscribed to no one's media", !subscribed_to_anything, "");

    // The protocol: heartbeats, then input.
    let wire = Arc::new(Wire { grant: grant_id.clone(), epoch: epoch.clone(), seq: AtomicU64::new(0), motion_seq: AtomicU64::new(0) });
    let beating = Arc::new(AtomicBool::new(true));
    {
        let (c_room, seen, wire, beating, to) = (c_room.clone(), seen.clone(), wire.clone(), beating.clone(), companion_identity.clone());
        tokio::spawn(async move {
            while beating.load(Ordering::SeqCst) {
                let ch = seen.lock().unwrap().nonces.last().cloned();
                if let Some(ch) = ch {
                    let seq = wire.next_seq();
                    let body = json!({"keys": [], "buttons": [], "last_ack": 0});
                    send_to(&c_room, &to, TOPIC_INPUT, true, wire.envelope("heartbeat", body, &ch, seq)).await;
                }
                tokio::time::sleep(Duration::from_millis(250)).await;
            }
        });
    }
    tokio::time::sleep(Duration::from_millis(600)).await;

    let before = injected(&core).len();
    let ch = seen.lock().unwrap().nonces.last().cloned().unwrap_or_default();
    let (kd, ku) = (wire.next_seq(), wire.next_seq());
    send_to(&c_room, &companion_identity, TOPIC_INPUT, true, wire.envelope("key", json!({"code": "KeyA", "down": true}), &ch, kd)).await;
    send_to(&c_room, &companion_identity, TOPIC_INPUT, true, wire.envelope("key", json!({"code": "KeyA", "down": false}), &ch, ku)).await;
    let keys_arrived = wait_for(5, || injected(&core).iter().filter(|a| matches!(a, Action::Key { .. })).count() >= 2).await;
    report.check("the controller's key press reached the adapter through the gate", keys_arrived, &format!("{} -> {} actions", before, injected(&core).len()));

    let ms = wire.next_motion();
    send_to(&c_room, &companion_identity, TOPIC_MOTION, false, wire.envelope("move", json!({"u": 0.25, "v": 0.75}), &ch, ms)).await;
    let moved = wait_for(3, || injected(&core).iter().any(|a| matches!(a, Action::MoveTo { .. }))).await;
    report.check("a lossy pointer move reached the adapter", moved, "");

    // Refusals: each has the positive twin above.
    let n = injected(&core).len();
    let st = wire.next_seq();
    send_to(&s_room, &companion_identity, TOPIC_INPUT, true, wire.envelope("key", json!({"code": "KeyB", "down": true}), &ch, st)).await;
    tokio::time::sleep(Duration::from_millis(800)).await;
    report.check("the same bytes from a stranger inject nothing", injected(&core).len() == n, "");

    let bad = wire.next_seq();
    send_to(&c_room, &companion_identity, TOPIC_INPUT, true, wire.envelope("key", json!({"code": "KeyC", "down": true}), "not-a-live-challenge", bad)).await;
    tokio::time::sleep(Duration::from_millis(800)).await;
    report.check("a key with a stale or invented challenge injects nothing", injected(&core).len() == n, "");

    report.check("status is directed: the stranger received no status packet", stranger_status.lock().unwrap().status_packets == 0, "");

    // Stop: the owner's physical Stop closes the gate and the controller is told.
    {
        let latch = core.lock().unwrap().companion().stop_handle();
        latch.stop();
        let mut d = core.lock().unwrap();
        let fx = lower(d.companion_mut().sync_after_latch_stop());
        drop(d);
        let _ = out_tx.send(fx).await;
    }
    let told = wait_for(5, || seen.lock().unwrap().stopped.is_some()).await;
    report.check("after Stop the controller received `stopped`", told, &format!("{:?}", seen.lock().unwrap().stopped));
    let after = injected(&core).len();
    let late = wire.next_seq();
    send_to(&c_room, &companion_identity, TOPIC_INPUT, true, wire.envelope("key", json!({"code": "KeyD", "down": true}), &ch, late)).await;
    tokio::time::sleep(Duration::from_millis(800)).await;
    report.check("after Stop nothing more is injected", injected(&core).len() == after, "");
    report.check("the server was told to revoke", !revokes.lock().unwrap().is_empty(), &format!("{:?}", revokes.lock().unwrap()));

    // Teardown.
    beating.store(false, Ordering::SeqCst);
    stop_all.store(true, Ordering::SeqCst);
    stop_screen.store(true, Ordering::SeqCst);
    let _ = room.close().await;
    let _ = c_room.close().await;
    let _ = s_room.close().await;

    println!();
    if report.failed.is_empty() {
        println!("ALL CHECKS PASSED");
    } else {
        println!("{} CHECK(S) FAILED:", report.failed.len());
        for f in &report.failed {
            println!("  - {f}");
        }
        std::process::exit(1);
    }
}
