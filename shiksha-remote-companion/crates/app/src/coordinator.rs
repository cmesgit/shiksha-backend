//! The thread that turns "the owner asked this computer to share" into a share, keeps it
//! alive, and (if the server's signing key is pinned) accepts control requests inside it.
//!
//! ```text
//! heartbeat reply -> pending request -> (once) share::start: owner confirms natively
//!   -> room joined, screen published
//!        |- this thread: tick every 100 ms (heartbeat, Stop, capture)
//!        |- the share heartbeat (2 s) lists grants the owner approved -> grant id (once each)
//!        '- control thread: per id: get_grant -> native consent -> activate -> lease loop
//!   -> end: tell the core, the server and the room
//! ```
//!
//! Separate threads, because each blocks for a different reason and none may starve another:
//! starting a share waits on a dialog (up to 30 s); the host-binding heartbeat must go out
//! every 2 s regardless; a control consent dialog waits up to 30 s too; a lease renewal has a
//! 1.5 s HTTP bound and is due every second. Each has its own API client.
//!
//! A request is put to the owner **once** ([`crate::offer::Offers`]): a "no" is not worn
//! down by the next heartbeat re-reporting the same request.
//!
//! 🔴 **Never run against a real server or room.** Compiled; the pieces are tested separately
//! (HTTP against fakes, the socket against a loopback server, consent on hardware).
//!
//! The device learns of an approved grant from the host-binding heartbeat reply
//! (`approved_grants`), because the contract's device notification socket was never built on
//! the server (found by the first end-to-end run). Each id is offered to the control thread
//! once per share: a "no" at the dialog is not worn down by the next heartbeat.

use std::sync::atomic::{AtomicBool, Ordering};
use std::collections::HashSet;
use std::sync::mpsc::{channel, Receiver, Sender};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::Duration;

use shiksha_companion_core::clock::{MonotonicClock, SystemClock};
use shiksha_companion_core::companion::StopReason;
use shiksha_companion_core::credentials::Credentials;
use shiksha_companion_core::drivers::{LeaseDriver, LEASE_HTTP_TIMEOUT_MS};
use shiksha_companion_platform_windows::elevation::{front_window, Front};
use shiksha_companion_platform_windows::grant::{apply, GrantGuard, GrantKit};
use shiksha_companion_transport::device_api::DeviceApi;
use shiksha_companion_transport::entropy::OsEntropy;
use shiksha_companion_transport::http::ReqwestHttp;
use shiksha_companion_transport::jwt::TrustRoot;
use shiksha_companion_transport::request::Context;
use shiksha_companion_transport::runtime::{lock_driver, LeaseWorker, SharedDriver, SharedPending};
use shiksha_companion_transport::session::lower;
use tokio::runtime::Runtime;

use crate::control::{self, Outcome};
use crate::offer::Offers;
use crate::pump::{route, OutboxSlot, RevokeTx, SlotSink};
use crate::share::{self, EndReason, Sharing};
use crate::AppInput;

pub type MakeApi = Arc<dyn Fn(Duration) -> Result<DeviceApi<ReqwestHttp>, String> + Send + Sync>;

const POLL: Duration = Duration::from_millis(200);
const TICK: Duration = Duration::from_millis(100);
const GUARD_POLL: Duration = Duration::from_millis(50);
const FRONT_POLL: Duration = Duration::from_millis(500);
/// How long the owner sees why control ended when an administrator window blocked it.
const ELEVATED_NOTICE: Duration = Duration::from_secs(5);
const ELEVATED_NOTICE_TEXT: &str =
    "Remote control ended: an administrator window was in front.
Windows does not let remote input reach administrator windows.";

pub struct Coordinator {
    pub rt: Arc<Runtime>,
    pub driver: SharedDriver<AppInput, SystemClock, OsEntropy>,
    pub kit: Arc<GrantKit>,
    pub creds: Arc<Mutex<Credentials>>,
    pub clock: SystemClock,
    pub pending: SharedPending,
    pub slot: OutboxSlot,
    pub revoke: RevokeTx,
    /// Builds an API client with the given HTTP timeout. Each thread makes its own.
    pub make_api: MakeApi,
    /// Mirrors "a share is live" for the heartbeat (`status: sharing`).
    pub sharing_flag: Arc<AtomicBool>,
    /// The server's kill switch, from the heartbeat. Set means: stop sharing, offer nothing.
    pub disabled: Arc<AtomicBool>,
    /// The server's pinned signing keys. `None`: share, but never accept control.
    pub trust: Option<Arc<TrustRoot>>,
}

pub fn spawn(c: Coordinator) -> Result<JoinHandle<()>, String> {
    let c = Arc::new(c);
    thread::Builder::new().name("coordinator".into()).spawn(move || run(c)).map_err(|e| e.to_string())
}

