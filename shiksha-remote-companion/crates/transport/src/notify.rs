//! The device notification channel: protocol rules, with no sockets.
//!
//! Per `realtime-event-contracts.md` § Backend notification envelope: after a
//! single-use ticket the server sends `{v:1,event_id,type,resource_id,version}` and the
//! client **refetches the authoritative resource over REST**. An event is a nudge, never
//! authority: nothing here can open the gate, and nothing here carries a token, a grant
//! or an input. The inbound vocabulary is exactly two frames (`authenticate`, `ping`).
//!
//! Rules enforced here, each with a test:
//! * a frame over 8 KiB is refused;
//! * an event before `authenticated` is refused (nothing is trusted before the ack);
//! * a duplicate `event_id` is ignored, and so is a version that does not increase for
//!   the same resource ("events may duplicate or arrive out of order");
//! * unknown frame types are ignored, not errors ("later additions stay backward
//!   compatible");
//! * an unanswered ping, or no `authenticated` in time, reports the channel lost.

use std::collections::{HashMap, VecDeque};

use serde_json::{json, Value};
use shiksha_companion_core::clock::Mono;

pub const MAX_INBOUND_FRAME: usize = 8 * 1024;
const SEEN_EVENTS: usize = 256;

#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub struct Timing {
    pub ping_every_ms: u64,
    /// How long a ping may go unanswered before the channel is called lost.
    pub pong_deadline_ms: u64,
    /// How long to wait for `authenticated` after sending the ticket.
    pub auth_deadline_ms: u64,
}

impl Default for Timing {
    fn default() -> Self {
        Self { ping_every_ms: 20_000, pong_deadline_ms: 10_000, auth_deadline_ms: 10_000 }
    }
}

#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
pub enum Resource {
    Grant,
    Device,
    HostBinding,
    Transfer,
    Session,
}

/// "Something changed; refetch it." Not authority.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Change {
    pub resource: Resource,
    pub id: String,
    pub version: u64,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Incoming {
    Authenticated { binding_id: String },
    Pong,
    Change(Change),
    /// Unknown type, duplicate, or stale version. Deliberately not an error.
    Ignored,
}

#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub enum FrameError {
    TooLarge,
    NotJson,
    BadEnvelope(&'static str),
    /// An event arrived before the server acknowledged our ticket.
    BeforeAuthenticated,
}

#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub enum Tick {
    Nothing,
    SendPing,
    /// Authentication or a pong did not arrive in time. Reconnect with a **new** ticket.
    Lost,
}

pub struct Channel {
    timing: Timing,
    started: Mono,
    authenticated: bool,
    last_ping: Option<Mono>,
    awaiting_pong_since: Option<Mono>,
    versions: HashMap<(Resource, String), u64>,
    seen: VecDeque<String>,
}

/// The first and only frame that carries the ticket. 🔴 Never log the result.
pub fn authenticate_frame(ticket: &str) -> String {
    json!({"v": 1, "type": "authenticate", "ticket": ticket}).to_string()
}

pub fn ping_frame() -> String {
    json!({"v": 1, "type": "ping"}).to_string()
}

fn resource_of(ty: &str) -> Option<Resource> {
    Some(match ty {
        "grant.changed" => Resource::Grant,
        "device.changed" => Resource::Device,
        "host_binding.changed" => Resource::HostBinding,
        "transfer.changed" => Resource::Transfer,
        "session.ended" => Resource::Session,
        _ => return None,
    })
}

impl Channel {
    /// `now` is when the ticket frame is sent.
    pub fn new(timing: Timing, now: Mono) -> Self {
        Self {
            timing,
            started: now,
            authenticated: false,
            last_ping: None,
            awaiting_pong_since: None,
            versions: HashMap::new(),
            seen: VecDeque::new(),
        }
    }

    pub fn is_authenticated(&self) -> bool {
        self.authenticated
    }

