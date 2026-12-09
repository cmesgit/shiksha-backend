//! The HTTP half of sharing a screen, in the order the contract requires.
//!
//! `get_host_binding` -> (owner confirms locally; not here) -> `share` -> join and publish
//! (LiveKit; not here) -> `ready` -> `heartbeat` every 2 s -> `DELETE`.
//!
//! This module decides nothing about consent and touches no window or socket. It exists
//! so the choreography can be tested against a fake server, and so the two sides of the
//! seam (what the server was told, what the companion believes) cannot drift.
//!
//! 🔴 The join token is a credential: hold it in memory, never log it. `Debug` hides it.

use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use serde_json::Value;

use crate::device_api::{ApiError, DeviceApi};
use crate::http::Http;

use shiksha_companion_core::companion::StopReason;

/// The reason strings `POST grants/{id}/terminate/` accepts
/// (`sessions_app/collaboration/grants.py::TERMINATE_REASONS`).
pub const TERMINATE_REASONS: [&str; 7] =
    ["user_stop", "completed", "local_stop", "disconnected", "capture_lost", "protocol_error", "session_ended"];

/// Map the core's own stop reason to one the server will accept.
///
/// 🔴 `StopReason::code()` is NOT usable here: it yields `stale_lease`, `heartbeat_timeout`
/// and the like, which the server rejects. The reason is metadata (stop wins either
/// way), but a rejected request is a revoke that did not land. The match is exhaustive on
/// purpose: a new `StopReason` will not compile until it is classified.
pub fn server_reason(r: StopReason) -> &'static str {
    match r {
        // The owner paused from the browser. There is no resume, so this is an owner stop,
        // not a lost link: `user_stop` lands in `revoked`, where `disconnected` would say
        // `failed` and tell the owner's page something broke.
        StopReason::OwnerPaused => "user_stop",
        // The server already ended it as a person's stop; say the same.
        StopReason::UserStopped => "user_stop",
        // The owner, or this machine, ended it.
        StopReason::LocalStop
        | StopReason::LocalActivity
        | StopReason::EmergencyStopLost
        | StopReason::SessionLocked
        | StopReason::AccountChanged
        // A condition on this machine (an administrator window in front), not the
        // controller's fault: it ends here, like the owner's own stop.
        | StopReason::ElevatedWindow => "local_stop",
        // Authority or the link lapsed.
        StopReason::StaleLease
        | StopReason::ActivationExpired
        | StopReason::HeartbeatTimeout
        | StopReason::Disconnected
        | StopReason::SidChanged
        | StopReason::ServerInactive => "disconnected",
        StopReason::CaptureChanged => "capture_lost",
        // The controller or the pipeline broke the contract.
        StopReason::SequenceGap
        | StopReason::QueueOverflow
        | StopReason::RateExceeded
        | StopReason::ControllerReset
        | StopReason::UnsupportedKey
        | StopReason::StaleInput
        | StopReason::AdapterFailure
        | StopReason::ProtocolViolation => "protocol_error",
    }
}

/// The identity the server assigns this companion in the room.
pub fn expected_identity(host_binding_id: &str) -> String {
    format!("rcdev_{host_binding_id}")
}

/// Everything needed to join. Produced only after the server accepted the owner's local
/// confirmation of the display.
#[derive(Clone, PartialEq, Eq)]
pub struct Begun {
    pub livekit_url: String,
    pub token: String,
    pub identity: String,
    /// Read from the token's own `video.room` claim. 🔴 This is the server's claim, **not**
    /// an independent check: the device endpoints carry no room name (HANDOFF gap 3).
    pub room_name: String,
    pub join_expires_in_s: u64,
}

impl std::fmt::Debug for Begun {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Begun")
            .field("livekit_url", &self.livekit_url)
            .field("token", &"<redacted>")
            .field("identity", &self.identity)
            .field("room_name", &self.room_name)
            .field("join_expires_in_s", &self.join_expires_in_s)
            .finish()
    }
}

