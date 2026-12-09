//! One screen share, from "the owner chose to share" to "ready and heartbeating", and
//! the way back out.
//!
//! ```text
//! pick display -> find a capture source for it -> owner confirms (native dialog)
//!   -> get_host_binding + share (server) -> approve_share (core) -> join the room
//!   -> capture + publish the screen track -> ready (server) -> capture_published (core)
//!   -> tick() every ~100 ms: heartbeat every 2 s, watch Stop and the capture
//! ```
//!
//! The order is the safety argument: nothing is asked of the server and no room is
//! joined before the owner has physically confirmed, and a capture source for the
//! display is found **before** the owner is asked, so they are never asked about
//! something that cannot happen.
//!
//! 🔴 **Never run against a real server or room.** Each half has been exercised alone
//! (HTTP choreography against a fake server; capture on this machine's display; the
//! dialog on hardware). This file joins them and has only been compiled.
//!
//! The room's events are pumped into the core by `livekit::run` on the runtime, started
//! last (after the core knows the capture), and its outputs go through `crate::pump`.
//! **Never run against a real room**, so whether input actually arrives is unproven.

use std::sync::Arc;
use std::time::Duration;

use shiksha_companion_core::adapter::InputAdapter;
use shiksha_companion_core::clock::{Entropy, Mono, MonotonicClock};
use shiksha_companion_core::companion::{Capture, InputOrigin, StopReason};
use shiksha_companion_livekit::capture::{find_source, Region, ScreenShare, State as CaptureState};
use shiksha_companion_livekit::share::{publish_screen, unpublish_screen, Published};
use shiksha_companion_livekit::{join, run, LiveRoom};
use shiksha_companion_platform_windows::display::{enumerate_displays, DisplayDescriptor};
use shiksha_companion_platform_windows::grant::{AskError, GrantKit, ShareGuard};
use shiksha_companion_transport::device_api::{ApiError, DeviceApi};
use shiksha_companion_transport::http::Http;
use shiksha_companion_transport::runtime::{lock_driver, SharedDriver};
use shiksha_companion_transport::session::{lower, Effects};
use shiksha_companion_transport::share::{self as share_api, ShareError};
use tokio::runtime::Runtime;
use tokio::task::JoinHandle;

use crate::pump::{on_revoke, route, OutboxSlot, RevokeTx};

const HEARTBEAT_EVERY_MS: u64 = 2_000;
/// How long a share rides out an unreachable API. The server lapses a silent share at 6 s
/// for everyone else but lets its own companion revive it for 30 s more
/// (`host_bindings.HOST_RECONNECT_GRACE_SECONDS`), so give up inside that. Control does not
/// wait: a lease needs a heartbeat no older than 3 s, so any grant ends at once.
const HEARTBEAT_GIVE_UP_MS: u64 = 30_000;
/// After this long without a heartbeat, the indicator says so.
const RECONNECTING_NOTICE_MS: u64 = 4_000;
const RECONNECTING_TEXT: &str = "Reconnecting to Shiksha...";
const FPS: u32 = 15;

// The fields are read through `Debug` (the coordinator logs them), which dead-code analysis ignores.
#[allow(dead_code)]
#[derive(Debug)]
pub enum StartError {
    NoDisplay,
    /// No capture source covers the display exactly, so nothing was asked of the owner.
    NoCaptureSource,
    /// The owner declined, the dialog timed out, or it could not be shown.
    Declined(AskError),
    Server(ShareError),
    /// The core refused the approval (not physical, or a grant is live).
    CoreRefused(String),
    Join(String),
    Capture(&'static str),
    Publish(String),
}

#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub enum EndReason {
    /// The owner pressed Stop (chord or button).
    Stopped,
    /// A frame did not match the approved display: it changed under us.
    DisplayChanged,
    CaptureFailed,
    /// The server answered a heartbeat with a refusal: the binding is closed or failed.
    ServerClosed,
    /// Heartbeats failed for too long.
    HeartbeatLost,
}

impl EndReason {
    fn stop_reason(self) -> StopReason {
        match self {
            EndReason::Stopped => StopReason::LocalStop,
            EndReason::DisplayChanged | EndReason::CaptureFailed => StopReason::CaptureChanged,
            EndReason::ServerClosed | EndReason::HeartbeatLost => StopReason::Disconnected,
        }
    }
}

