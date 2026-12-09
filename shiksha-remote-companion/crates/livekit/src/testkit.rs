//! Helpers for exercising a **real LiveKit server**. Behind the `testkit` feature so none of
//! it (the HMAC, the token minting) is part of the shipped companion.
//!
//! The server side of production mints these tokens with `livekit-api`
//! (`sessions_app/collaboration/companion_tokens.py`). The harness has no backend, so it
//! mints its own with the dev server's key and secret, **mirroring the grants the backend
//! gives**: the companion publishes only its screen and may subscribe (ADR-02 Option C, where
//! isolation is client-side); a controller may subscribe and send data but publishes nothing.
//!
//! A LiveKit access token is a plain HS256 JWT: `iss` is the API key, `sub` the identity,
//! and a `video` claim carries the room grants.

use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use hmac::{Hmac, Mac};
use serde_json::{json, Value};
use sha2::Sha256;

pub fn hmac_sha256(key: &[u8], msg: &[u8]) -> [u8; 32] {
    let mut mac = Hmac::<Sha256>::new_from_slice(key).expect("HMAC accepts any key length");
    mac.update(msg);
    mac.finalize().into_bytes().into()
}

/// What a token lets its holder do. Mirrors the `video` claim.
#[derive(Clone, Debug)]
pub struct Grants {
    pub room: String,
    pub can_publish: bool,
    pub can_subscribe: bool,
    pub can_publish_data: bool,
    /// `Some` restricts publishing to those sources (`"screen_share"`, `"camera"`, ...).
    pub publish_sources: Option<Vec<&'static str>>,
}

/// The companion: screen only, may subscribe (the SDK needs it), may send data.
pub fn companion_grants(room: &str) -> Grants {
    Grants {
        room: room.into(),
        can_publish: true,
        can_subscribe: true,
        can_publish_data: true,
        publish_sources: Some(vec!["screen_share"]),
    }
}

/// A controller (or any other participant): subscribes and sends data, publishes nothing.
pub fn participant_grants(room: &str) -> Grants {
    Grants { room: room.into(), can_publish: false, can_subscribe: true, can_publish_data: true, publish_sources: None }
}

/// A participant that may also publish media: used to check the companion does **not**
/// subscribe to other people's tracks.
pub fn publisher_grants(room: &str) -> Grants {
    Grants { can_publish: true, ..participant_grants(room) }
}

/// Seconds the token is valid *before* `now_unix`, to absorb clock skew between the machine
/// minting it and the server checking it (a container clock can lag the host by seconds).
pub const NBF_LEEWAY_S: u64 = 30;

/// An HS256 LiveKit access token. `now_unix` is passed in so the output is deterministic.
pub fn mint_token(
    api_key: &str,
    api_secret: &str,
    identity: &str,
    name: &str,
    grants: &Grants,
    now_unix: u64,
    ttl_s: u64,
) -> String {
    let mut video = json!({
        "roomJoin": true,
        "room": grants.room,
        "canPublish": grants.can_publish,
        "canSubscribe": grants.can_subscribe,
        "canPublishData": grants.can_publish_data,
    });
    if let Some(sources) = &grants.publish_sources {
        video["canPublishSources"] = json!(sources);
    }
    let header = json!({"alg": "HS256", "typ": "JWT"});
    let payload = json!({
        "iss": api_key,
        "sub": identity,
        "name": name,
        "nbf": now_unix.saturating_sub(NBF_LEEWAY_S),
        "exp": now_unix + ttl_s,
        "video": video,
    });
    let signing_input = format!(
        "{}.{}",
        URL_SAFE_NO_PAD.encode(header.to_string()),
        URL_SAFE_NO_PAD.encode(payload.to_string())
    );
    let sig = hmac_sha256(api_secret.as_bytes(), signing_input.as_bytes());
    format!("{signing_input}.{}", URL_SAFE_NO_PAD.encode(sig))
}

/// The claims of a token, for tests. Does **not** verify the signature.
pub fn claims_of(token: &str) -> Option<Value> {
    let payload = token.split('.').nth(1)?;
    serde_json::from_slice(&URL_SAFE_NO_PAD.decode(payload).ok()?).ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hmac_sha256_matches_rfc_4231_test_case_1() {
        // RFC 4231 section 4.2: key = 0x0b * 20, data = "Hi There".
        let mac = hmac_sha256(&[0x0b; 20], b"Hi There");
        let hex: String = mac.iter().map(|b| format!("{b:02x}")).collect();
        assert_eq!(hex, "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7");
    }

    #[test]
    fn hmac_sha256_matches_rfc_4231_test_case_2() {
        // key = "Jefe", data = "what do ya want for nothing?"
        let mac = hmac_sha256(b"Jefe", b"what do ya want for nothing?");
        let hex: String = mac.iter().map(|b| format!("{b:02x}")).collect();
        assert_eq!(hex, "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843");
    }

    #[test]
    fn a_token_has_three_segments_and_a_signature_that_recomputes() {
        let t = mint_token("devkey", "secret", "id1", "Name", &companion_grants("room-a"), 1_700_000_000, 60);
        let parts: Vec<&str> = t.split('.').collect();
        assert_eq!(parts.len(), 3);
        let expected = URL_SAFE_NO_PAD.encode(hmac_sha256(b"secret", format!("{}.{}", parts[0], parts[1]).as_bytes()));
        assert_eq!(parts[2], expected);
    }

    #[test]
    fn the_claims_are_what_livekit_reads() {
        let c = claims_of(&mint_token("devkey", "secret", "rcdev_hb", "Desk", &companion_grants("room-a"), 1_700_000_000, 60)).unwrap();
        assert_eq!(c["iss"], "devkey");
        assert_eq!(c["sub"], "rcdev_hb");
        assert_eq!(
            (c["nbf"].as_u64(), c["exp"].as_u64()),
            (Some(1_700_000_000 - NBF_LEEWAY_S), Some(1_700_000_060)),
            "valid slightly before now (skew leeway) and for the ttl after it"
        );
        assert_eq!(c["video"]["room"], "room-a");
        assert_eq!(c["video"]["roomJoin"], true);
        assert_eq!(c["video"]["canPublishSources"], json!(["screen_share"]));
    }

    #[test]
    fn the_companion_publishes_screen_only_and_a_controller_publishes_nothing() {
        let comp = claims_of(&mint_token("k", "s", "c", "c", &companion_grants("r"), 1, 60)).unwrap();
        assert_eq!(comp["video"]["canPublish"], true);
        assert_eq!(comp["video"]["canPublishSources"], json!(["screen_share"]));
        let ctrl = claims_of(&mint_token("k", "s", "c", "c", &participant_grants("r"), 1, 60)).unwrap();
        assert_eq!(ctrl["video"]["canPublish"], false);
        assert!(ctrl["video"].get("canPublishSources").is_none());
        assert_eq!(ctrl["video"]["canPublishData"], true);
    }

    #[test]
    fn minting_is_deterministic_for_fixed_inputs() {
        let g = participant_grants("r");
        assert_eq!(mint_token("k", "s", "i", "n", &g, 5, 60), mint_token("k", "s", "i", "n", &g, 5, 60));
    }
}
