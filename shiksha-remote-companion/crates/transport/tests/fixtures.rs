//! Runs the shared v1 fixtures (RC-002) through the Rust decoder.
//!
//! "A validator that rejects a valid vector, or accepts an invalid one, is
//! non-conforming - do not fix the fixture to match an implementation."

use serde_json::Value;
use shiksha_companion_transport::codec::decode_input;

const FIXTURES: &str = include_str!(
    "../../../../docs/architecture/shiksha-remote/contracts/fixtures.json"
);

fn fixtures() -> Value {
    serde_json::from_str(FIXTURES).expect("fixtures.json parses")
}

#[test]
fn every_valid_vector_is_accepted() {
    let f = fixtures();
    let valid = f["valid"].as_array().unwrap();
    assert!(!valid.is_empty());
    for v in valid {
        let name = v["name"].as_str().unwrap();
        let raw = serde_json::to_vec(&v["message"]).unwrap();
        // Motion vectors ride the motion topic; everything else the input topic.
        let topic = if v["message"]["kind"] == "move" {
            "shiksha.rc.motion.v1"
        } else {
            "shiksha.rc.input.v1"
        };
        decode_input(topic, &raw).unwrap_or_else(|e| panic!("valid vector {name} refused: {e}"));
    }
}

#[test]
fn every_invalid_vector_is_refused_with_the_stated_reason() {
    let f = fixtures();
    let invalid = f["invalid"].as_array().unwrap();
    assert!(!invalid.is_empty());
    for v in invalid {
        let name = v["name"].as_str().unwrap();
        let want = v["reason"].as_str().unwrap();
        let raw = serde_json::to_vec(&v["message"]).unwrap();
        let topic = if v["message"]["kind"] == "move" {
            "shiksha.rc.motion.v1"
        } else {
            "shiksha.rc.input.v1"
        };
        match decode_input(topic, &raw) {
            Ok(_) => panic!("invalid vector {name} was accepted"),
            Err(e) => assert_eq!(e.reason(), want, "vector {name}"),
        }
    }
}

#[test]
fn every_raw_vector_is_refused_with_the_stated_reason() {
    let f = fixtures();
    for v in f["invalid_raw"].as_array().unwrap() {
        let name = v["name"].as_str().unwrap();
        let want = v["reason"].as_str().unwrap();
        let topic = v["topic"].as_str().unwrap();
        // Raw vectors carry a UTF-8 string ("raw") or hex bytes ("raw_hex").
        let bytes: Vec<u8> = if let Some(s) = v.get("raw").and_then(Value::as_str) {
            s.as_bytes().to_vec()
        } else if let Some(h) = v.get("raw_hex").and_then(Value::as_str) {
            (0..h.len())
                .step_by(2)
                .map(|i| u8::from_str_radix(&h[i..i + 2], 16).expect("hex"))
                .collect()
        } else {
            panic!("vector {name} has neither raw nor raw_hex");
        };
        match decode_input(topic, &bytes) {
            Ok(_) => panic!("raw vector {name} was accepted"),
            Err(e) => assert_eq!(e.reason(), want, "vector {name}"),
        }
    }
}

#[test]
fn duplicate_keys_are_refused() {
    let raw = br#"{"v":1,"v":1,"grant_id":"x"}"#;
    let e = decode_input("shiksha.rc.input.v1", raw).unwrap_err();
    assert_eq!(e.reason(), "bad_json");
}

#[test]
fn a_float_sequence_number_is_not_an_integer() {
    let raw = br#"{"v":1,"grant_id":"00000000-0000-4000-8000-000000000001","epoch":"00000000-0000-4000-8000-000000000002","seq":1.0,"challenge":"AAAAAAAAAAAAAAAAAAAAAA","capture_generation":3,"kind":"reset","body":{"reason":"blur"}}"#;
    let e = decode_input("shiksha.rc.input.v1", raw).unwrap_err();
    assert_eq!(e.reason(), "bad_seq");
}

// ── Pinning ───────────────────────────────────────────────────────────────
// Reference values computed in Python with `cryptography` for the seed [7u8; 32], using the
// backend's own derivation (sessions_app/collaboration/leases.py::key_id).

#[test]
fn the_derived_kid_matches_the_backends_for_a_known_key() {
    use shiksha_companion_transport::jwt::{kid_for, public_key_from_b64url, TrustRoot};
    let pk = public_key_from_b64url("6kpsY-KcUgq-9VB7Ey7F-ZVHdq6-vnuSQh7qaRRG0iw").expect("32 bytes");
    assert_eq!(kid_for(&pk), "_oEsEvOrTOasXbaaw1L5Bg");
    let mut root = TrustRoot::new();
    assert_eq!(root.pin_derived(pk).unwrap(), "_oEsEvOrTOasXbaaw1L5Bg");
    assert_eq!(root.kids(), vec!["_oEsEvOrTOasXbaaw1L5Bg".to_string()]);
}

#[test]
fn a_public_key_must_be_exactly_32_bytes_of_base64url() {
    use shiksha_companion_transport::jwt::public_key_from_b64url;
    for bad in ["", "AAAA", "not base64!!", "6kpsY-KcUgq-9VB7Ey7F-ZVHdq6-vnuSQh7qaRRG0iw=="] {
        assert_eq!(public_key_from_b64url(bad), None, "{bad:?}");
    }
    assert!(public_key_from_b64url("  6kpsY-KcUgq-9VB7Ey7F-ZVHdq6-vnuSQh7qaRRG0iw\n").is_some(), "whitespace is trimmed");
}