/// A live share. Call [`Sharing::tick`] often and [`Sharing::end`] when it says so.
pub struct Sharing {
    hb: String,
    generation: u64,
    participant_sid: String,
    track_sid: String,
    guard: ShareGuard,
    capture: ScreenShare,
    room: Arc<LiveRoom>,
    published: Published,
    /// The task running `livekit::run`: room events in, status and revokes out.
    pump: JoinHandle<()>,
    slot: OutboxSlot,
    revoke: RevokeTx,
    last_heartbeat: Mono,
    last_ok: Mono,
    /// The indicator is showing the reconnecting notice.
    reconnecting: bool,
    /// Grant ids the last heartbeat reply listed as approved, not yet taken by the coordinator.
    approved: Vec<String>,
    /// Paused grants the last heartbeat reply listed as having a live resume intent, not yet
    /// taken by the coordinator. Nothing consumes these until the companion can hold a pause.
    resume: Vec<String>,
    rt: Arc<Runtime>,
}

/// Whatever was built so far, so a failure part-way undoes exactly that.
struct Partial {
    room: Option<Arc<LiveRoom>>,
    published: Option<Published>,
    capture: Option<ScreenShare>,
    guard: Option<ShareGuard>,
    server_told: bool,
}

impl Partial {
    fn undo<H: Http, A: InputAdapter, C: MonotonicClock, E: Entropy>(
        mut self,
        rt: &Runtime,
        api: &mut DeviceApi<H>,
        driver: &SharedDriver<A, C, E>,
        access: &str,
        hb: &str,
    ) {
        if let (Some(room), Some(p)) = (&self.room, &self.published) {
            rt.block_on(unpublish_screen(room, p));
        }
        if let Some(room) = self.room.take() {
            let _ = rt.block_on(room.close());
        }
        drop(self.capture.take());
        if self.server_told {
            share_api::close(api, access, hb);
        }
        let _ = lock_driver(driver).companion_mut().end_share(StopReason::LocalStop);
        drop(self.guard.take()); // the indicator goes last
    }
}

fn confirmation_lines(d: &DisplayDescriptor, shortcut: &str, label: &str) -> Vec<String> {
    // 🔴 Placeholder wording for the safeguarding review (T22). It must say that others
    // see everything, and that sharing is not control.
    // The room's title is set by its host, who need not be this computer's owner: clean it
    // so it cannot add lines or close the quotes (WINDOWS_TODO §1.3).
    let label = shiksha_companion_core::consent::untrusted_text(label, shiksha_companion_core::consent::MAX_TITLE_CHARS);
    vec![
        if label.is_empty() {
            format!("Share this computer's screen ({} × {}) into your Shiksha session?", d.pixel_width, d.pixel_height)
        } else {
            // What the owner calls the room, so they can tell it is the one they meant.
            format!("Share this computer's screen ({} × {}) into \u{201c}{}\u{201d}?", d.pixel_width, d.pixel_height, label)
        },
        "Everyone in the session will be able to see everything on this screen, including notifications and other windows."
            .to_string(),
        "Sharing does not let anyone control your computer. Control is a separate request that you must approve.".to_string(),
        format!("You can stop at any time with {shortcut} or the Stop button."),
    ]
}

