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

/// Every 2 s while sharing. An error here means the binding may lapse (TTL 6 s).
pub fn heartbeat<H: Http>(
    api: &mut DeviceApi<H>,
    access: &str,
    host_binding_id: &str,
    participant_sid: &str,
    track_sid: &str,
    capture_generation: u64,
) -> Result<(), ApiError> {
    api.host_heartbeat(access, host_binding_id, participant_sid, track_sid, capture_generation).map(|_| ())
}

/// Stop sharing. Best effort by design: the binding also lapses on its own.
pub fn close<H: Http>(api: &mut DeviceApi<H>, access: &str, host_binding_id: &str) {
    let _ = api.delete_host_binding(access, host_binding_id);
}

#[cfg(test)]
mod tests {
    use super::*;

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
