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
use std::time::Duration;

use shiksha_companion_core::clock::{MonotonicClock, SystemClock};
use shiksha_companion_core::companion::StopReason;
use shiksha_companion_core::credentials::Credentials;
use shiksha_companion_livekit::OnRevoke;
use shiksha_companion_transport::device_api::{ApiError, DeviceApi};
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

/// Pauses before each retry of a revoke, in milliseconds: five retries, about 15.5 s in all.
///
/// Why retry at all (evidence/group-e2e.md §5): if the API is unreachable at the moment of a
/// revoke, one try leaves the grant `active` on the server until its hard expiry — input is
/// already shut by the gate and by leases, but the owner's page shows a stale "controlled"
/// state and the control slot stays taken. Why bounded: one thread sends every revoke, so a
/// long outage must not hold the ones queued behind it forever; the lease deadline and the
/// owner's Stop cover anything left after this.
pub const REVOKE_RETRY_MS: [u64; 5] = [500, 1_000, 2_000, 4_000, 8_000];

/// Why one try at a revoke did not land.
#[derive(Debug)]
pub enum Attempt {
    /// No usable access token. A retry may find a refreshed one.
    NoToken,
    Api(ApiError),
}

/// Whether trying again could change the outcome. Repeating `terminate` is safe: the server
/// treats a stop as winning, and a grant already ended answers with a 4xx, which ends the
/// retries.
fn worth_retrying(a: &Attempt) -> bool {
    match a {
        Attempt::NoToken => true,
        // Not delivered, or delivered with no answer: the server may never have heard.
        Attempt::Api(ApiError::Http(_)) => true,
        Attempt::Api(ApiError::Server { status, .. }) => *status >= 500 || *status == 408 || *status == 429,
        // A 2xx with an odd body means the revoke landed; a request we cannot build never will.
        Attempt::Api(ApiError::BadBody(_) | ApiError::Build(_)) => false,
    }
}

/// Run `attempt` until it succeeds, fails for good, or the pauses in `REVOKE_RETRY_MS` run
/// out. Returns how many retries it took.
fn send_with_retry(
    mut attempt: impl FnMut() -> Result<(), Attempt>,
    mut sleep: impl FnMut(Duration),
) -> Result<usize, Attempt> {
    let mut retries = 0;
    loop {
        match attempt() {
            Ok(()) => return Ok(retries),
            Err(e) if worth_retrying(&e) && retries < REVOKE_RETRY_MS.len() => {
                sleep(Duration::from_millis(REVOKE_RETRY_MS[retries]));
                retries += 1;
            }
            Err(e) => return Err(e),
        }
    }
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
                let result = send_with_retry(
                    || {
                        // Read the token on every try: a retry may outlive the one we had.
                        let access = creds.lock().ok().and_then(|c| c.access(clock.now()).map(str::to_owned));
                        let Some(access) = access else {
                            return Err(Attempt::NoToken);
                        };
                        // `terminate` wants a version; the server says a stale one still revokes
                        // ("stop wins"), so a failed read is 0, not a reason to skip the revoke.
                        let version = api.get_grant(&access, &grant_id).map(|g| g.version).unwrap_or(0);
                        api.terminate(&access, &grant_id, server_reason(reason), version).map(|_| ()).map_err(Attempt::Api)
                    },
                    thread::sleep,
                );
                match result {
                    Ok(0) => {}
                    Ok(n) => eprintln!("revoke of a grant reached the server after {n} retries"),
                    Err(Attempt::NoToken) => eprintln!("revoke of a grant not sent: no usable access token"),
                    Err(Attempt::Api(e)) => eprintln!("revoke of a grant failed: {e:?}"),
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

    // ── the revoker's bounded retry ──

    use shiksha_companion_transport::http::HttpError;

    fn server(status: u16) -> Attempt {
        Attempt::Api(ApiError::Server { status, code: "x".into(), detail: String::new(), retry_after_s: None })
    }

    /// Plays `script` in order, recording the pauses.
    fn play(script: Vec<Result<(), Attempt>>) -> (Result<usize, Attempt>, usize, Vec<u64>) {
        let mut script = script.into_iter();
        let mut tries = 0;
        let mut slept = Vec::new();
        let r = send_with_retry(
            || {
                tries += 1;
                script.next().expect("tried more often than the script allows")
            },
            |d| slept.push(d.as_millis() as u64),
        );
        (r, tries, slept)
    }

    #[test]
    fn a_revoke_that_lands_first_time_is_sent_once_with_no_pause() {
        let (r, tries, slept) = play(vec![Ok(())]);
        assert_eq!((r.unwrap(), tries), (0, 1));
        assert!(slept.is_empty());
    }

    #[test]
    fn an_unreachable_server_is_retried_until_it_answers() {
        let (r, tries, slept) = play(vec![
            Err(Attempt::Api(ApiError::Http(HttpError::NotSent("refused".into())))),
            Err(Attempt::Api(ApiError::Http(HttpError::Ambiguous("reset".into())))),
            Err(server(503)),
            Err(Attempt::NoToken),
            Ok(()),
        ]);
        assert_eq!((r.unwrap(), tries), (4, 5));
        assert_eq!(slept, vec![500, 1_000, 2_000, 4_000]);
    }

    #[test]
    fn the_retries_are_bounded() {
        let down = || Err(Attempt::Api(ApiError::Http(HttpError::NotSent("refused".into()))));
        let (r, tries, slept) = play((0..6).map(|_| down()).collect());
        assert!(matches!(r, Err(Attempt::Api(ApiError::Http(_)))));
        assert_eq!(tries, REVOKE_RETRY_MS.len() + 1);
        assert_eq!(slept, REVOKE_RETRY_MS.to_vec());
        assert!(slept.iter().sum::<u64>() <= 20_000, "one thread sends every revoke; do not hold the queue");
    }

    #[test]
    fn a_definite_answer_is_not_retried() {
        for status in [400u16, 401, 403, 404, 409, 410] {
            let (r, tries, slept) = play(vec![Err(server(status))]);
            assert!(r.is_err() && tries == 1 && slept.is_empty(), "status {status}");
        }
        for e in [Attempt::Api(ApiError::BadBody("x")), Attempt::Api(ApiError::Build("x".into()))] {
            let (r, tries, _) = play(vec![Err(e)]);
            assert!(r.is_err() && tries == 1);
        }
    }

    #[test]
    fn throttling_and_server_errors_are_retried() {
        for status in [408u16, 429, 500, 502, 504] {
            let (r, tries, _) = play(vec![Err(server(status)), Ok(())]);
            assert_eq!((r.unwrap(), tries), (1, 2), "status {status}");
        }
    }

    #[test]
    fn the_revoke_callback_forwards_to_the_revoker() {
        let (rtx, rrx) = channel();
        let cb = on_revoke(rtx);
        cb("g9".into(), StopReason::CaptureChanged);
        assert_eq!(rrx.try_recv().unwrap(), ("g9".to_string(), StopReason::CaptureChanged));
    }
}