fn current_access(creds: &Mutex<Credentials>, clock: &SystemClock) -> Option<String> {
    creds.lock().ok().and_then(|c| c.access(clock.now()).map(str::to_owned))
}

fn unix_now() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

fn run(c: Arc<Coordinator>) {
    let mut api = match (c.make_api)(crate::DEVICE_HTTP_TIMEOUT) {
        Ok(a) => a,
        Err(e) => {
            eprintln!("coordinator could not start: {e}");
            return;
        }
    };
    let mut offers = Offers::default();
    let mut generation: u64 = 0;

    loop {
        thread::sleep(POLL);
        if c.disabled.load(Ordering::SeqCst) {
            continue;
        }
        let pending = c.pending.lock().ok().and_then(|g| g.clone());
        let Some(offer) = offers.next(pending.as_ref(), c.clock.now()) else { continue };
        let Some(access) = current_access(&c.creds, &c.clock) else { continue };

        // Put to the owner exactly once, whatever happens next.
        offers.handled(&offer.id);
        generation += 1;
        println!("A request to share this computer's screen arrived; asking the owner.");

        match share::start(
            &c.rt, &mut api, &c.driver, &c.kit, c.clock, &access, &offer.id, generation, &offer.room_label,
            &c.slot, &c.revoke,
        ) {
            Err(e) => eprintln!("share not started: {e:?}"),
            Ok(sharing) => {
                c.sharing_flag.store(true, Ordering::SeqCst);
                keep(&c, &mut api, sharing, &offer.room_label);
                c.sharing_flag.store(false, Ordering::SeqCst);
            }
        }
    }
}

/// Longer than the server's 30 s resume-intent window, so one intent is put to the owner once;
/// a fresh intent after this is a fresh question.
const RESUME_OFFER_COOLDOWN: Duration = Duration::from_secs(35);

/// Tick the share until it ends, then take it down.
fn keep(c: &Arc<Coordinator>, api: &mut DeviceApi<ReqwestHttp>, mut sharing: Sharing, label: &str) {
    // Control is only possible with a pinned key; sharing never needs one.
    let stop = Arc::new(AtomicBool::new(false));
    let grant_tx = if c.trust.is_some() { Some(start_control(c, sharing.generation(), label.to_string(), stop.clone())) } else { None };
    let mut offered: HashSet<String> = HashSet::new();
    let mut resume_offered: std::collections::HashMap<String, std::time::Instant> = std::collections::HashMap::new();

    loop {
        thread::sleep(TICK);
        let access = current_access(&c.creds, &c.clock);
        let ended = if c.disabled.load(Ordering::SeqCst) {
            Some(EndReason::ServerClosed)
        } else {
            sharing.tick(api, access.as_deref(), c.clock.now())
        };
        for id in sharing.take_approved() {
            if let Some(tx) = &grant_tx {
                if offered.insert(id.clone()) {
                    println!("The owner approved a control request ({id}); checking it.");
                    let _ = tx.send(id);
                }
            }
        }
        // A paused grant whose owner asked to resume. The control thread re-reads the grant
        // and only asks the owner if this companion is actually holding that pause. The
        // heartbeat repeats the id for the whole 30 s intent window, so one prompt per window.
        for id in sharing.take_resume() {
            if let Some(tx) = &grant_tx {
                let recently = resume_offered.get(&id).is_some_and(|t| t.elapsed() < RESUME_OFFER_COOLDOWN);
                if !recently {
                    println!("The owner asked to resume control ({id}); checking it.");
                    resume_offered.insert(id.clone(), std::time::Instant::now());
                    let _ = tx.send(id);
                }
            }
        }
        if let Some(reason) = ended {
            eprintln!("share ended: {reason:?}");
            // Stop listening first: no new request may start once the share is going down.
            stop.store(true, Ordering::SeqCst);
            sharing.end(api, &c.driver, access.as_deref(), reason);
            return;
        }
    }
}

// ── The notification and control threads ──────────────────────────────────

fn start_control(c: &Arc<Coordinator>, generation: u64, label: String, stop: Arc<AtomicBool>) -> Sender<String> {
    let (grant_tx, grant_rx) = channel::<String>();
    let c = c.clone();
    let _ = thread::Builder::new().name("control".into()).spawn(move || control_loop(c, grant_rx, generation, label, stop));
    grant_tx
}

