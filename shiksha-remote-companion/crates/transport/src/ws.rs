//! Blocking WebSocket worker for the device notification channel.
//!
//! One connection, one ticket: a ticket is single-use and lives 30 s, so a connection
//! that ends is replaced by a **new** `ws-ticket` call, never a retry of the old frame.
//! This module only moves frames; every rule about what they mean is in
//! [`crate::notify`].
//!
//! TLS is built explicitly on `rustls` + `ring` with the OS trust store, the same stack
//! as the HTTP client (schools run TLS-inspecting proxies whose root is installed
//! system-wide). `ws://` is refused unless `allow_insecure` (development only).
//!
//! 🔴 The ticket and the server's `ws_url` are never logged.

use std::io;
use std::net::{TcpStream, ToSocketAddrs};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::Sender;
use std::sync::Arc;
use std::time::Duration;

use shiksha_companion_core::clock::MonotonicClock;
use tungstenite::client::IntoClientRequest;
use tungstenite::protocol::WebSocketConfig;
use tungstenite::stream::MaybeTlsStream;
use tungstenite::{client_tls_with_config, http::Uri, Connector, Error as WsError, Message};

use crate::notify::{authenticate_frame, ping_frame, Channel, Incoming, Tick, Timing, MAX_INBOUND_FRAME};

const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);
const READ_POLL: Duration = Duration::from_millis(200);

#[derive(Debug, PartialEq, Eq)]
pub enum UrlError {
    Unparseable,
    /// Must be `wss` (or `ws` with `allow_insecure`).
    Scheme,
    /// The server named a host other than the API's own. Refused: a ticket must only
    /// ever be presented to the origin that issued it.
    Host,
}

/// Is `ws_url`, as returned by the API, a place we may present a ticket?
pub fn check_ws_url(ws_url: &str, api_base: &str, allow_insecure: bool) -> Result<(), UrlError> {
    let ws: Uri = ws_url.parse().map_err(|_| UrlError::Unparseable)?;
    let api: Uri = api_base.parse().map_err(|_| UrlError::Unparseable)?;
    match ws.scheme_str() {
        Some("wss") => {}
        Some("ws") if allow_insecure => {}
        _ => return Err(UrlError::Scheme),
    }
    match (ws.host(), api.host()) {
        (Some(a), Some(b)) if a.eq_ignore_ascii_case(b) => Ok(()),
        _ => Err(UrlError::Host),
    }
}