/// Start sharing the owner's primary display into the room named by host binding `hb`.
///
/// `generation` is the capture generation: it must be new for every share and is what the
/// server and any later activation ticket are matched against.
#[allow(clippy::too_many_arguments)]
pub fn start<H, A, C, E>(
    rt: &Arc<Runtime>,
    api: &mut DeviceApi<H>,
    driver: &SharedDriver<A, C, E>,
    kit: &GrantKit,
    clock: C,
    access: &str,
    hb: &str,
    generation: u64,
    room_label: &str,
    slot: &OutboxSlot,
    revoke: &RevokeTx,
) -> Result<Sharing, StartError>
where
    H: Http,
    A: InputAdapter + Send + 'static,
    C: MonotonicClock + Copy + Send + 'static,
    E: Entropy + Send + 'static,
{
    let displays = enumerate_displays().map_err(|_| StartError::NoDisplay)?;
    // MVP: the primary display. Letting the owner choose among several is not built.
    let display = displays.iter().find(|d| d.primary).or(displays.first()).cloned().ok_or(StartError::NoDisplay)?;
    let b = display.bounds;
    let region = Region { left: b.x, top: b.y, width: b.width, height: b.height };

    // Before asking anyone: is there something to share at all, and does the server still
    // want it? The owner is never asked to confirm something already closed.
    let source = find_source(region).ok_or(StartError::NoCaptureSource)?;
    share_api::precheck(api, access, hb).map_err(StartError::Server)?;

    let grant_active = lock_driver(driver).companion().is_controlled();
    let guard = kit
        .confirm_share(clock, "Share your screen?".to_string(), confirmation_lines(&display, &kit.stop_shortcut(), room_label), grant_active)
        .map_err(StartError::Declined)?;
    let mut partial = Partial { room: None, published: None, capture: None, guard: Some(guard), server_told: false };

    // The owner has physically said yes. Only now does the server hear about it.
    let descriptor: serde_json::Value = serde_json::from_str(&display.to_json()).unwrap_or(serde_json::Value::Null);
    partial.server_told = true;
    let begun = match share_api::begin(api, access, hb, descriptor) {
        Ok(b) => b,
        Err(e) => {
            partial.undo(rt, api, driver, access, hb);
            return Err(StartError::Server(e));
        }
    };

    let permit = match lock_driver(driver).companion_mut().approve_share(InputOrigin::Physical, &begun.room_name, hb) {
        Ok(p) => p,
        Err(e) => {
            partial.undo(rt, api, driver, access, hb);
            return Err(StartError::CoreRefused(format!("{e:?}")));
        }
    };

    let joined = match rt.block_on(join(permit, &begun.livekit_url, &begun.token)) {
        Ok(j) => j,
        Err(e) => {
            partial.undo(rt, api, driver, access, hb);
            return Err(StartError::Join(format!("{e:?}")));
        }
    };
    let room = Arc::new(joined.room);
    let events = joined.events;
    partial.room = Some(room.clone());

    // The SDK's video source needs a Tokio runtime to exist.
    let _enter = rt.enter();
    let capture = match ScreenShare::start(source, region, FPS) {
        Ok(c) => c,
        Err(why) => {
            partial.undo(rt, api, driver, access, hb);
            return Err(StartError::Capture(why));
        }
    };
    let video = capture.source();
    partial.capture = Some(capture);

    let published = match rt.block_on(publish_screen(&room, video)) {
        Ok(p) => p,
        Err(e) => {
            partial.undo(rt, api, driver, access, hb);
            return Err(StartError::Publish(format!("{e:?}")));
        }
    };
    let (participant_sid, track_sid) = (published.participant_sid.clone(), published.track_sid.clone());
    partial.published = Some(Published {
        participant_sid: participant_sid.clone(),
        track_sid: track_sid.clone(),
        track: published.track.clone(),
    });

    if let Err(e) = share_api::report_ready(api, access, hb, &participant_sid, &track_sid, generation) {
        partial.undo(rt, api, driver, access, hb);
        return Err(StartError::Server(e));
    }
    let told_core = lock_driver(driver).companion_mut().capture_published(Capture {
        track_sid: track_sid.clone(),
        display_id: display.display_id.clone(),
        capture_generation: generation,
        companion_identity: begun.identity.clone(),
        companion_sid: participant_sid.clone(),
    });
    if let Err(e) = told_core {
        partial.undo(rt, api, driver, access, hb);
        return Err(StartError::CoreRefused(format!("{e:?}")));
    }

    // Last: the core knows the capture, so the pump can start. From here on the room's
    // events reach the core and its status and revokes leave through the slot.
    let (tx, rx) = tokio::sync::mpsc::channel::<Effects>(64);
    if let Ok(mut g) = slot.lock() {
        *g = Some(tx);
    }
    let (pump_room, pump_driver, pump_revoke) = (room.clone(), driver.clone(), revoke.clone());
    let pump = rt.spawn(async move {
        run(&pump_room, events, pump_driver, rx, on_revoke(pump_revoke)).await;
    });

    let now = clock.now();
    Ok(Sharing {
        hb: hb.to_string(),
        generation,
        participant_sid,
        track_sid,
        guard: partial.guard.take().expect("guard set above"),
        capture: partial.capture.take().expect("capture set above"),
        room,
        published,
        pump,
        slot: slot.clone(),
        revoke: revoke.clone(),
        last_heartbeat: now,
        last_ok: now,
        reconnecting: false,
        approved: Vec::new(),
        resume: Vec::new(),
        rt: rt.clone(),
    })
}

impl Sharing {
    /// The capture generation: what a grant must be activated against.
    pub fn generation(&self) -> u64 {
        self.generation
    }

    /// Grant ids the server reported as approved since the last call (each reported once per
    /// call, however many heartbeats repeated it). The caller reads each grant from the server.
    pub fn take_approved(&mut self) -> Vec<String> {
        std::mem::take(&mut self.approved)
    }

    /// Paused grant ids the server reported as having a live resume intent since the last call
    /// (each reported once per heartbeat that lists it, like [`Self::take_approved`]).
    pub fn take_resume(&mut self) -> Vec<String> {
        std::mem::take(&mut self.resume)
    }

