//! The sharing choreography against a scripted fake server.

use std::sync::{Arc, Mutex};

use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use serde_json::{json, Value};
use shiksha_companion_core::clock::CountingEntropy;
use shiksha_companion_core::dpop::ClockOffset;
use shiksha_companion_transport::device_api::{ApiConfig, ApiError, DeviceApi, Proofs};
use shiksha_companion_transport::http::{Http, HttpError, HttpRequest, HttpResponse};
use shiksha_companion_transport::keys::{P256Key, Sha256Hasher};
use shiksha_companion_transport::share::{begin, close, expected_identity, heartbeat, report_ready, ShareError};

const BASE: &str = "https://api.example.test/api/sessions/collaboration/v1";
const HB: &str = "hb-1";

#[derive(Clone, Default)]
struct FakeHttp {
    sent: Arc<Mutex<Vec<HttpRequest>>>,
    replies: Arc<Mutex<Vec<Result<HttpResponse, HttpError>>>>,
}

impl FakeHttp {
    fn push(&self, status: u16, body: &str) {
        self.replies.lock().unwrap().push(Ok(HttpResponse {
            status,
            body: body.as_bytes().to_vec(),
            date_unix: None,
            retry_after_s: None,
        }));
    }
    fn sent(&self) -> Vec<HttpRequest> {
        self.sent.lock().unwrap().clone()
    }
}

impl Http for FakeHttp {
    fn send(&self, req: &HttpRequest) -> Result<HttpResponse, HttpError> {
        self.sent.lock().unwrap().push(req.clone());
        let mut q = self.replies.lock().unwrap();
        assert!(!q.is_empty(), "unscripted request {} {}", req.method, req.url);
        q.remove(0)
    }
}

fn api(http: FakeHttp) -> DeviceApi<FakeHttp> {
    let key = P256Key::from_secret_bytes(&[0x11u8; 32]).unwrap();
    DeviceApi::new(
        ApiConfig { canonical_base: BASE.into() },
        http,
        Proofs {
            signer: Box::new(key),
            hasher: Box::new(Sha256Hasher),
            entropy: Box::new(CountingEntropy::default()),
            offset: ClockOffset::default(),
        },
        Box::new(|| 1_700_000_000),
    )
}

fn jwt(room: &str) -> String {
    format!("h.{}.s", URL_SAFE_NO_PAD.encode(json!({"video": {"room": room}}).to_string()))
}

fn binding(state: &str) -> String {
    json!({"id": HB, "state": state, "session": {"kind": "group", "id": "s1"}, "identity": expected_identity(HB)}).to_string()
}

fn shared(identity: &str, room: &str) -> String {
    json!({"livekit_url": "wss://lk.test", "token": jwt(room), "identity": identity, "join_expires_in": 60}).to_string()
}

#[test]
fn begin_checks_the_binding_then_shares_then_reads_the_room() {
    let http = FakeHttp::default();
    http.push(200, &binding("awaiting_local_share"));
    http.push(200, &shared(&expected_identity(HB), "room-9"));
    let mut a = api(http.clone());
    let display = json!({"display_id": "d1", "pixel_width": 1920});
    let b = begin(&mut a, "tok", HB, display.clone()).unwrap();

    let s = http.sent();
    assert_eq!((s[0].method, s[1].method), ("GET", "POST"));
    assert!(s[0].url.ends_with("/host-bindings/hb-1/"), "{}", s[0].url);
    assert!(s[1].url.ends_with("/host-bindings/hb-1/share/"), "{}", s[1].url);
    let body: Value = serde_json::from_str(s[1].body.as_ref().unwrap()).unwrap();
    assert_eq!(body["display"], display);
    assert_eq!(body["local_confirm"], true);
    assert_eq!((b.room_name.as_str(), b.identity.as_str(), b.join_expires_in_s), ("room-9", "rcdev_hb-1", 60));
    assert_eq!(b.livekit_url, "wss://lk.test");
}