#[derive(Debug, PartialEq, Eq)]
pub enum Ended {
    /// We were told to stop.
    Stopped,
    /// The server closed with this application code (4401 = ticket unknown, spent or
    /// expired, 4403 forbidden, 4429 rate, 4503 store unavailable, …).
    Closed(Option<u16>),
    /// Silence past the deadline, or the socket broke. Reconnect with a new ticket.
    Lost,
    /// The server broke the contract (binary frame, oversize, bad envelope).
    Protocol(&'static str),
    /// Could not connect or complete the handshake.
    Connect(String),
}

fn tls_connector() -> Result<Connector, String> {
    let mut roots = rustls::RootCertStore::empty();
    let native = rustls_native_certs::load_native_certs();
    for c in native.certs {
        // A root that does not parse is skipped, not fatal: the store may hold odd entries.
        let _ = roots.add(c);
    }
    if roots.is_empty() {
        return Err("no trusted roots".into());
    }
    let provider = Arc::new(rustls::crypto::ring::default_provider());
    let cfg = rustls::ClientConfig::builder_with_provider(provider)
        .with_safe_default_protocol_versions()
        .map_err(|e| e.to_string())?
        .with_root_certificates(roots)
        .with_no_client_auth();
    Ok(Connector::Rustls(Arc::new(cfg)))
}

fn set_read_timeout(s: &mut MaybeTlsStream<TcpStream>, d: Option<Duration>) {
    match s {
        MaybeTlsStream::Plain(t) => {
            let _ = t.set_read_timeout(d);
        }
        MaybeTlsStream::Rustls(t) => {
            let _ = t.get_ref().set_read_timeout(d);
        }
        _ => {}
    }
}

fn is_timeout(e: &WsError) -> bool {
    matches!(e, WsError::Io(io) if matches!(io.kind(), io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut))
}

/// Connect, authenticate, and forward notifications until the connection ends.
///
/// `tx` receives [`Incoming::Authenticated`] and [`Incoming::Change`] only. If the
/// receiver is gone the worker stops (`Stopped`).
pub fn run(
    ws_url: &str,
    ticket: &str,
    clock: &dyn MonotonicClock,
    timing: Timing,
    allow_insecure: bool,
    tx: &Sender<Incoming>,
    stop: &AtomicBool,
) -> Ended {
    let uri: Uri = match ws_url.parse() {
        Ok(u) => u,
        Err(_) => return Ended::Connect("bad_url".into()),
    };
    let secure = uri.scheme_str() == Some("wss");
    if !secure && !(allow_insecure && uri.scheme_str() == Some("ws")) {
        return Ended::Connect("insecure_scheme".into());
    }
    let Some(host) = uri.host() else { return Ended::Connect("no_host".into()) };
    let port = uri.port_u16().unwrap_or(if secure { 443 } else { 80 });

    let addr = match (host, port).to_socket_addrs().ok().and_then(|mut a| a.next()) {
        Some(a) => a,
        None => return Ended::Connect("dns".into()),
    };
    let stream = match TcpStream::connect_timeout(&addr, CONNECT_TIMEOUT) {
        Ok(s) => s,
        Err(_) => return Ended::Connect("tcp".into()),
    };
    let _ = stream.set_nodelay(true);
    // A bounded handshake: a server that accepts and then says nothing must not hang us.
    let _ = stream.set_read_timeout(Some(CONNECT_TIMEOUT));
    let _ = stream.set_write_timeout(Some(CONNECT_TIMEOUT));

    let connector = if secure {
        match tls_connector() {
            Ok(c) => Some(c),
            Err(e) => return Ended::Connect(format!("tls: {e}")),
        }
    } else {
        Some(Connector::Plain)
    };
    let request = match ws_url.into_client_request() {
        Ok(r) => r,
        Err(_) => return Ended::Connect("bad_request".into()),
    };
    let cfg = WebSocketConfig::default()
        .max_message_size(Some(MAX_INBOUND_FRAME))
        .max_frame_size(Some(MAX_INBOUND_FRAME));
    let (mut socket, _resp) = match client_tls_with_config(request, stream, Some(cfg), connector) {
        Ok(x) => x,
        Err(_) => return Ended::Connect("handshake".into()),
    };
    set_read_timeout(socket.get_mut(), Some(READ_POLL));

    let mut chan = Channel::new(timing, clock.now());
    if socket.send(Message::text(authenticate_frame(ticket))).is_err() {
        return Ended::Lost;
    }

    loop {
        if stop.load(Ordering::SeqCst) {
            let _ = socket.close(None);
            return Ended::Stopped;
        }
        match chan.tick(clock.now()) {
            Tick::Nothing => {}
            Tick::Lost => return Ended::Lost,
            Tick::SendPing => {
                if socket.send(Message::text(ping_frame())).is_err() {
                    return Ended::Lost;
                }
            }
        }
        match socket.read() {
            Ok(Message::Text(t)) => match chan.on_text(clock.now(), t.as_str()) {
                Ok(Incoming::Ignored) | Ok(Incoming::Pong) => {}
                Ok(msg) => {
                    if tx.send(msg).is_err() {
                        return Ended::Stopped;
                    }
                }
                Err(_) => return Ended::Protocol("frame"),
            },
            // Control frames are answered by the library on the next read/flush.
            Ok(Message::Ping(_)) | Ok(Message::Pong(_)) => {}
            Ok(Message::Binary(_)) => return Ended::Protocol("binary"),
            Ok(Message::Close(frame)) => {
                return Ended::Closed(frame.map(|f| u16::from(f.code)));
            }
            Ok(Message::Frame(_)) => {}
            Err(e) if is_timeout(&e) => {}
            Err(WsError::ConnectionClosed) | Err(WsError::AlreadyClosed) => return Ended::Closed(None),
            Err(WsError::Capacity(_)) => return Ended::Protocol("too_large"),
            Err(_) => return Ended::Lost,
        }
    }
}