    pub fn on_text(&mut self, now: Mono, text: &str) -> Result<Incoming, FrameError> {
        if text.len() > MAX_INBOUND_FRAME {
            return Err(FrameError::TooLarge);
        }
        let v: Value = serde_json::from_str(text).map_err(|_| FrameError::NotJson)?;
        let obj = v.as_object().ok_or(FrameError::BadEnvelope("not_an_object"))?;
        if obj.get("v").and_then(Value::as_u64) != Some(1) {
            return Err(FrameError::BadEnvelope("version"));
        }
        let ty = obj.get("type").and_then(Value::as_str).ok_or(FrameError::BadEnvelope("type"))?;

        match ty {
            "authenticated" => {
                let binding_id = obj
                    .get("binding_id")
                    .and_then(Value::as_str)
                    .ok_or(FrameError::BadEnvelope("binding_id"))?
                    .to_owned();
                self.authenticated = true;
                Ok(Incoming::Authenticated { binding_id })
            }
            "pong" => {
                self.awaiting_pong_since = None;
                let _ = now;
                Ok(Incoming::Pong)
            }
            other => {
                let Some(resource) = resource_of(other) else { return Ok(Incoming::Ignored) };
                if !self.authenticated {
                    return Err(FrameError::BeforeAuthenticated);
                }
                let event_id = obj
                    .get("event_id")
                    .and_then(Value::as_str)
                    .ok_or(FrameError::BadEnvelope("event_id"))?;
                let id = obj
                    .get("resource_id")
                    .and_then(Value::as_str)
                    .ok_or(FrameError::BadEnvelope("resource_id"))?
                    .to_owned();
                let version = obj.get("version").and_then(Value::as_u64).ok_or(FrameError::BadEnvelope("version"))?;

                if self.seen.iter().any(|e| e == event_id) {
                    return Ok(Incoming::Ignored);
                }
                self.seen.push_back(event_id.to_owned());
                if self.seen.len() > SEEN_EVENTS {
                    self.seen.pop_front();
                }
                // Only a strictly newer version is news; the refetch gets the truth anyway.
                let key = (resource, id.clone());
                if self.versions.get(&key).is_some_and(|&last| version <= last) {
                    return Ok(Incoming::Ignored);
                }
                self.versions.insert(key, version);
                Ok(Incoming::Change(Change { resource, id, version }))
            }
        }
    }