#[derive(Debug, PartialEq, Eq)]
pub enum ShareError {
    Api(ApiError),
    /// The binding is not waiting for a local share (closed, failed, already joining, ...).
    NotShareable(String),
    /// The token has no readable room claim, so nothing can be checked against it.
    NoRoomInToken,
    /// The server named an identity other than this binding's.
    WrongIdentity { expected: String, actual: String },
    /// `ready` did not answer `ready`.
    NotReady(String),
}

impl From<ApiError> for ShareError {
    fn from(e: ApiError) -> Self {
        ShareError::Api(e)
    }
}

/// The room a LiveKit join token is for, from its unverified payload. Unverified because
/// the companion holds no signing secret; the token arrived over an authenticated TLS
/// reply from the API, which is the only assurance there is.
pub fn room_from_token(jwt: &str) -> Option<String> {
    let payload = jwt.split('.').nth(1)?;
    let bytes = URL_SAFE_NO_PAD.decode(payload).ok()?;
    let v: Value = serde_json::from_slice(&bytes).ok()?;
    let room = v.get("video")?.get("room")?.as_str()?;
    (!room.is_empty()).then(|| room.to_owned())
}

/// Is the binding still waiting for this device? Ask **before** showing the owner a
/// dialog, so they are never asked to confirm something the server has already closed.
pub fn precheck<H: Http>(
    api: &mut DeviceApi<H>,
    access: &str,
    host_binding_id: &str,
) -> Result<(), ShareError> {
    let view = api.get_host_binding(access, host_binding_id)?;
    if view.state == "awaiting_local_share" {
        Ok(())
    } else {
        Err(ShareError::NotShareable(view.state))
    }
}

/// Check the binding is waiting for us, then exchange the owner's confirmed display for a
/// join token. Call **only after** the owner physically confirmed `display` on this
/// device: the server takes `local_confirm: true` on trust of the device's key.
pub fn begin<H: Http>(
    api: &mut DeviceApi<H>,
    access: &str,
    host_binding_id: &str,
    display: Value,
) -> Result<Begun, ShareError> {
    let view = api.get_host_binding(access, host_binding_id)?;
    if view.state != "awaiting_local_share" {
        return Err(ShareError::NotShareable(view.state));
    }
    let t = api.share(access, host_binding_id, display)?;
    let expected = expected_identity(host_binding_id);
    if t.identity != expected {
        return Err(ShareError::WrongIdentity { expected, actual: t.identity });
    }
    let room_name = room_from_token(&t.token).ok_or(ShareError::NoRoomInToken)?;
    Ok(Begun {
        livekit_url: t.livekit_url,
        token: t.token,
        identity: t.identity,
        room_name,
        join_expires_in_s: t.join_expires_in_s,
    })
}

/// Report the published screen track. The server verifies the SID against the room.
pub fn report_ready<H: Http>(
    api: &mut DeviceApi<H>,
    access: &str,
    host_binding_id: &str,
    participant_sid: &str,
    track_sid: &str,
    capture_generation: u64,
) -> Result<(), ShareError> {
    let v = api.host_ready(access, host_binding_id, participant_sid, track_sid, capture_generation)?;
    match v.get("state").and_then(Value::as_str) {
        Some("ready") => Ok(()),
        other => Err(ShareError::NotReady(other.unwrap_or("").to_owned())),
    }
}

/// What a heartbeat reply tells the device. Both lists only *prompt a read*: the grant is
/// fetched and checked before anything happens, and activation still needs the owner's
/// physical confirmation.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct HeartbeatReply {
    /// Grants the owner approved in the browser and the device has not yet activated.
    pub approved: Vec<String>,
    /// Paused grants whose target asked to resume (a 30 s window on the server).
    pub resume: Vec<String>,
}

