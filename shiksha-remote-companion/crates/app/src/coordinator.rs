//! The thread that turns "the owner asked this computer to share" into a share, and keeps
//! it alive until it ends.
//!
//! ```text
//! heartbeat reply -> pending request -> (once) share::start: owner confirms natively
//!   -> room joined, screen published -> tick every 100 ms (heartbeat, Stop, capture)
//!   -> end: tell the core, the server and the room
//! ```
//!
//! It runs on its own thread because starting a share blocks on a dialog for up to 30 s,
//! and the device heartbeat (which keeps this computer shown as online) must not stop for
//! that long. It has its own API client for the same reason.
//!
//! A request is put to the owner **once** ([`crate::offer::Offers`]): a "no" is not worn
//! down by the next heartbeat re-reporting the same request.
//!
//! 🔴 Never run against a real server or room; compiled and its pieces tested separately.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::Duration;

use shiksha_companion_core::clock::{MonotonicClock, SystemClock};
use shiksha_companion_core::credentials::Credentials;
use shiksha_companion_platform_windows::grant::GrantKit;
use shiksha_companion_transport::device_api::DeviceApi;
use shiksha_companion_transport::entropy::OsEntropy;
use shiksha_companion_transport::http::ReqwestHttp;
use shiksha_companion_transport::runtime::{SharedDriver, SharedPending};
use tokio::runtime::Runtime;

use crate::offer::Offers;
use crate::pump::{OutboxSlot, RevokeTx};
use crate::share::{self, EndReason, Sharing};
use crate::AppInput;

pub type MakeApi = Arc<dyn Fn() -> Result<DeviceApi<ReqwestHttp>, String> + Send + Sync>;

const POLL: Duration = Duration::from_millis(200);
const TICK: Duration = Duration::from_millis(100);

pub struct Coordinator {
    pub rt: Arc<Runtime>,
    pub driver: SharedDriver<AppInput, SystemClock, OsEntropy>,
    pub kit: Arc<GrantKit>,
    pub creds: Arc<Mutex<Credentials>>,
    pub clock: SystemClock,
    pub pending: SharedPending,
    pub slot: OutboxSlot,
    pub revoke: RevokeTx,
    pub make_api: MakeApi,
    /// Mirrors "a share is live" for the heartbeat (`status: sharing`).
    pub sharing_flag: Arc<AtomicBool>,
    /// The server's kill switch, from the heartbeat. Set means: stop sharing, offer nothing.
    pub disabled: Arc<AtomicBool>,
}

pub fn spawn(c: Coordinator) -> Result<JoinHandle<()>, String> {
    thread::Builder::new().name("coordinator".into()).spawn(move || run(c)).map_err(|e| e.to_string())
}

fn current_access(creds: &Mutex<Credentials>, clock: &SystemClock) -> Option<String> {
    creds.lock().ok().and_then(|c| c.access(clock.now()).map(str::to_owned))
}

fn run(c: Coordinator) {
    let mut api = match (c.make_api)() {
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
                keep(&c, &mut api, sharing);
                c.sharing_flag.store(false, Ordering::SeqCst);
            }
        }
    }
}

/// Tick the share until it ends, then take it down.
fn keep(c: &Coordinator, api: &mut DeviceApi<ReqwestHttp>, mut sharing: Sharing) {
    loop {
        thread::sleep(TICK);
        let access = current_access(&c.creds, &c.clock);
        let ended = if c.disabled.load(Ordering::SeqCst) {
            Some(EndReason::ServerClosed)
        } else {
            sharing.tick(api, access.as_deref(), c.clock.now())
        };
        if let Some(reason) = ended {
            eprintln!("share ended: {reason:?}");
            sharing.end(api, &c.driver, access.as_deref(), reason);
            return;
        }
    }
}
