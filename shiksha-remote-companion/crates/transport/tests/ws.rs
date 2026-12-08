//! The notification worker against a real WebSocket server on loopback.
//!
//! Plain `ws://` (the `allow_insecure` development switch) because TLS needs a trusted
//! certificate; the TLS path is therefore compile-checked only, NOT exercised here.

use std::net::TcpListener;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{channel, Receiver};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use shiksha_companion_core::clock::SystemClock;
use shiksha_companion_transport::notify::{authenticate_frame, Change, Incoming, Resource, Timing};
use shiksha_companion_transport::ws::{check_ws_url, run, Ended, UrlError};
use tungstenite::protocol::frame::coding::CloseCode;
use tungstenite::protocol::CloseFrame;
use tungstenite::{accept, Message};

fn server() -> (TcpListener, String) {
    let l = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("ws://127.0.0.1:{}/ws/collaboration/v1/", l.local_addr().unwrap().port());
    (l, url)
}

fn ev(id: &str, ty: &str, rid: &str, ver: u64) -> String {
    json!({"v": 1, "event_id": id, "type": ty, "resource_id": rid, "version": ver}).to_string()
}

const ACK: &str = r#"{"v":1,"type":"authenticated","binding_id":"b1","expires_in":600}"#;

fn drain(rx: &Receiver<Incoming>) -> Vec<Incoming> {
    rx.try_iter().collect()
}