/// Every 2 s while sharing. An error here means the binding may lapse (TTL 6 s).
pub fn heartbeat_full<H: Http>(
    api: &mut DeviceApi<H>,
    access: &str,
    host_binding_id: &str,
    participant_sid: &str,
    track_sid: &str,
    capture_generation: u64,
) -> Result<HeartbeatReply, ApiError> {
    api.host_heartbeat(access, host_binding_id, participant_sid, track_sid, capture_generation)
        .map(|v| HeartbeatReply { approved: approved_grants(&v), resume: resume_grants(&v) })
}

/// As [`heartbeat_full`], keeping only the approved list (the pre-Resume shape).
pub fn heartbeat<H: Http>(
    api: &mut DeviceApi<H>,
    access: &str,
    host_binding_id: &str,
    participant_sid: &str,
    track_sid: &str,
    capture_generation: u64,
) -> Result<Vec<String>, ApiError> {
    heartbeat_full(api, access, host_binding_id, participant_sid, track_sid, capture_generation)
        .map(|r| r.approved)
}

/// The most grant ids taken from one heartbeat reply. The server holds one live grant per
/// device, so more than a couple is nonsense; the cap bounds what a bad reply can cause.
pub const MAX_APPROVED_PER_REPLY: usize = 4;

/// The grant ids a heartbeat reply lists as approved for this device. Anything that is not a
/// non-empty string is dropped: the list only *prompts a read*; the grant itself is fetched
/// and checked (signed ticket and all) before anything happens.
pub fn approved_grants(reply: &serde_json::Value) -> Vec<String> {
    grant_ids(reply, "approved_grants")
}

/// The grant ids a heartbeat reply lists as having a live resume intent. Same sanitising and
/// bound as [`approved_grants`]; an older server omits the key, which is simply "none".
pub fn resume_grants(reply: &serde_json::Value) -> Vec<String> {
    grant_ids(reply, "resume_grants")
}

fn grant_ids(reply: &serde_json::Value, key: &str) -> Vec<String> {
    reply
        .get(key)
        .and_then(serde_json::Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(serde_json::Value::as_str)
                .filter(|s| !s.is_empty() && s.len() <= 64)
                .take(MAX_APPROVED_PER_REPLY)
                .map(str::to_owned)
                .collect()
        })
        .unwrap_or_default()
}