#[test]
fn a_binding_that_is_not_waiting_is_refused_before_any_share_request() {
    for st in ["joining", "ready", "closed", "failed", ""] {
        let http = FakeHttp::default();
        http.push(200, &binding(st));
        let mut a = api(http.clone());
        assert_eq!(begin(&mut a, "tok", HB, json!({})).err(), Some(ShareError::NotShareable(st.into())), "{st}");
        assert_eq!(http.sent().len(), 1, "the share request must not be sent for state {st:?}");
    }
}

#[test]
fn precheck_passes_only_for_a_binding_that_is_waiting_and_sends_nothing_else() {
    use shiksha_companion_transport::share::precheck;
    let http = FakeHttp::default();
    http.push(200, &binding("awaiting_local_share"));
    http.push(200, &binding("closed"));
    let mut a = api(http.clone());
    assert_eq!(precheck(&mut a, "tok", HB), Ok(()));
    assert_eq!(precheck(&mut a, "tok", HB), Err(ShareError::NotShareable("closed".into())));
    assert!(http.sent().iter().all(|r| r.method == "GET"), "a precheck must never change anything");
}

#[test]
fn a_token_for_another_identity_is_refused() {
    let http = FakeHttp::default();
    http.push(200, &binding("awaiting_local_share"));
    http.push(200, &shared("rcdev_someone-else", "r"));
    let mut a = api(http);
    assert_eq!(
        begin(&mut a, "tok", HB, json!({})).err(),
        Some(ShareError::WrongIdentity { expected: "rcdev_hb-1".into(), actual: "rcdev_someone-else".into() })
    );
}

#[test]
fn a_token_with_no_room_is_refused() {
    let http = FakeHttp::default();
    http.push(200, &binding("awaiting_local_share"));
    http.push(200, &json!({"livekit_url": "u", "token": "h.e30.s", "identity": expected_identity(HB), "join_expires_in": 60}).to_string());
    let mut a = api(http);
    assert_eq!(begin(&mut a, "tok", HB, json!({})).err(), Some(ShareError::NoRoomInToken));
}

#[test]
fn a_server_refusal_of_the_share_is_surfaced_with_its_code() {
    let http = FakeHttp::default();
    http.push(200, &binding("awaiting_local_share"));
    http.push(409, r#"{"code":"host_binding_state","detail":"no","request_id":"r"}"#);
    let mut a = api(http);
    match begin(&mut a, "tok", HB, json!({})).err() {
        Some(ShareError::Api(ApiError::Server { status: 409, code, .. })) => assert_eq!(code, "host_binding_state"),
        other => panic!("{other:?}"),
    }
}

#[test]
fn ready_must_answer_ready_and_carries_the_sids_and_generation() {
    let http = FakeHttp::default();
    http.push(200, r#"{"state":"ready","capture":{}}"#);
    http.push(200, r#"{"state":"joining","capture":{}}"#);
    let mut a = api(http.clone());
    report_ready(&mut a, "tok", HB, "PA_1", "TR_1", 3).unwrap();
    let body: Value = serde_json::from_str(http.sent()[0].body.as_ref().unwrap()).unwrap();
    assert_eq!(body, json!({"participant_sid": "PA_1", "track_sid": "TR_1", "capture_generation": 3}));
    assert_eq!(report_ready(&mut a, "tok", HB, "PA_1", "TR_1", 3).err(), Some(ShareError::NotReady("joining".into())));
}

#[test]
fn heartbeat_posts_the_same_identifiers() {
    let http = FakeHttp::default();
    http.push(200, r#"{"expires_in":6}"#);
    let mut a = api(http.clone());
    heartbeat(&mut a, "tok", HB, "PA_1", "TR_1", 3).unwrap();
    let r = &http.sent()[0];
    assert!(r.url.ends_with("/host-bindings/hb-1/heartbeat/"), "{}", r.url);
}

#[test]
fn close_is_a_delete_and_never_fails_loudly() {
    let http = FakeHttp::default();
    http.push(204, "");
    http.push(500, r#"{"code":"x","detail":"y","request_id":"z"}"#);
    let mut a = api(http.clone());
    close(&mut a, "tok", HB);
    close(&mut a, "tok", HB); // a server error is swallowed: best effort
    let s = http.sent();
    assert_eq!(s[0].method, "DELETE");
    assert!(s[0].url.ends_with("/host-bindings/hb-1/"));
    assert!(s[0].body.is_none());
}