    pub fn tick(&mut self, now: Mono) -> Tick {
        if !self.authenticated {
            return if now.since(self.started) > self.timing.auth_deadline_ms { Tick::Lost } else { Tick::Nothing };
        }
        if let Some(t) = self.awaiting_pong_since {
            return if now.since(t) > self.timing.pong_deadline_ms { Tick::Lost } else { Tick::Nothing };
        }
        let due = match self.last_ping {
            Some(t) => now.since(t) >= self.timing.ping_every_ms,
            None => now.since(self.started) >= self.timing.ping_every_ms,
        };
        if due {
            self.last_ping = Some(now);
            self.awaiting_pong_since = Some(now);
            Tick::SendPing
        } else {
            Tick::Nothing
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ch() -> Channel {
        Channel::new(Timing::default(), Mono(0))
    }

    fn authed() -> Channel {
        let mut c = ch();
        c.on_text(Mono(1), r#"{"v":1,"type":"authenticated","binding_id":"b","expires_in":600}"#).unwrap();
        c
    }

    fn ev(id: &str, ty: &str, rid: &str, ver: u64) -> String {
        json!({"v": 1, "event_id": id, "type": ty, "resource_id": rid, "version": ver}).to_string()
    }

    #[test]
    fn the_ticket_frame_is_exactly_the_contracts_authenticate_frame() {
        let v: Value = serde_json::from_str(&authenticate_frame("T")).unwrap();
        assert_eq!(v, json!({"v": 1, "type": "authenticate", "ticket": "T"}));
        let p: Value = serde_json::from_str(&ping_frame()).unwrap();
        assert_eq!(p, json!({"v": 1, "type": "ping"}));
    }

    #[test]
    fn an_event_before_the_ack_is_refused_not_trusted() {
        let mut c = ch();
        assert_eq!(c.on_text(Mono(1), &ev("e1", "grant.changed", "g", 1)), Err(FrameError::BeforeAuthenticated));
    }

    #[test]
    fn a_grant_change_after_the_ack_is_reported_with_its_id_and_version() {
        let mut c = authed();
        assert_eq!(
            c.on_text(Mono(2), &ev("e1", "grant.changed", "g1", 3)),
            Ok(Incoming::Change(Change { resource: Resource::Grant, id: "g1".into(), version: 3 }))
        );
    }

    #[test]
    fn every_documented_type_maps_to_its_resource() {
        let mut c = authed();
        for (i, (ty, r)) in [
            ("grant.changed", Resource::Grant),
            ("device.changed", Resource::Device),
            ("host_binding.changed", Resource::HostBinding),
            ("transfer.changed", Resource::Transfer),
            ("session.ended", Resource::Session),
        ]
        .into_iter()
        .enumerate()
        {
            let got = c.on_text(Mono(2), &ev(&format!("e{i}"), ty, "x", 1)).unwrap();
            assert_eq!(got, Incoming::Change(Change { resource: r, id: "x".into(), version: 1 }), "{ty}");
        }
    }

    #[test]
    fn a_duplicate_event_id_is_ignored() {
        let mut c = authed();
        c.on_text(Mono(2), &ev("e1", "grant.changed", "g", 1)).unwrap();
        assert_eq!(c.on_text(Mono(3), &ev("e1", "grant.changed", "g", 9)), Ok(Incoming::Ignored));
    }

    #[test]
    fn a_stale_or_equal_version_for_the_same_resource_is_ignored_but_other_resources_are_independent() {
        let mut c = authed();
        c.on_text(Mono(2), &ev("e1", "grant.changed", "g", 5)).unwrap();
        assert_eq!(c.on_text(Mono(3), &ev("e2", "grant.changed", "g", 4)), Ok(Incoming::Ignored));
        assert_eq!(c.on_text(Mono(3), &ev("e3", "grant.changed", "g", 5)), Ok(Incoming::Ignored));
        assert!(matches!(c.on_text(Mono(3), &ev("e4", "grant.changed", "g", 6)), Ok(Incoming::Change(_))));
        assert!(matches!(c.on_text(Mono(3), &ev("e5", "grant.changed", "other", 1)), Ok(Incoming::Change(_))));
        assert!(matches!(c.on_text(Mono(3), &ev("e6", "device.changed", "g", 1)), Ok(Incoming::Change(_))), "same id, other resource kind");
    }

    #[test]
    fn unknown_frame_types_are_ignored_not_errors() {
        let mut c = authed();
        assert_eq!(c.on_text(Mono(2), r#"{"v":1,"type":"something.new","x":1}"#), Ok(Incoming::Ignored));
    }

    #[test]
    fn malformed_frames_are_errors() {
        let mut c = authed();
        assert_eq!(c.on_text(Mono(2), "not json"), Err(FrameError::NotJson));
        assert_eq!(c.on_text(Mono(2), "[1]"), Err(FrameError::BadEnvelope("not_an_object")));
        assert_eq!(c.on_text(Mono(2), r#"{"v":2,"type":"pong"}"#), Err(FrameError::BadEnvelope("version")));
        assert_eq!(c.on_text(Mono(2), r#"{"v":1}"#), Err(FrameError::BadEnvelope("type")));
        assert_eq!(c.on_text(Mono(2), r#"{"v":1,"type":"grant.changed","resource_id":"g","version":1}"#), Err(FrameError::BadEnvelope("event_id")));
        assert_eq!(c.on_text(Mono(2), r#"{"v":1,"type":"grant.changed","event_id":"e","version":1}"#), Err(FrameError::BadEnvelope("resource_id")));
        assert_eq!(c.on_text(Mono(2), r#"{"v":1,"type":"grant.changed","event_id":"e","resource_id":"g","version":"1"}"#), Err(FrameError::BadEnvelope("version")));
    }

    #[test]
    fn a_frame_over_the_ceiling_is_refused() {
        let mut c = authed();
        let big = format!(r#"{{"v":1,"type":"pong","pad":"{}"}}"#, "x".repeat(MAX_INBOUND_FRAME));
        assert_eq!(c.on_text(Mono(2), &big), Err(FrameError::TooLarge));
    }

    #[test]
    fn the_event_memory_is_bounded() {
        let mut c = authed();
        for i in 0..(SEEN_EVENTS as u64 + 50) {
            c.on_text(Mono(2), &ev(&format!("e{i}"), "grant.changed", &format!("g{i}"), 1)).unwrap();
        }
        assert!(c.seen.len() <= SEEN_EVENTS);
    }

    // ── timing ──

    #[test]
    fn no_ack_in_time_is_lost() {
        let mut c = ch();
        assert_eq!(c.tick(Mono(5_000)), Tick::Nothing);
        assert_eq!(c.tick(Mono(10_001)), Tick::Lost);
        // An ack in time prevents it.
        let mut c = ch();
        c.on_text(Mono(1_000), r#"{"v":1,"type":"authenticated","binding_id":"b"}"#).unwrap();
        assert_ne!(c.tick(Mono(10_001)), Tick::Lost);
    }

    #[test]
    fn a_ping_goes_out_on_schedule_and_an_answered_one_repeats() {
        let mut c = authed();
        assert_eq!(c.tick(Mono(19_999)), Tick::Nothing);
        assert_eq!(c.tick(Mono(20_000)), Tick::SendPing);
        assert_eq!(c.tick(Mono(20_100)), Tick::Nothing, "one outstanding at a time");
        c.on_text(Mono(20_200), r#"{"v":1,"type":"pong","server_time":"t"}"#).unwrap();
        assert_eq!(c.tick(Mono(39_999)), Tick::Nothing);
        assert_eq!(c.tick(Mono(40_000)), Tick::SendPing);
    }

    #[test]
    fn an_unanswered_ping_is_lost_after_the_deadline() {
        let mut c = authed();
        assert_eq!(c.tick(Mono(20_000)), Tick::SendPing);
        assert_eq!(c.tick(Mono(30_000)), Tick::Nothing);
        assert_eq!(c.tick(Mono(30_001)), Tick::Lost);
    }
}