/// One grant at a time. Each id is checked against the server (`get_grant`), so a
/// notification that is not about an approved grant, or is stale, is simply ignored.
fn control_loop(c: Arc<Coordinator>, grants: Receiver<String>, generation: u64, label: String, stop: Arc<AtomicBool>) {
    let Some(trust) = c.trust.clone() else { return };
    let mut api = match (c.make_api)(crate::DEVICE_HTTP_TIMEOUT) {
        Ok(a) => a,
        Err(e) => {
            eprintln!("control thread could not start: {e}");
            return;
        }
    };
    loop {
        let id = match grants.recv_timeout(Duration::from_millis(200)) {
            Ok(id) => id,
            Err(std::sync::mpsc::RecvTimeoutError::Timeout) => {
                if stop.load(Ordering::SeqCst) {
                    return;
                }
                continue;
            }
            Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => return,
        };
        if stop.load(Ordering::SeqCst) {
            return;
        }
        let Some(access) = current_access(&c.creds, &c.clock) else { continue };
        let ctx = Context {
            meeting_title: label.clone(),
            display_label: "This computer's screen".to_string(),
            stop_shortcut: c.kit.stop_shortcut(),
            local_capture_generation: generation,
        };
        let fresh = || current_access(&c.creds, &c.clock);
        match control::handle_grant(&mut api, &c.driver, &trust, &c.kit, c.clock, &access, &fresh, &id, ctx, unix_now()) {
            Outcome::Active { guard, effects } => {
                route(effects, &c.slot, &c.revoke);
                run_grant(&c, &trust, guard, id, &stop);
            }
            Outcome::NotReady(why) => eprintln!("grant {id}: not ready ({why:?})"),
            Outcome::NotApproved(why) => eprintln!("grant {id}: not approved ({why:?})"),
            Outcome::ActivationFailed(why) => eprintln!("grant {id}: activation failed ({why:?})"),
            Outcome::Api(why) => eprintln!("grant {id}: could not read it ({why:?})"),
        }
    }
}

/// While a grant is live: renew its lease every second, and turn the owner's Stop and any
/// physical activity into the core's cleanup. Returns when authority has ended.
fn run_grant(c: &Arc<Coordinator>, trust: &Arc<TrustRoot>, guard: GrantGuard, grant_id: String, stop: &AtomicBool) {
    // A short timeout on purpose: a lease reply later than this is useless (the core caps it).
    let api = match (c.make_api)(Duration::from_millis(LEASE_HTTP_TIMEOUT_MS)) {
        Ok(a) => a,
        Err(e) => {
            eprintln!("lease client could not start: {e}");
            let fx = lower(lock_driver(&c.driver).companion_mut().local_stop());
            route(fx, &c.slot, &c.revoke);
            return;
        }
    };
    let mut leases = LeaseWorker {
        api,
        creds: c.creds.clone(),
        driver: c.driver.clone(),
        clock: Box::new(c.clock),
        schedule: LeaseDriver::new(c.clock.now()),
        trust: trust.clone(),
        sink: Box::new(SlotSink { slot: c.slot.clone(), revoke: c.revoke.clone() }),
        grant_id: Some(grant_id.clone()),
    };

    // Windows silently drops injected input aimed at an administrator window. Say so on the
    // always-visible indicator rather than letting a controller wonder why nothing happens.
    let mut last_front_check = std::time::Instant::now() - FRONT_POLL;
    let mut shown = Front::Unknown;

    loop {
        thread::sleep(GUARD_POLL);
        if last_front_check.elapsed() >= FRONT_POLL {
            last_front_check = std::time::Instant::now();
            let now_front = front_window();
            if now_front != shown {
                match now_front {
                    Front::ElevatedAbove => guard.warn_status_text("An administrator window is in front: input may be blocked."),
                    _ => guard.restore_status_text(),
                }
                shown = now_front;
            }
        }
        for ev in guard.poll() {
            let fx = lower(apply(lock_driver(&c.driver).companion_mut(), ev));
            route(fx, &c.slot, &c.revoke);
        }
        leases.step();
        let controlled = lock_driver(&c.driver).companion().is_controlled();
        if !controlled || leases.grant_id.is_none() {
            break;
        }
        if stop.load(Ordering::SeqCst) {
            // The share is ending; its `end_share` closes the gate. Make sure ours is too.
            let fx = lower(lock_driver(&c.driver).companion_mut().end_share(StopReason::LocalStop));
            route(fx, &c.slot, &c.revoke);
            break;
        }
    }
    // Control already ended (the gate is closed). If Windows refused the controller's input
    // because an administrator window was in front, tell the owner why on the indicator they
    // are already looking at, briefly, before it goes away.
    if lock_driver(&c.driver).companion().last_stop() == Some(StopReason::ElevatedWindow) {
        println!("Control ended: an administrator window was in front, and Windows does not let remote input reach it.");
        guard.set_status_text(ELEVATED_NOTICE_TEXT.into());
        thread::sleep(ELEVATED_NOTICE);
    }
    // `guard` drops here: the indicator and the input monitor go away.
}