#[test]
fn it_authenticates_forwards_real_changes_and_reports_the_close_code() {
    let (l, url) = server();
    let (seen_tx, seen_rx) = channel::<String>();
    let srv = thread::spawn(move || {
        let (s, _) = l.accept().unwrap();
        let mut ws = accept(s).unwrap();
        // The first frame must be the ticket frame, exactly.
        let first = ws.read().unwrap();
        seen_tx.send(first.to_text().unwrap().to_owned()).unwrap();
        ws.send(Message::text(ACK)).unwrap();
        ws.send(Message::text(ev("e1", "grant.changed", "g1", 3))).unwrap();
        ws.send(Message::text(ev("e1", "grant.changed", "g1", 9))).unwrap(); // duplicate id
        ws.send(Message::text(ev("e2", "grant.changed", "g1", 2))).unwrap(); // stale version
        ws.send(Message::text(r#"{"v":1,"type":"something.new"}"#)).unwrap(); // unknown
        ws.send(Message::text(ev("e3", "device.changed", "d1", 1))).unwrap();
        ws.close(Some(CloseFrame { code: CloseCode::from(4401u16), reason: "".into() })).unwrap();
        while ws.read().is_ok() {}
    });

    let (tx, rx) = channel();
    let stop = AtomicBool::new(false);
    let ended = run(&url, "T1", &SystemClock::new(), Timing::default(), true, &tx, &stop);
    srv.join().unwrap();

    assert_eq!(seen_rx.recv().unwrap(), authenticate_frame("T1"));
    assert_eq!(ended, Ended::Closed(Some(4401)));
    assert_eq!(
        drain(&rx),
        vec![
            Incoming::Authenticated { binding_id: "b1".into() },
            Incoming::Change(Change { resource: Resource::Grant, id: "g1".into(), version: 3 }),
            Incoming::Change(Change { resource: Resource::Device, id: "d1".into(), version: 1 }),
        ],
        "duplicate, stale and unknown frames are not forwarded"
    );
}

#[test]
fn an_event_before_the_ack_ends_the_connection_as_a_protocol_error_and_forwards_nothing() {
    let (l, url) = server();
    let srv = thread::spawn(move || {
        let (s, _) = l.accept().unwrap();
        let mut ws = accept(s).unwrap();
        let _ = ws.read().unwrap();
        ws.send(Message::text(ev("e1", "grant.changed", "g1", 1))).unwrap(); // no ack first
        thread::sleep(Duration::from_millis(500));
    });
    let (tx, rx) = channel();
    let ended = run(&url, "T", &SystemClock::new(), Timing::default(), true, &tx, &AtomicBool::new(false));
    srv.join().unwrap();
    assert_eq!(ended, Ended::Protocol("frame"));
    assert!(drain(&rx).is_empty());
}

#[test]
fn a_binary_frame_is_a_protocol_error() {
    let (l, url) = server();
    let srv = thread::spawn(move || {
        let (s, _) = l.accept().unwrap();
        let mut ws = accept(s).unwrap();
        let _ = ws.read().unwrap();
        ws.send(Message::text(ACK)).unwrap();
        ws.send(Message::binary(vec![1u8, 2, 3])).unwrap();
        thread::sleep(Duration::from_millis(500));
    });
    let (tx, _rx) = channel();
    let ended = run(&url, "T", &SystemClock::new(), Timing::default(), true, &tx, &AtomicBool::new(false));
    srv.join().unwrap();
    assert_eq!(ended, Ended::Protocol("binary"));
}

#[test]
fn an_oversize_frame_is_refused() {
    let (l, url) = server();
    let srv = thread::spawn(move || {
        let (s, _) = l.accept().unwrap();
        let mut ws = accept(s).unwrap();
        let _ = ws.read().unwrap();
        ws.send(Message::text(ACK)).unwrap();
        let big = format!(r#"{{"v":1,"type":"pong","pad":"{}"}}"#, "x".repeat(20_000));
        let _ = ws.send(Message::text(big));
        thread::sleep(Duration::from_millis(500));
    });
    let (tx, _rx) = channel();
    let ended = run(&url, "T", &SystemClock::new(), Timing::default(), true, &tx, &AtomicBool::new(false));
    srv.join().unwrap();
    assert!(matches!(ended, Ended::Protocol(_) | Ended::Lost), "{ended:?}");
}

#[test]
fn the_stop_flag_ends_an_idle_connection_promptly() {
    let (l, url) = server();
    let srv = thread::spawn(move || {
        let (s, _) = l.accept().unwrap();
        let mut ws = accept(s).unwrap();
        let _ = ws.read().unwrap();
        ws.send(Message::text(ACK)).unwrap();
        while ws.read().is_ok() {}
    });
    let stop = Arc::new(AtomicBool::new(false));
    let s2 = stop.clone();
    let (tx, _rx) = channel();
    let started = Instant::now();
    let worker = thread::spawn(move || run(&url, "T", &SystemClock::new(), Timing::default(), true, &tx, &s2));
    thread::sleep(Duration::from_millis(400));
    stop.store(true, Ordering::SeqCst);
    let ended = worker.join().unwrap();
    srv.join().unwrap();
    assert_eq!(ended, Ended::Stopped);
    assert!(started.elapsed() < Duration::from_secs(3));
}

#[test]
fn pings_are_sent_and_an_unanswered_one_means_lost() {
    let (l, url) = server();
    let (seen_tx, seen_rx) = channel::<Value>();
    let srv = thread::spawn(move || {
        let (s, _) = l.accept().unwrap();
        let mut ws = accept(s).unwrap();
        let _ = ws.read().unwrap();
        ws.send(Message::text(ACK)).unwrap();
        // Read the ping and never answer it.
        if let Ok(m) = ws.read() {
            let _ = seen_tx.send(serde_json::from_str(m.to_text().unwrap()).unwrap());
        }
        while ws.read().is_ok() {}
    });
    let timing = Timing { ping_every_ms: 150, pong_deadline_ms: 300, auth_deadline_ms: 3_000 };
    let (tx, _rx) = channel();
    let ended = run(&url, "T", &SystemClock::new(), timing, true, &tx, &AtomicBool::new(false));
    assert_eq!(ended, Ended::Lost);
    assert_eq!(seen_rx.recv_timeout(Duration::from_secs(2)).unwrap(), json!({"v": 1, "type": "ping"}));
    drop(srv); // the server thread ends when the client socket closes
}

#[test]
fn no_ack_within_the_deadline_is_lost() {
    let (l, url) = server();
    let srv = thread::spawn(move || {
        let (s, _) = l.accept().unwrap();
        let mut ws = accept(s).unwrap();
        let _ = ws.read().unwrap(); // takes the ticket, says nothing
        while ws.read().is_ok() {}
    });
    let timing = Timing { ping_every_ms: 20_000, pong_deadline_ms: 10_000, auth_deadline_ms: 300 };
    let (tx, _rx) = channel();
    let ended = run(&url, "T", &SystemClock::new(), timing, true, &tx, &AtomicBool::new(false));
    assert_eq!(ended, Ended::Lost);
    drop(srv);
}

#[test]
fn ws_is_refused_unless_insecure_is_allowed_and_nothing_is_dialled() {
    let (tx, _rx) = channel();
    // Port 1: if this dialled, it would fail differently ("tcp"), not "insecure_scheme".
    let ended = run("ws://127.0.0.1:1/", "T", &SystemClock::new(), Timing::default(), false, &tx, &AtomicBool::new(false));
    assert_eq!(ended, Ended::Connect("insecure_scheme".into()));
}

#[test]
fn a_dead_port_is_a_connect_error_not_a_hang() {
    let (l, url) = server();
    drop(l);
    let (tx, _rx) = channel();
    let started = Instant::now();
    let ended = run(&url, "T", &SystemClock::new(), Timing::default(), true, &tx, &AtomicBool::new(false));
    assert!(matches!(ended, Ended::Connect(_)), "{ended:?}");
    assert!(started.elapsed() < Duration::from_secs(12));
}

// ── where a ticket may be presented ──

const API: &str = "https://api.shikshacom.com/api/sessions/collaboration/v1";

#[test]
fn a_ticket_goes_only_to_wss_on_the_api_host() {
    assert_eq!(check_ws_url("wss://api.shikshacom.com/ws/collaboration/v1/", API, false), Ok(()));
    assert_eq!(check_ws_url("wss://API.shikshacom.com/ws/", API, false), Ok(()), "host case");
    assert_eq!(check_ws_url("wss://evil.example/ws/", API, false), Err(UrlError::Host));
    assert_eq!(check_ws_url("wss://api.shikshacom.com.evil.example/ws/", API, false), Err(UrlError::Host));
    assert_eq!(check_ws_url("ws://api.shikshacom.com/ws/", API, false), Err(UrlError::Scheme));
    assert_eq!(check_ws_url("https://api.shikshacom.com/ws/", API, false), Err(UrlError::Scheme));
    assert_eq!(check_ws_url("ws://api.shikshacom.com/ws/", API, true), Ok(()), "dev switch");
    assert_eq!(check_ws_url("not a url", API, false), Err(UrlError::Unparseable));
}