// ── Real server-signed tokens ─────────────────────────────────────────────
// `fixtures/server/signed_tokens.json` was produced by the Django backend itself
// (`leases.mint_activation` / `mint_lease` after a real `grants.activate`, 2026-12-01), signed
// with its own Ed25519 key. Until this test the verifier had only ever seen tokens signed by the
// companion's own test code, and it exposed two real bugs: the backend never put the capture into
// the ticket (fixed there), and the companion's parser required a string where the backend sent
// null. The tokens are long expired by the time anyone reads this: verification covers signature,
// header and claim shape; time is the core's job, against a monotonic clock, so the test passes
// the wall time in explicitly.

fn real() -> (serde_json::Value, shiksha_companion_transport::jwt::TrustRoot) {
    use shiksha_companion_transport::jwt::{public_key_from_b64url, TrustRoot};
    let t: serde_json::Value = serde_json::from_str(include_str!("fixtures/server/signed_tokens.json")).unwrap();
    let mut root = TrustRoot::new();
    let kid = root.pin_derived(public_key_from_b64url(t["public_key_b64url"].as_str().unwrap()).unwrap()).unwrap();
    assert_eq!(kid, t["kid"].as_str().unwrap(), "the companion derives the backend's own kid");
    (t, root)
}

fn expect_from(
    c: &shiksha_companion_core::ticket::ActivationClaims,
    t: &serde_json::Value,
) -> shiksha_companion_core::ticket::ActivationExpect {
    let p = &t["published"];
    shiksha_companion_core::ticket::ActivationExpect {
        room_name: c.room_name.clone(),
        device_id: c.device_id.clone(),
        device_thumbprint: c.device_thumbprint.clone(),
        host_binding_id: p["host_binding_id"].as_str().unwrap().to_string(),
        capture_generation: p["capture_generation"].as_u64().unwrap(),
        track_sid: p["track_sid"].as_str().unwrap().to_string(),
        display_id: p["display_id"].as_str().unwrap().to_string(),
        companion_identity: format!("rcdev_{}", p["host_binding_id"].as_str().unwrap()),
        companion_sid: p["companion_sid"].as_str().unwrap().to_string(),
        approved_capabilities: vec!["pointer.move".to_string()],
    }
}

#[test]
fn a_real_server_ticket_verifies_parses_and_passes_the_companions_own_validation() {
    use shiksha_companion_core::ticket::validate_activation;
    use shiksha_companion_transport::jwt::{activation_claims, verify};

    let (t, root) = real();
    let act = verify(t["activation_jwt"].as_str().unwrap(), &root).expect("a real ticket verifies against the pinned key");
    let c = activation_claims(&act.payload).expect("the real claim set parses");
    assert_eq!(c.grant_id, t["grant_id"].as_str().unwrap());
    assert_eq!(c.capabilities, vec!["pointer.move".to_string()]);
    // The seam: the ticket describes the capture the companion published.
    assert_eq!(validate_activation(&c, &expect_from(&c, &t), c.nbf + 1), Ok(()));
}

#[test]
fn a_real_ticket_for_a_different_capture_or_companion_is_refused() {
    use shiksha_companion_core::ticket::{validate_activation, TicketError};
    use shiksha_companion_transport::jwt::{activation_claims, verify};

    let (t, root) = real();
    let act = verify(t["activation_jwt"].as_str().unwrap(), &root).unwrap();
    let c = activation_claims(&act.payload).unwrap();
    let now = c.nbf + 1;

    let mut e = expect_from(&c, &t);
    e.track_sid = "TR_someone_else".into();
    assert_eq!(validate_activation(&c, &e, now), Err(TicketError::WrongCapture));
    let mut e = expect_from(&c, &t);
    e.display_id = "DISPLAY2".into();
    assert_eq!(validate_activation(&c, &e, now), Err(TicketError::WrongCapture));
    let mut e = expect_from(&c, &t);
    e.companion_sid = "PA_other".into();
    assert_eq!(validate_activation(&c, &e, now), Err(TicketError::WrongCompanion));
    // And a ticket that has expired is refused by time, not by shape.
    assert_eq!(validate_activation(&c, &expect_from(&c, &t), c.exp + 1), Err(TicketError::Expired));
}

#[test]
fn a_real_lease_verifies_and_parses_and_only_the_pinned_key_is_trusted() {
    use shiksha_companion_transport::jwt::{lease_claims, verify, TrustRoot};

    let (t, root) = real();
    let lease = verify(t["lease_jwt"].as_str().unwrap(), &root).expect("a real lease verifies");
    let lc = lease_claims(&lease.payload).expect("the real lease claims parse");
    assert_eq!(lc.nonce, t["lease_nonce"].as_str().unwrap());
    assert_eq!(lc.grant_id, t["grant_id"].as_str().unwrap());

    let mut other = TrustRoot::new();
    other.pin_derived(*ed25519_dalek::SigningKey::from_bytes(&[9u8; 32]).verifying_key().as_bytes()).unwrap();
    assert!(verify(t["activation_jwt"].as_str().unwrap(), &other).is_err(), "pinned means pinned");
}