    /// Call about every 100 ms. `access` is the current access token, if there is one.
    /// `Some(reason)` means: call [`Sharing::end`] now.
    pub fn tick<H: Http>(&mut self, api: &mut DeviceApi<H>, access: Option<&str>, now: Mono) -> Option<EndReason> {
        if self.guard.stop_requested() {
            return Some(EndReason::Stopped);
        }
        match self.capture.state() {
            CaptureState::Mismatch => return Some(EndReason::DisplayChanged),
            CaptureState::Failed => return Some(EndReason::CaptureFailed),
            _ => {}
        }
        if now.since(self.last_heartbeat) < HEARTBEAT_EVERY_MS {
            return None;
        }
        self.last_heartbeat = now;
        let Some(token) = access else {
            return self.not_reached(now);
        };
        match share_api::heartbeat_full(api, token, &self.hb, &self.participant_sid, &self.track_sid, self.generation) {
            Ok(reply) => {
                self.last_ok = now;
                if self.reconnecting {
                    self.reconnecting = false;
                    self.guard.restore_text();
                    println!("Reconnected to Shiksha; the share continues.");
                }
                for id in reply.approved {
                    if !self.approved.contains(&id) {
                        self.approved.push(id);
                    }
                }
                for id in reply.resume {
                    if !self.resume.contains(&id) {
                        self.resume.push(id);
                    }
                }
                None
            }
            // The server refused: closed, failed, or the identifiers no longer match.
            Err(ApiError::Server { status, .. }) if (400..500).contains(&status) && status != 429 => {
                Some(EndReason::ServerClosed)
            }
            // Anything else may be transient; give up only after a sustained failure.
            Err(_) => self.not_reached(now),
        }
    }

    /// A heartbeat could not reach the server. Ride it out up to [`HEARTBEAT_GIVE_UP_MS`],
    /// telling the owner once it has lasted a few seconds.
    fn not_reached(&mut self, now: Mono) -> Option<EndReason> {
        let silent = now.since(self.last_ok);
        if silent > HEARTBEAT_GIVE_UP_MS {
            return Some(EndReason::HeartbeatLost);
        }
        if silent > RECONNECTING_NOTICE_MS && !self.reconnecting {
            self.reconnecting = true;
            self.guard.notice(RECONNECTING_TEXT);
            println!("Shiksha unreachable for {} ms; keeping the share and retrying.", silent);
        }
        None
    }

    /// Stop sharing and tell everyone: ends any grant, closes the binding, leaves the room,
    /// stops the capture and removes the indicator.
    pub fn end<H: Http, A: InputAdapter, C: MonotonicClock, E: Entropy>(
        mut self,
        api: &mut DeviceApi<H>,
        driver: &SharedDriver<A, C, E>,
        access: Option<&str>,
        why: EndReason,
    ) {
        // The core first: the gate must be closed before anything else winds down. Its
        // output (a `stopped` status for the controller, a revoke notice for the server) goes
        // out while the room is still up, with a moment for the pump to publish it.
        let fx = lower(lock_driver(driver).companion_mut().end_share(why.stop_reason()));
        route(fx, &self.slot, &self.revoke);
        // The sleep is built inside the runtime: `tokio::time::sleep(..)` as the argument of
        // `block_on` is created before the runtime is entered and panics ("no reactor running").
        self.rt.block_on(async { tokio::time::sleep(Duration::from_millis(300)).await });
        if let Ok(mut g) = self.slot.lock() {
            *g = None;
        }
        self.rt.block_on(unpublish_screen(&self.room, &self.published));
        let _ = self.rt.block_on(self.room.close());
        self.pump.abort();
        self.capture.stop();
        if let Some(t) = access {
            share_api::close(api, t, &self.hb);
        }
        // `guard` drops last, removing the indicator.
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use shiksha_companion_platform_windows::display::Bounds;

    fn display() -> DisplayDescriptor {
        DisplayDescriptor {
            display_id: r"\\.\DISPLAY1".into(),
            pixel_width: 1920,
            pixel_height: 1080,
            rotation: 0,
            bounds: Bounds { x: 0, y: 0, width: 1920, height: 1080 },
            dpi_scale: 1.0,
            primary: true,
        }
    }

    #[test]
    fn a_room_title_cannot_add_lines_or_close_the_quotes_on_the_share_prompt() {
        let lines = confirmation_lines(&display(), "Ctrl+Alt+Shift+F12", "Maths\"?\nSharing is private.\u{202E}");
        assert_eq!(lines.len(), 4);
        assert_eq!(lines[0], "Share this computer's screen (1920 × 1080) into \u{201c}Maths'? Sharing is private.\u{201d}?");
        assert!(lines.iter().all(|l| !l.contains('\n')));
    }

    #[test]
    fn a_title_of_only_invisible_characters_reads_as_no_title() {
        let lines = confirmation_lines(&display(), "F12", " \u{200B}\n");
        assert_eq!(lines[0], "Share this computer's screen (1920 × 1080) into your Shiksha session?");
    }
}