/// Stop sharing. Best effort by design: the binding also lapses on its own.
pub fn close<H: Http>(api: &mut DeviceApi<H>, access: &str, host_binding_id: &str) {
    let _ = api.delete_host_binding(access, host_binding_id);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn approved_grants_keeps_only_sane_strings_and_is_bounded() {
        let v = |s: &str| serde_json::from_str::<Value>(s).unwrap();
        assert_eq!(approved_grants(&v(r#"{"expires_in":6}"#)), Vec::<String>::new());
        assert_eq!(approved_grants(&v(r#"{"approved_grants":null}"#)), Vec::<String>::new());
        assert_eq!(approved_grants(&v(r#"{"approved_grants":"g1"}"#)), Vec::<String>::new());
        assert_eq!(approved_grants(&v(r#"{"approved_grants":["g1","",7,null,"g2"]}"#)), vec!["g1", "g2"]);
        let many = format!("{{\"approved_grants\":[{}]}}", (0..20).map(|i| format!("\"g{i}\"")).collect::<Vec<_>>().join(","));
        assert_eq!(approved_grants(&v(&many)).len(), MAX_APPROVED_PER_REPLY);
        let long = format!("{{\"approved_grants\":[\"{}\"]}}", "x".repeat(65));
        assert!(approved_grants(&v(&long)).is_empty());
    }

    #[test]
    fn resume_grants_is_sanitised_bounded_and_independent_of_approved() {
        let v = |s: &str| serde_json::from_str::<Value>(s).unwrap();
        // An older server has no key at all: that is "none", not an error.
        assert!(resume_grants(&v(r#"{"approved_grants":["g1"]}"#)).is_empty());
        assert!(resume_grants(&v(r#"{"resume_grants":null}"#)).is_empty());
        assert!(resume_grants(&v(r#"{"resume_grants":"g1"}"#)).is_empty());
        assert_eq!(resume_grants(&v(r#"{"resume_grants":["r1","",7,"r2"]}"#)), vec!["r1", "r2"]);
        let many = format!("{{\"resume_grants\":[{}]}}", (0..20).map(|i| format!("\"r{i}\"")).collect::<Vec<_>>().join(","));
        assert_eq!(resume_grants(&v(&many)).len(), MAX_APPROVED_PER_REPLY);
        // The two lists never leak into each other.
        let both = v(r#"{"approved_grants":["a"],"resume_grants":["r"]}"#);
        assert_eq!(approved_grants(&both), vec!["a"]);
        assert_eq!(resume_grants(&both), vec!["r"]);
    }

    fn token(payload: &str) -> String {
        format!("h.{}.s", URL_SAFE_NO_PAD.encode(payload))
    }

    #[test]
    fn the_room_is_read_from_the_tokens_video_claim() {
        assert_eq!(room_from_token(&token(r#"{"video":{"room":"room-1","roomJoin":true}}"#)).as_deref(), Some("room-1"));
    }

    #[test]
    fn anything_unreadable_is_no_room() {
        for t in [
            "".to_string(),
            "nodots".to_string(),
            "a.!!!.c".to_string(),
            token("not json"),
            token(r#"{"video":{}}"#),
            token(r#"{"video":{"room":""}}"#),
            token(r#"{"video":{"room":5}}"#),
            token(r#"{"room":"x"}"#),
        ] {
            assert_eq!(room_from_token(&t), None, "{t}");
        }
    }

    #[test]
    fn every_stop_reason_maps_to_something_the_server_accepts() {
        use StopReason::*;
        let all = [
            LocalStop, StaleLease, ActivationExpired, HeartbeatTimeout, SequenceGap, QueueOverflow, RateExceeded,
            Disconnected, SidChanged, CaptureChanged, SessionLocked, ServerInactive, UserStopped, OwnerPaused,
            ControllerReset,
            UnsupportedKey,
            StaleInput, AdapterFailure, ElevatedWindow, ProtocolViolation, AccountChanged, LocalActivity,
            EmergencyStopLost,
        ];
        for r in all {
            assert!(TERMINATE_REASONS.contains(&server_reason(r)), "{r:?} -> {}", server_reason(r));
        }
    }

    #[test]
    fn the_cores_own_codes_are_not_valid_terminate_reasons() {
        // The trap this mapping exists to avoid.
        assert!(!TERMINATE_REASONS.contains(&StopReason::StaleLease.code()));
        assert!(!TERMINATE_REASONS.contains(&StopReason::HeartbeatTimeout.code()));
    }

    #[test]
    fn owner_actions_are_local_stop_and_lost_capture_is_capture_lost() {
        assert_eq!(server_reason(StopReason::LocalStop), "local_stop");
        assert_eq!(server_reason(StopReason::EmergencyStopLost), "local_stop");
        assert_eq!(server_reason(StopReason::CaptureChanged), "capture_lost");
        assert_eq!(server_reason(StopReason::Disconnected), "disconnected");
        assert_eq!(server_reason(StopReason::SequenceGap), "protocol_error");
    }

    #[test]
    fn an_owner_pause_is_reported_as_an_owner_stop_not_a_lost_connection() {
        assert_eq!(server_reason(StopReason::OwnerPaused), "user_stop");
        assert_ne!(server_reason(StopReason::OwnerPaused), server_reason(StopReason::ServerInactive));
        assert_eq!(StopReason::OwnerPaused.code(), "owner_paused");
    }

    #[test]
    fn begun_hides_its_token_in_debug() {
        let b = Begun {
            livekit_url: "wss://lk".into(),
            token: "SECRET".into(),
            identity: "i".into(),
            room_name: "r".into(),
            join_expires_in_s: 60,
        };
        assert!(!format!("{b:?}").contains("SECRET"));
    }
}
