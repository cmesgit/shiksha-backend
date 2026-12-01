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
//! activation, lease and challenge protocol, on the real clock. The harness plays the server
//! (activation and lease claims are built directly, as the gate's own tests do) and the
//! controller (a second participant speaking the wire protocol, heartbeating from the start
//! like a real one).
//!
//! Two grants are run: the first is ended by the owner's Stop, the second by the controller
//! going silent (heartbeat loss), so both ways authority ends are seen on the real clock.
//!
//! It prints PASS or FAIL per check and exits non-zero if any failed (2: could not join,
//! 3: overall timeout).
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
use shiksha_companion_core::companion::{Capture, Companion, DeviceIdentity, InputOrigin, StopLatch, StopReason};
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
const OVERALL_TIMEOUT_S: u64 = 150;

// ── Reporting ─────────────────────────────────────────────────────────────

#[derive(Default)]
struct Report {
    failed: Vec<String>,
}

impl Report {
    fn check(&mut self, name: &str, ok: bool, detail: &str) {
        println!(
            "{}  {name}{}",
            if ok { "PASS" } else { "FAIL" },
            if detail.is_empty() { String::new() } else { format!("  ({detail})") }
        );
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

/// Which grant is live, shared by the controller's sender, the lease renewer and the checks.
struct GrantIds {
    grant_id: String,
    epoch: String,
    lease_seq: u64,
}

type Ids = Arc<Mutex<GrantIds>>;

/// The controller's packet writer. One lock covers "take the next sequence number" and "send",
/// so reliable packets leave in sequence order even when the heartbeat task and a test send at
/// the same moment (an unordered pair would look to the gate like a sequence gap).
struct Wire {
    ids: Ids,
    seq: AtomicU64,
    motion_seq: AtomicU64,
    order: tokio::sync::Mutex<()>,
}

impl Wire {
    fn new(ids: Ids) -> Self {
        Self { ids, seq: AtomicU64::new(0), motion_seq: AtomicU64::new(0), order: tokio::sync::Mutex::new(()) }
    }

    /// A new grant starts its sequences afresh.
    fn reset(&self) {
        self.seq.store(0, Ordering::SeqCst);
        self.motion_seq.store(0, Ordering::SeqCst);
    }

    fn envelope(&self, kind: &str, body: Value, challenge: &str, seq: u64) -> Vec<u8> {
        let ids = self.ids.lock().unwrap();
        json!({
            "v": 1, "grant_id": ids.grant_id, "epoch": ids.epoch, "seq": seq,
            "challenge": challenge, "capture_generation": 1, "kind": kind, "body": body
        })
        .to_string()
        .into_bytes()
    }

    async fn reliable(&self, room: &Room, to: &str, kind: &str, body: Value, challenge: &str) {
        let _g = self.order.lock().await;
        let seq = self.seq.fetch_add(1, Ordering::SeqCst) + 1;
        send_to(room, to, TOPIC_INPUT, true, self.envelope(kind, body, challenge, seq)).await;
    }

    /// A packet that is supposed to have **no effect** (a stranger's, or one with an invented
    /// challenge). It carries the next sequence number *without taking it*, so it cannot make a
    /// gap in the controller's own sequence: only the gate's refusal is being tested.
    async fn reliable_without_taking_a_seq(&self, room: &Room, to: &str, kind: &str, body: Value, challenge: &str) {
        let _g = self.order.lock().await;
        let seq = self.seq.load(Ordering::SeqCst) + 1;
        send_to(room, to, TOPIC_INPUT, true, self.envelope(kind, body, challenge, seq)).await;
    }

    async fn motion(&self, room: &Room, to: &str, kind: &str, body: Value, challenge: &str) {
        let _g = self.order.lock().await;
        let seq = self.motion_seq.fetch_add(1, Ordering::SeqCst) + 1;
        send_to(room, to, TOPIC_MOTION, false, self.envelope(kind, body, challenge, seq)).await;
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

/// What the "server" needs to know to sign a grant for this companion.
struct Setup {
    room_name: String,
    hb: String,
    companion_identity: String,
    companion_sid: String,
    controller_identity: String,
    controller_sid: String,
    track_sid: String,
    /// The core's own clock: `Mono` readings are only comparable within one clock.
    clock: SystemClock,
}

fn lease_claims(ids: &GrantIds, nonce: String, seq: u64) -> LeaseClaims {
    let now = unix_now() as i64;
    LeaseClaims {
        aud: AUDIENCE.into(),
        protocol: 1,
        grant_id: ids.grant_id.clone(),
        grant_version: 2,
        epoch: ids.epoch.clone(),
        device_id: "dev-1".into(),
        lease_seq: seq,
        nonce,
        activation_hash: "hash".into(),
        iat: now,
        exp: now + 3,
    }
}

/// Activate grant number `n`, with the claims the server would have signed, and take its first
/// lease. Returns what the transport must send (`ready` and the first challenge).
fn activate_grant(core: &Core, ids: &Ids, s: &Setup, n: u32) -> Result<Effects, String> {
    let grant_id = format!("00000000-0000-4000-8000-0000000000a{n}");
    let epoch = format!("00000000-0000-4000-8000-0000000000e{n}");
    {
        let mut g = ids.lock().unwrap();
        g.grant_id = grant_id.clone();
        g.epoch = epoch.clone();
        g.lease_seq = 1;
    }
    let caps: Vec<String> = ["pointer.move", "keyboard.physical"].iter().map(|c| c.to_string()).collect();
    let wall = unix_now() as i64;
    let claims = ActivationClaims {
        aud: AUDIENCE.into(),
        protocol: 1,
        grant_id,
        grant_version: 2,
        epoch,
        room_name: s.room_name.clone(),
        controller_identity: s.controller_identity.clone(),
        controller_sid: s.controller_sid.clone(),
        companion_identity: s.companion_identity.clone(),
        companion_sid: s.companion_sid.clone(),
        device_id: "dev-1".into(),
        device_thumbprint: "thumb".into(),
        host_binding_id: s.hb.clone(),
        capabilities: caps.clone(),
        capture_generation: 1,
        track_sid: s.track_sid.clone(),
        display_id: "harness".into(),
        nbf: wall - 5,
        exp: wall + 600,
    };
    let keys = KeySet::new(vec!["k1".into()]);
    let mut d = core.lock().unwrap();
    let co = d.companion_mut();
    let sent = s.clock.now();
    co.activate(InputOrigin::Physical, &hdr(ACTIVATION_TYP), &keys, claims, "hash".into(), caps, wall, sent)
        .map_err(|e| format!("activate: {e:?}"))?;
    let nonce = format!("harness-lease-nonce-{n:04}");
    if !co.adopt_activation_lease(nonce.clone(), sent) {
        return Err("the activation lease was not adopted".into());
    }
    let lc = lease_claims(&ids.lock().unwrap(), nonce, 1);
    let outs = co.on_lease(&hdr(LEASE_TYP), &keys, &lc).map_err(|e| format!("first lease: {e:?}"))?;
    Ok(lower(outs))
}

// ── The run ───────────────────────────────────────────────────────────────

/// The run is one long `async` function with a large state; the default main-thread stack
/// (1 MB on Windows) overflows on it, so it runs on a thread with room to spare.
fn main() {
    let t = std::thread::Builder::new()
        .stack_size(64 << 20)
        .spawn(|| {
            let rt = tokio::runtime::Builder::new_multi_thread().enable_all().build().expect("tokio runtime");
            rt.block_on(real_main());
        })
        .expect("spawn");
    let _ = t.join();
}

async fn real_main() {
    // A hard stop: a hang must never look like a pass, or a stuck CI job.
    std::thread::spawn(|| {
        std::thread::sleep(Duration::from_secs(OVERALL_TIMEOUT_S));
        println!("FAIL  the harness did not finish within {OVERALL_TIMEOUT_S} s (a hang: see the last line above)");
        std::process::exit(3);
    });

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

    // 1. Controller first: its LiveKit SID is what an activation ticket must name.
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

    // 2. The companion: the real core, the real join (with its room and identity checks).
    let clock = SystemClock::new();
    let mut co = Companion::new(
        FakeInputAdapter::new(),
        clock,
        OsEntropy,
        StopLatch::new(),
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
    s_source.capture_frame(&VideoFrame::new(VideoRotation::VideoRotation0, I420Buffer::new(160, 90)));

    // 5. The core, the pump, the watchdog and the lease renewer.
    let setup = Setup {
        room_name: room_name.clone(),
        hb: hb.clone(),
        companion_identity: companion_identity.clone(),
        companion_sid,
        controller_identity: controller_identity.clone(),
        controller_sid,
        track_sid: published.track_sid.clone(),
        clock,
    };
    let ids: Ids = Arc::new(Mutex::new(GrantIds { grant_id: String::new(), epoch: String::new(), lease_seq: 1 }));
    let core: Core = Arc::new(Mutex::new(Driver::new(co)));
    let (out_tx, out_rx) = tokio::sync::mpsc::channel::<Effects>(64);
    let revokes = Arc::new(Mutex::new(Vec::<(String, StopReason)>::new()));
    {
        let (room, core, revokes) = (room.clone(), core.clone(), revokes.clone());
        tokio::spawn(async move {
            run(&room, events, core, out_rx, Box::new(move |g, r| revokes.lock().unwrap().push((g, r)))).await;
        });
    }
    let stop_all = Arc::new(AtomicBool::new(false));
    {
        // Off the async runtime, like the app's own watchdog thread.
        let (core, tx, stop, ids) = (core.clone(), out_tx.clone(), stop_all.clone(), ids.clone());
        std::thread::spawn(move || {
            let keys = KeySet::new(vec!["k1".into()]);
            let mut last_lease = Instant::now();
            while !stop.load(Ordering::SeqCst) {
                std::thread::sleep(Duration::from_millis(50));
                let mut d = core.lock().unwrap();
                let mut fx = d.tick();
                if last_lease.elapsed() >= Duration::from_millis(1000) {
                    last_lease = Instant::now();
                    if let Some(req) = d.companion_mut().begin_lease() {
                        let lc = {
                            let mut g = ids.lock().unwrap();
                            g.lease_seq += 1;
                            let seq = g.lease_seq;
                            lease_claims(&g, req.nonce, seq)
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

    // 6. The controller: listens for status and for the screen track.
    let seen = Arc::new(Mutex::new(Seen::default()));
    let subscribed_screen = Arc::new(Mutex::new(None::<RemoteVideoTrack>));
    {
        let (seen, sub, who) = (seen.clone(), subscribed_screen.clone(), companion_identity.clone());
        tokio::spawn(async move {
            while let Some(ev) = c_events.recv().await {
                match ev {
                    RoomEvent::DataReceived { payload, topic, .. } if topic.as_deref() == Some(TOPIC_STATUS) => {
                        parse_status(&payload, &seen)
                    }
                    RoomEvent::TrackSubscribed { track: RemoteTrack::Video(t), publication, participant }
                        if participant.identity().as_str() == who && publication.source() == TrackSource::Screenshare =>
                    {
                        *sub.lock().unwrap() = Some(t);
                    }
                    _ => {}
                }
            }
        });
    }

    // ════ Grant 1: a normal grant, ended by the owner's Stop ═════════════════
    println!("\n-- grant 1: input, refusals, Stop");
    match activate_grant(&core, &ids, &setup, 1) {
        Ok(fx) => {
            report.check("the core accepted the activation and its first lease", true, "");
            let _ = out_tx.send(fx).await; // `ready` and the first challenge
        }
        Err(e) => {
            report.check("the core accepted the activation and its first lease", false, &e);
            std::process::exit(1);
        }
    }

    let got_ready = wait_for(10, || seen.lock().unwrap().ready).await;
    report.check("controller received `ready` from the companion", got_ready, "");
    let got_challenge = wait_for(10, || !seen.lock().unwrap().nonces.is_empty()).await;
    report.check("controller received a freshness challenge", got_challenge, "");

    // The controller heartbeats from the first moment, like a real one: the gate ends a grant
    // that goes a second without one.
    let wire = Arc::new(Wire::new(ids.clone()));
    let beating = Arc::new(AtomicBool::new(true));
    {
        let (c_room, seen, wire, beating, to) = (c_room.clone(), seen.clone(), wire.clone(), beating.clone(), companion_identity.clone());
        tokio::spawn(async move {
            while beating.load(Ordering::SeqCst) {
                let ch = seen.lock().unwrap().nonces.last().cloned();
                if let Some(ch) = ch {
                    wire.reliable(&c_room, &to, "heartbeat", json!({"keys": [], "buttons": [], "last_ack": 0}), &ch).await;
                }
                tokio::time::sleep(Duration::from_millis(250)).await;
            }
        });
    }

    // Subscription: does the controller actually receive the published screen?
    let got_track = wait_for(15, || subscribed_screen.lock().unwrap().is_some()).await;
    report.check("controller subscribed to the companion's screen track", got_track, "");
    if got_track {
        let track = subscribed_screen.lock().unwrap().clone().unwrap();
        let mut stream = NativeVideoStream::new(track.rtc_track());
        let (mut frames, mut dims) = (0u32, (0u32, 0u32));
        let end = Instant::now() + Duration::from_secs(4);
        while Instant::now() < end {
            if let Ok(Some(f)) = tokio::time::timeout(Duration::from_millis(500), stream.next()).await {
                frames += 1;
                dims = (f.buffer.width(), f.buffer.height());
            }
        }
        report.check("the controller decoded real frames of the screen", frames >= 5, &format!("{frames} frames, {}x{}", dims.0, dims.1));
    }

    // Isolation: the companion joined with auto-subscribe off. It must hold no subscription,
    // including to the stranger's published track.
    tokio::time::sleep(Duration::from_secs(2)).await;
    let (mut subscribed_to_anything, mut saw_stranger_track) = (false, false);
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
    report.check("the grant is still live after all of that (heartbeats are being accepted)", core.lock().unwrap().companion().is_controlled(), "");

    // Input through the gate.
    let before = injected(&core).len();
    let ch = seen.lock().unwrap().nonces.last().cloned().unwrap_or_default();
    wire.reliable(&c_room, &companion_identity, "key", json!({"code": "KeyA", "down": true}), &ch).await;
    wire.reliable(&c_room, &companion_identity, "key", json!({"code": "KeyA", "down": false}), &ch).await;
    let keys_arrived = wait_for(5, || injected(&core).iter().filter(|a| matches!(a, Action::Key { .. })).count() >= 2).await;
    report.check("the controller's key press reached the adapter through the gate", keys_arrived, &format!("{before} -> {} actions", injected(&core).len()));

    wire.motion(&c_room, &companion_identity, "move", json!({"u": 0.25, "v": 0.75}), &ch).await;
    let moved = wait_for(3, || injected(&core).iter().any(|a| matches!(a, Action::MoveTo { .. }))).await;
    report.check("a lossy pointer move reached the adapter", moved, "");

    // Refusals: each has its positive twin above.
    let n = injected(&core).len();
    wire.reliable_without_taking_a_seq(&s_room, &companion_identity, "key", json!({"code": "KeyB", "down": true}), &ch).await;
    tokio::time::sleep(Duration::from_millis(800)).await;
    report.check("the same bytes from a stranger inject nothing", injected(&core).len() == n, "");

    wire.reliable_without_taking_a_seq(&c_room, &companion_identity, "key", json!({"code": "KeyC", "down": true}), "not-a-live-challenge").await;
    tokio::time::sleep(Duration::from_millis(800)).await;
    report.check("a key with a stale or invented challenge injects nothing", injected(&core).len() == n, "");

    report.check("status is directed: the stranger received no status packet", stranger_status.lock().unwrap().status_packets == 0, "");

    // The owner's Stop closes the gate and the controller is told.
    {
        let latch = core.lock().unwrap().companion().stop_handle();
        latch.owner_stop();
        let mut d = core.lock().unwrap();
        let fx = lower(d.companion_mut().sync_after_latch_stop());
        drop(d);
        let _ = out_tx.send(fx).await;
    }
    let told = wait_for(5, || seen.lock().unwrap().stopped.is_some()).await;
    let reason = seen.lock().unwrap().stopped.clone();
    report.check("after Stop the controller received `stopped` for the right reason", told && reason.as_deref() == Some("local_stop"), &format!("{reason:?}"));
    let after = injected(&core).len();
    wire.reliable(&c_room, &companion_identity, "key", json!({"code": "KeyD", "down": true}), &ch).await;
    tokio::time::sleep(Duration::from_millis(800)).await;
    report.check("after Stop nothing more is injected", injected(&core).len() == after, "");
    tokio::time::sleep(Duration::from_millis(300)).await;
    let revoke_snapshot = revokes.lock().unwrap().clone(); // one lock, released before formatting
    report.check("the server was told to revoke", !revoke_snapshot.is_empty(), &format!("{revoke_snapshot:?}"));

    // ════ Grant 2: authority ends because the controller goes silent ═════════
    println!("\n-- grant 2: heartbeat loss on the real clock");
    wire.reset();
    {
        let mut s = seen.lock().unwrap();
        s.ready = false;
        s.stopped = None;
    }
    match activate_grant(&core, &ids, &setup, 2) {
        Ok(fx) => {
            report.check("a fresh grant activates after the first one ended", true, "");
            let _ = out_tx.send(fx).await;
        }
        Err(e) => report.check("a fresh grant activates after the first one ended", false, &e),
    }
    let ready2 = wait_for(10, || seen.lock().unwrap().ready).await;
    report.check("controller received `ready` for the second grant", ready2, "");
    let live_before = core.lock().unwrap().companion().is_controlled();
    beating.store(false, Ordering::SeqCst); // the controller goes silent
    let silent_at = Instant::now();
    let ended = wait_for(8, || seen.lock().unwrap().stopped.is_some()).await;
    let reason2 = seen.lock().unwrap().stopped.clone();
    report.check(
        "with no heartbeats the grant ended and the controller was told why",
        live_before && ended && reason2.as_deref() == Some("heartbeat_timeout"),
        &format!("{reason2:?} after {:.1}s", silent_at.elapsed().as_secs_f32()),
    );
    report.check("the gate is closed afterwards", !core.lock().unwrap().companion().is_controlled(), "");

    // Teardown.
    stop_all.store(true, Ordering::SeqCst);
    stop_screen.store(true, Ordering::SeqCst);
    let _ = tokio::time::timeout(Duration::from_secs(5), room.close()).await;
    let _ = tokio::time::timeout(Duration::from_secs(5), c_room.close()).await;
    let _ = tokio::time::timeout(Duration::from_secs(5), s_room.close()).await;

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
