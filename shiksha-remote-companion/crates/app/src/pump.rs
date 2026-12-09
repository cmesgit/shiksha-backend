//! Where the core's outputs go.
//!
//! The core produces `Effects`: status packets for the controller and best-effort
//! revoke notices for the server. Two destinations:
//!
//! * **packets** go to the room, through the `livekit::run` task that owns it. That task
//!   exists only while sharing, so the sender sits in a swappable slot.
//! * **revokes** go to one long-lived thread that owns its own `DeviceApi` and calls
//!   `grants/{id}/terminate/`. Blocking HTTP never runs on the async task.
//!
//! Nothing here decides anything. A revoke is a *notice*: the gate was already closed
//! when it was produced, so a lost or late one never leaves input open.

use std::sync::mpsc::{channel, Sender};
use std::sync::{Arc, Mutex};
use std::thread;

use shiksha_companion_core::clock::{MonotonicClock, SystemClock};
use shiksha_companion_core::companion::StopReason;
use shiksha_companion_core::credentials::Credentials;
use shiksha_companion_livekit::OnRevoke;
use shiksha_companion_transport::device_api::DeviceApi;
use shiksha_companion_transport::http::ReqwestHttp;
use shiksha_companion_transport::session::Effects;
use shiksha_companion_transport::share::server_reason;

pub type OutboxSlot = Arc<Mutex<Option<tokio::sync::mpsc::Sender<Effects>>>>;
pub type RevokeTx = Sender<(String, StopReason)>;

pub fn new_slot() -> OutboxSlot {
    Arc::new(Mutex::new(None))
}

/// Send effects where they belong. With no room, packets have nowhere to go (there is no
/// controller to tell), but revokes must still reach the server.
pub fn route(fx: Effects, slot: &OutboxSlot, revoke: &RevokeTx) {
    if fx.is_empty() {
        return;
    }
    let sender = slot.lock().ok().and_then(|g| g.clone());
    match sender {
        // The room's task sends the packets and calls `on_revoke` for the revokes.
        Some(tx) => {
            if let Err(e) = tx.try_send(fx) {
                // A full or closed queue: keep the revokes, which matter more than status.
                let fx = match e {
                    tokio::sync::mpsc::error::TrySendError::Full(f) | tokio::sync::mpsc::error::TrySendError::Closed(f) => f,
                };
                for (g, r) in fx.revokes {
                    let _ = revoke.send((g, r));
                }
            }
        }
        None => {
            for (g, r) in fx.revokes {
                let _ = revoke.send((g, r));
            }
        }
    }
}

/// Lets the transport's lease worker emit into the same routing as everything else.
pub struct SlotSink {
    pub slot: OutboxSlot,
    pub revoke: RevokeTx,
}

impl shiksha_companion_transport::runtime::EffectSink for SlotSink {
    fn emit(&self, fx: Effects) {
        route(fx, &self.slot, &self.revoke);
    }
}

/// The callback `livekit::run` calls for each revoke notice.
pub fn on_revoke(revoke: RevokeTx) -> OnRevoke {
    Box::new(move |grant_id, reason| {
        let _ = revoke.send((grant_id, reason));
    })
}

/// The thread that tells the server. `make_api` runs on that thread because the API
/// holds boxed signers that are not `Send`.
pub fn spawn_revoker(
    make_api: impl FnOnce() -> Result<DeviceApi<ReqwestHttp>, String> + Send + 'static,
    creds: Arc<Mutex<Credentials>>,
    clock: SystemClock,
) -> Result<RevokeTx, String> {
    let (tx, rx) = channel::<(String, StopReason)>();
    thread::Builder::new()
        .name("revoker".into())
        .spawn(move || {
            let mut api = match make_api() {
                Ok(a) => a,
                Err(e) => {
                    eprintln!("revoker could not start: {e}");
                    return;
                }
            };
            while let Ok((grant_id, reason)) = rx.recv() {
                let access = creds.lock().ok().and_then(|c| c.access(clock.now()).map(str::to_owned));
                let Some(access) = access else {
                    eprintln!("revoke of a grant not sent: no usable access token");
                    continue;
                };
                // `terminate` wants a version; the server says a stale one still revokes
                // ("stop wins"), so a failed read is 0, not a reason to skip the revoke.
                let version = api.get_grant(&access, &grant_id).map(|g| g.version).unwrap_or(0);
                if let Err(e) = api.terminate(&access, &grant_id, server_reason(reason), version) {
                    eprintln!("revoke of a grant failed: {e:?}");
                }
            }
        })
        .map_err(|e| e.to_string())?;
    Ok(tx)
}

#[cfg(test)]
mod tests {
    use super::*;
    use shiksha_companion_transport::session::Packet;

    fn revoking() -> Effects {
        Effects { revokes: vec![("g1".into(), StopReason::LocalStop)], ..Default::default() }
    }

    fn with_packet() -> Effects {
        Effects {
            packets: vec![Packet { to_identity: "x".into(), topic: "t", payload: vec![1] }],
            revokes: vec![("g1".into(), StopReason::Disconnected)],
            dropped: 0,
        }
    }

    #[test]
    fn empty_effects_go_nowhere() {
        let (rtx, rrx) = channel();
        route(Effects::default(), &new_slot(), &rtx);
        assert!(rrx.try_recv().is_err());
    }

    #[test]
    fn with_no_room_the_revokes_still_reach_the_revoker() {
        let (rtx, rrx) = channel();
        route(revoking(), &new_slot(), &rtx);
        assert_eq!(rrx.try_recv().unwrap(), ("g1".to_string(), StopReason::LocalStop));
    }

    #[test]
    fn with_a_room_everything_goes_to_the_pump_and_the_revoker_is_left_to_its_callback() {
        let (rtx, rrx) = channel();
        let slot = new_slot();
        let (tx, mut rx) = tokio::sync::mpsc::channel::<Effects>(4);
        *slot.lock().unwrap() = Some(tx);
        route(with_packet(), &slot, &rtx);
        let got = rx.try_recv().unwrap();
        assert_eq!((got.packets.len(), got.revokes.len()), (1, 1));
        assert!(rrx.try_recv().is_err(), "the pump calls on_revoke itself; sending here too would revoke twice");
    }

    #[test]
    fn a_full_queue_drops_status_but_never_the_revoke() {
        let (rtx, rrx) = channel();
        let slot = new_slot();
        let (tx, _rx) = tokio::sync::mpsc::channel::<Effects>(1);
        tx.try_send(Effects { dropped: 1, ..Default::default() }).unwrap(); // fill it
        *slot.lock().unwrap() = Some(tx);
        route(with_packet(), &slot, &rtx);
        assert_eq!(rrx.try_recv().unwrap(), ("g1".to_string(), StopReason::Disconnected));
    }

    #[test]
    fn a_closed_queue_also_keeps_the_revoke() {
        let (rtx, rrx) = channel();
        let slot = new_slot();
        let (tx, rx) = tokio::sync::mpsc::channel::<Effects>(4);
        drop(rx);
        *slot.lock().unwrap() = Some(tx);
        route(revoking(), &slot, &rtx);
        assert_eq!(rrx.try_recv().unwrap(), ("g1".to_string(), StopReason::LocalStop));
    }

    #[test]
    fn the_revoke_callback_forwards_to_the_revoker() {
        let (rtx, rrx) = channel();
        let cb = on_revoke(rtx);
        cb("g9".into(), StopReason::CaptureChanged);
        assert_eq!(rrx.try_recv().unwrap(), ("g9".to_string(), StopReason::CaptureChanged));
    }
}
