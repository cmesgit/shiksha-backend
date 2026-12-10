//! Composition root.
//!
//! ## What works today
//! * `--pair`: pair this machine with an account (the owner confirms on the
//!   console — a **development stand-in** for the native consent UI, RC-014).
//! * default: restore the saved credentials and run the device worker (token
//!   refresh and device heartbeat) plus the watchdog tick. No room is joined.
//!
//! ## What does not exist yet
//! Sharing a display, joining a room and being controlled need the Windows
//! capture/input adapter (RC-013) and the native consent UI (RC-014). The only
//! input adapter wired in is [`RefusingAdapter`], which fails every call, so a
//! build that forgets to wire a real one injects nothing.
//!
//! Usage: `shiksha-companion --api-base <canonical url> [--pair] [--dev-http] [--trust-key <b64url>]...`
//! where `<canonical url>` is the server's `COLLABORATION_CANONICAL_URL`
//! including the route prefix, e.g.
//! `https://api.shikshacom.com/api/sessions/collaboration/v1`.
//!
//! Started with no arguments on Windows (a double-click), it opens its own window
//! instead (`gui.rs`): production server by default, pairing with a button.
//!
//! NOT YET COMPILED (see HANDOFF).

// A windowed program: no console window on a double-click. Started from a terminal with
// arguments it borrows that terminal's console (`attach_parent_console`).
#![cfg_attr(windows, windows_subsystem = "windows")]

// Not called yet: see the module docs for what is missing before it can be.
// The share/control flow uses Windows-only pieces (native dialogs, capture, the Stop chord).
#[cfg(windows)]
#[allow(dead_code)]
mod control;
#[cfg(windows)]
mod coordinator;
#[cfg(windows)]
mod gui;
mod offer;
mod pump;
#[cfg(windows)]
mod share;

#[cfg(not(windows))]
use std::io::{BufRead, Write};
use std::sync::atomic::AtomicBool;
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

use shiksha_companion_core::adapter::{AdapterError, InputAdapter, Release, ValidatedEvent};
use shiksha_companion_core::clock::{Mono, MonotonicClock, SystemClock};
use shiksha_companion_core::companion::{Companion, DeviceIdentity, InputOrigin, StopLatch};
use shiksha_companion_core::credentials::Credentials;
use shiksha_companion_core::dpop::{thumbprint, ClockOffset, ProofSigner};
use shiksha_companion_core::drivers::HeartbeatSchedule;
use shiksha_companion_core::secrets::{
    SecretStore, DEVICE_ID_NAME, REFRESH_INFLIGHT_NAME, REFRESH_NAME,
};
use shiksha_companion_platform_windows::app_window::{AppView, Phase};
use shiksha_companion_platform_windows::dpapi::DpapiStore;
#[cfg(windows)]
use shiksha_companion_platform_windows::display::{enumerate_displays, ensure_per_monitor_v2, virtual_desktop_bounds, Bounds, DisplayDescriptor};
// `supervise` and `HelperHealth` are platform-neutral; the rest is Windows-only.
use shiksha_companion_platform_windows::grant::supervise;
#[cfg(windows)]
use shiksha_companion_platform_windows::grant::{confirm_physical, GrantKit};
#[cfg(windows)]
use shiksha_companion_platform_windows::input::{Win32Sink, WindowsInput};
use shiksha_companion_platform_windows::watchdog::HelperHealth;
#[cfg(windows)]
use shiksha_companion_platform_windows::watchdog::{GuardedAdapter, PipeHoldSink};
use shiksha_companion_platform_windows::provenance::PhysicalState;
use shiksha_companion_transport::device_api::{ApiConfig, BaseCheck, DeviceApi, Proofs};
use shiksha_companion_transport::entropy::OsEntropy;
use shiksha_companion_transport::http::ReqwestHttp;
use shiksha_companion_transport::keys::{load_or_create, P256Key, Sha256Hasher};
use shiksha_companion_transport::runtime::{lock_driver, pair, DeviceWorker, PairingUi};
use shiksha_companion_transport::session::{lower, Driver};

const APP_VERSION: &str = env!("CARGO_PKG_VERSION");
const PROTOCOL: (u64, u64) = (1, 1);
const WATCHDOG_PERIOD: Duration = Duration::from_millis(50);
const WORKER_PERIOD: Duration = Duration::from_millis(500);
/// Device worker HTTP timeout. Long is fine: it never carries a lease.
const DEVICE_HTTP_TIMEOUT: Duration = Duration::from_secs(20);
/// Which server this computer was paired with. A refresh token is only ever sent back
/// to the server that issued it: a copy pointed at another server starts unpaired.
const PAIRED_BASE_NAME: &str = "paired-api-base-v1";

/// Where the window (if any) learns what is happening. Without a window it does nothing.
#[derive(Clone, Default)]
struct Status(Option<Arc<Mutex<AppView>>>);

impl Status {
    fn update(&self, f: impl FnOnce(&mut AppView)) {
        if let Some(v) = &self.0 {
            if let Ok(mut g) = v.lock() {
                f(&mut g);
            }
        }
    }
}

#[cfg(windows)]
type RealInput = GuardedAdapter<WindowsInput<Win32Sink, Arc<PhysicalState>>, PipeHoldSink>;

/// The one input adapter the companion owns. Failing closed is the point: if anything
/// the real adapter needs is missing, `Unavailable` refuses every call, so a machine
/// that cannot do this safely injects nothing.
enum AppInput {
    #[cfg(windows)]
    Real(RealInput),
    /// The only variant off Windows: there is no input adapter to build.
    Unavailable(&'static str),
}

impl InputAdapter for AppInput {
    fn supports_key(&self, code: &str) -> bool {
        match self {
            #[cfg(windows)]
            AppInput::Real(r) => r.supports_key(code),
            AppInput::Unavailable(_) => false,
        }
    }
    fn inject(&mut self, event: &ValidatedEvent) -> Result<(), AdapterError> {
        match self {
            #[cfg(windows)]
            AppInput::Real(r) => r.inject(event),
            AppInput::Unavailable(why) => Err(AdapterError(why)),
        }
    }
    fn release(&mut self, what: &Release) -> Result<(), AdapterError> {
        match self {
            #[cfg(windows)]
            AppInput::Real(r) => r.release(what),
            AppInput::Unavailable(_) => Ok(()),
        }
    }
    fn physically_held(&self, code: &str) -> bool {
        match self {
            #[cfg(windows)]
            AppInput::Real(r) => r.physically_held(code),
            AppInput::Unavailable(_) => false,
        }
    }
}

impl HelperHealth for AppInput {
    fn helper_lost(&mut self) -> bool {
        match self {
            #[cfg(windows)]
            AppInput::Real(r) => r.helper_lost(),
            AppInput::Unavailable(_) => false,
        }
    }
}

#[cfg(windows)]
impl AppInput {
    /// For the share flow, when the owner picks a display. Only between shares.
    #[allow(dead_code)]
    fn retarget(&mut self, display: DisplayDescriptor, virtual_desktop: Bounds) {
        if let AppInput::Real(r) = self {
            r.inner_mut().retarget(display, virtual_desktop);
        }
    }
}

#[cfg(not(windows))]
fn build_input(_physical: Arc<PhysicalState>) -> AppInput {
    AppInput::Unavailable("not_windows")
}

#[cfg(windows)]
fn build_input(physical: Arc<PhysicalState>) -> AppInput {
    // Pointer coordinates are only meaningful under per-monitor DPI awareness.
    if ensure_per_monitor_v2().is_err() {
        return AppInput::Unavailable("dpi_awareness");
    }
    let displays = match enumerate_displays() {
        Ok(d) if !d.is_empty() => d,
        _ => return AppInput::Unavailable("no_display"),
    };
    // A starting point only: the owner's choice at share time retargets it.
    let first = displays.iter().find(|d| d.primary).unwrap_or(&displays[0]).clone();
    // The cleanup helper lives next to this executable. No helper, no holds, no control.
    let helper = std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(|d| d.join("shiksha-companion-watchdog.exe")))
        .filter(|p| p.exists());
    let Some(helper) = helper else { return AppInput::Unavailable("no_helper") };
    let sink = match PipeHoldSink::spawn(&helper) {
        Ok(s) => s,
        Err(_) => return AppInput::Unavailable("helper_failed"),
    };
    AppInput::Real(GuardedAdapter::new(
        WindowsInput::new(Win32Sink, physical, first, virtual_desktop_bounds()),
        sink,
    ))
}

/// The startup line. It used to promise sharing and control whatever had been set up;
/// a release built without the watchdog said "accepts control" with control off
/// (found 2026-12-10).
fn running_line(shares: bool, control: bool) -> &'static str {
    match (shares, control) {
        (true, true) => "shiksha-companion running: refresh and heartbeat; shares its screen and accepts control when the owner asks.",
        (true, false) => "shiksha-companion running: refresh and heartbeat; shares its screen when the owner asks. Control is OFF (no --trust-key).",
        (false, _) => "shiksha-companion running: refresh and heartbeat only. Screen sharing and control are OFF (see the message above).",
    }
}

#[cfg(test)]
mod running_line_tests {
    use super::running_line;

    #[test]
    fn says_control_is_off_unless_it_is_really_on() {
        assert!(running_line(true, true).contains("accepts control"));
        for (shares, control) in [(true, false), (false, false), (false, true)] {
            let line = running_line(shares, control);
            assert!(!line.contains("accepts control"), "{line}");
            assert!(line.contains("OFF"), "{line}");
        }
        assert!(!running_line(false, false).contains("shares its screen when"));
    }
}

/// Console consent, **for development only**. A keyboard answer on the console
/// is reported as physical, which is a promise the console cannot keep: a script
/// can type it. RC-014 replaces this with a native dialog whose provenance the
/// Windows adapter can actually check.
#[cfg(not(windows))]
struct ConsoleUi;

#[cfg(not(windows))]
impl PairingUi for ConsoleUi {
    fn show_code(&mut self, user_code: &str) {
        println!("\nOn a signed-in browser, open Shiksha settings > Devices and enter this code:\n\n    {user_code}\n");
        println!("Waiting for you to enter it...");
    }

    fn ask_owner(&mut self, account: &str, phrase: &str) -> (InputOrigin, bool) {
        println!("\nThe browser says this is account: {account}");
        println!("Verification phrase: {phrase}");
        print!("Does the browser show the same phrase? Pair this computer? [y/N] ");
        let _ = std::io::stdout().flush();
        let mut line = String::new();
        let _ = std::io::stdin().lock().read_line(&mut line);
        (InputOrigin::Physical, matches!(line.trim(), "y" | "Y" | "yes"))
    }
}

/// The pairing confirmation on Windows: a native dialog that only a real person can answer
/// (the same rules as every consent dialog: Deny by default, a dwell before Allow, physical
/// input only, deny on timeout). Anything that goes wrong is a "no". The code the owner types
/// into their browser is still printed, since the browser is where it is entered.
#[cfg(windows)]
struct NativeUi {
    physical: Arc<PhysicalState>,
    clock: SystemClock,
    status: Status,
}

#[cfg(windows)]
impl PairingUi for NativeUi {
    fn show_code(&mut self, user_code: &str) {
        let code = user_code.to_string();
        self.status.update(|v| v.phase = Phase::Pairing { code: Some(code) });
        println!("\nOn a signed-in browser, open Shiksha settings > Devices and enter this code:\n\n    {user_code}\n");
        println!("Waiting for you to enter it...");
    }

    fn ask_owner(&mut self, account: &str, phrase: &str) -> (InputOrigin, bool) {
        let lines = shiksha_companion_core::consent::pairing_copy(account, phrase);
        match confirm_physical(self.clock, self.physical.clone(), "Pair this computer?".to_string(), lines) {
            // `confirm_physical` returns Ok only for a physical Allow, so this origin is true.
            Ok(()) => (InputOrigin::Physical, true),
            Err(e) => {
                eprintln!("Pairing was not confirmed: {e:?}");
                (InputOrigin::Physical, false)
            }
        }
    }
}

struct Args {
    api_base: String,
    pair: bool,
    dev_http: bool,
    /// Raw Ed25519 public keys (unpadded base64url) the server signs tickets and leases with.
    trust_keys: Vec<String>,
}

fn parse_args() -> Result<Args, String> {
    let mut a = Args { api_base: String::new(), pair: false, dev_http: false, trust_keys: Vec::new() };
    let mut it = std::env::args().skip(1);
    while let Some(x) = it.next() {
        match x.as_str() {
            "--api-base" => a.api_base = it.next().ok_or("--api-base needs a value")?,
            "--pair" => a.pair = true,
            "--dev-http" => a.dev_http = true,
            "--trust-key" => a.trust_keys.push(it.next().ok_or("--trust-key needs a value")?),
            other => return Err(format!("unknown argument: {other}")),
        }
    }
    if a.api_base.is_empty() {
        return Err("--api-base is required".into());
    }
    Ok(a)
}

fn unix_now() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

fn make_api(
    base: &str,
    secret: &[u8],
    https_only: bool,
    timeout: Duration,
) -> Result<DeviceApi<ReqwestHttp>, String> {
    let key = P256Key::from_secret_bytes(secret).map_err(|e| format!("device key: {e:?}"))?;
    let http = ReqwestHttp::new(https_only, timeout)?;
    Ok(DeviceApi::new(
        ApiConfig { canonical_base: base.to_string() },
        http,
        Proofs {
            signer: Box::new(key),
            hasher: Box::new(Sha256Hasher),
            entropy: Box::new(OsEntropy),
            offset: ClockOffset::default(),
        },
        Box::new(unix_now),
    ))
}

fn main() {
    // Windows, no arguments: a person double-clicked it. Open the window.
    #[cfg(windows)]
    if std::env::args().len() <= 1 {
        gui::run();
    }
    #[cfg(windows)]
    shiksha_companion_platform_windows::app_window::attach_parent_console();
    if let Err(e) = run() {
        eprintln!("shiksha-companion: {e}");
        std::process::exit(1);
    }
}

/// What every mode needs: the arguments, the secret store and this device's key.
struct Ctx {
    args: Args,
    store: DpapiStore,
    key: P256Key,
    clock: SystemClock,
}

impl Ctx {
    fn open(args: Args) -> Result<Self, String> {
        let store = DpapiStore::open_default().map_err(|e| format!("secret store: {}", e.0))?;
        let key = load_or_create(&store).map_err(|e| format!("device key: {e:?}"))?;
        // one clock, copied: Mono values are shared
        Ok(Ctx { args, store, key, clock: SystemClock::new() })
    }

    /// The saved pairing, if there is one for this server. `strict`: a pairing that does not
    /// record its server counts as absent (the window always is; the command line keeps
    /// older pairings working).
    fn pairing(&self, strict: bool) -> Result<Option<(String, String)>, String> {
        let base = read_string(&self.store, PAIRED_BASE_NAME)?;
        match base {
            Some(b) if b != self.args.api_base => return Ok(None),
            None if strict => return Ok(None),
            _ => {}
        }
        match (read_string(&self.store, DEVICE_ID_NAME)?, read_string(&self.store, REFRESH_NAME)?) {
            (Some(d), Some(r)) => Ok(Some((d, r))),
            _ => Ok(None),
        }
    }
}

fn run() -> Result<(), String> {
    let ctx = Ctx::open(parse_args()?)?;
    if ctx.args.pair {
        let lasting = pair_now(&ctx, &Status::default())?;
        match lasting {
            None => println!("\nPaired."),
            Some(why) => println!("\nPaired, but this will not last: {why}. Pair again."),
        }
        return Ok(());
    }
    run_device(ctx, Status::default())
}

/// Pair this computer. `Ok(Some(why))` means it paired but will not last.
fn pair_now(ctx: &Ctx, status: &Status) -> Result<Option<String>, String> {
    let https_only = !ctx.args.dev_http;
    let mut api = make_api(&ctx.args.api_base, &ctx.key.secret_bytes(), https_only, DEVICE_HTTP_TIMEOUT)?;
    // Windows: a native confirmation a script cannot answer. Elsewhere only the console
    // stand-in exists (development only; see its docs).
    #[cfg(windows)]
    let mut ui = NativeUi { physical: Arc::new(PhysicalState::new()), clock: ctx.clock, status: status.clone() };
    #[cfg(not(windows))]
    let mut ui = {
        let _ = status;
        ConsoleUi
    };
    let creds = pair(
        &mut api,
        &ctx.clock,
        &mut ui,
        &ctx.store,
        &hostname(),
        "windows",
        std::env::consts::ARCH,
        APP_VERSION,
    )
    .map_err(|e| format!("pairing did not complete: {e:?}"))?;
    ctx.store
        .put(PAIRED_BASE_NAME, ctx.args.api_base.as_bytes())
        .map_err(|e| format!("saving the pairing: {}", e.0))?;
    Ok(creds.needs_pairing().map(|why| format!("{why:?}")))
}

/// The normal run: restore the pairing and serve until something ends it.
fn run_device(ctx: Ctx, status: Status) -> Result<(), String> {
    let windowed = status.0.is_some();
    let (args, clock) = (&ctx.args, ctx.clock);
    let secret = ctx.key.secret_bytes();
    let https_only = !args.dev_http;
    let (device_id, refresh) = ctx
        .pairing(windowed)?
        .ok_or("this computer is not paired; run with --pair")?;
    // Before anything can spend the refresh token, make sure the base URL is this API.
    match make_api(&args.api_base, &secret, https_only, DEVICE_HTTP_TIMEOUT)?.check_base() {
        BaseCheck::Ok => {}
        BaseCheck::NotThisApi { status } => {
            return Err(format!(
                "{} is not the Shiksha collaboration API (it answered HTTP {status}). Check --api-base: it should end in /api/sessions/collaboration/v1. Nothing was sent and this computer is still paired.",
                args.api_base
            ))
        }
        BaseCheck::Unreachable(why) => {
            eprintln!("Shiksha is not reachable yet ({why}); starting anyway and retrying.")
        }
    }

    let (store, key) = (ctx.store, ctx.key);
    // A marker means the previous run died mid-refresh: the outcome is unknown.
    let in_flight = store.get(REFRESH_INFLIGHT_NAME).map_err(|e| e.0.to_string())?.is_some();
    let own_device_id = device_id.clone();
    let creds = Arc::new(Mutex::new(Credentials::restored(device_id, refresh, in_flight, clock.now())));

    // Print the thumbprint so an operator can match it to the account's device list.
    let (x, y) = key.public_xy();
    let own_thumbprint = thumbprint(&Sha256Hasher, &x, &y);
    println!("device key thumbprint: {own_thumbprint}");

    let latch = StopLatch::new();
    // Held-modifier state, shared by the input monitor and (later) the adapter.
    let physical = Arc::new(PhysicalState::new());
    // The physical Stop chord. Without it there is no emergency Stop, so the
    // companion is told so and nothing may ever activate (core enforces it).
    // The chord is Win32-only (RegisterHotKey); off Windows there is no
    // implementation to call, so the companion always runs with it absent.
    #[cfg(windows)]
    let kit = match GrantKit::new(latch.clone(), physical.clone()) {
        Ok(k) => {
            println!("Emergency Stop: {}", k.stop_shortcut());
            let sc = k.stop_shortcut().to_string();
            status.update(|v| v.stop_shortcut = sc);
            Some(k)
        }
        Err(e) => {
            eprintln!("Emergency Stop chord unavailable ({e:?}): remote control will not be offered.");
            None
        }
    };
    #[cfg(windows)]
    let kit = kit.map(Arc::new);
    #[cfg(not(windows))]
    let kit: Option<()> = {
        let _ = &physical; // only the Windows chord above consumes it
        eprintln!("Emergency Stop chord unavailable (not running on Windows): remote control will not be offered.");
        None
    };
    let input = build_input(physical.clone());
    let input_ok = !matches!(input, AppInput::Unavailable(_));
    if let AppInput::Unavailable(why) = &input {
        eprintln!("Input adapter unavailable ({why}): remote control will not be offered.");
    }
    let mut companion = Companion::new(
        input,
        clock,
        OsEntropy,
        latch,
        // The core compares every ticket and lease against this: an empty identity would refuse
        // every activation as "wrong device" (found by the first end-to-end run).
        DeviceIdentity { device_id: own_device_id, key_thumbprint: own_thumbprint },
    );
    // Stop is only "ready" if there is also something safe to stop: a real adapter with
    // its cleanup helper. Core refuses every activation while this is false.
    companion.set_emergency_stop_ready(kit.is_some() && input_ok);
    let driver = Arc::new(Mutex::new(Driver::new(companion)));

    // Where the core's outputs go: packets to the room (only while sharing), revoke
    // notices to a thread that tells the server.
    let outbox = pump::new_slot();
    let revoke_tx = {
        let (base, sec) = (args.api_base.clone(), secret.clone());
        pump::spawn_revoker(
            move || make_api(&base, &sec, https_only, DEVICE_HTTP_TIMEOUT),
            creds.clone(),
            clock,
        )?
    };

    // Watchdog: independent of every network thread. It also notices the Stop
    // chord when no grant guard is polling (the latch is already closed; this
    // only runs the cleanup, and is idempotent with the guard's own poll).
    {
        let driver = driver.clone();
        let (outbox, revoke_tx) = (outbox.clone(), revoke_tx.clone());
        let kit = kit.clone();
        thread::Builder::new()
            .name("watchdog".into())
            .spawn(move || {
                // Reported once: the core also blocks new activations after it.
                #[allow(unused_mut, unused_variables)]
                let mut chord_lost_reported = false;
                loop {
                thread::sleep(WATCHDOG_PERIOD);
                let mut d = lock_driver(&driver);
                let mut fx = d.tick();
                // A dead cleanup helper ends the grant, which releases every held key.
                fx.extend(lower(supervise(d.companion_mut())));
                // Keeps `kit` referenced when the Windows-only check below is
                // compiled out, so the closure still needs to capture it.
                let _ = &kit;
                #[cfg(windows)]
                if kit.as_ref().map_or(false, |k| k.take_chord_idle()) {
                    fx.extend(lower(d.companion_mut().sync_after_latch_stop()));
                }
                // A dead chord means no emergency Stop: end the grant and refuse new ones.
                #[cfg(windows)]
                if !chord_lost_reported && kit.as_ref().map_or(false, |k| !k.chord_alive()) {
                    chord_lost_reported = true;
                    eprintln!("The Stop chord is no longer registered: remote control is withdrawn.");
                    fx.extend(lower(
                        d.companion_mut().on_transport(shiksha_companion_core::companion::TransportEvent::EmergencyStopLost),
                    ));
                }
                drop(d);
                // Status to the room (if one is joined) and revoke notices to the server:
                // before this, every output here was thrown away.
                pump::route(fx, &outbox, &revoke_tx);
                }
            })
            .map_err(|e| e.to_string())?;
    }

    let sharing_flag = Arc::new(AtomicBool::new(false));
    let disabled = Arc::new(AtomicBool::new(false));
    let pending: shiksha_companion_transport::runtime::SharedPending = Arc::new(Mutex::new(None));
    let mut worker = DeviceWorker {
        api: make_api(&args.api_base, &secret, https_only, DEVICE_HTTP_TIMEOUT)?,
        creds: creds.clone(),
        store: Arc::new(store),
        clock: Box::new(clock),
        heartbeat: HeartbeatSchedule::new(Mono(0)),
        app_version: APP_VERSION.to_string(),
        protocol: PROTOCOL,
        sharing: sharing_flag.clone(),
        disabled: disabled.clone(),
        pending_host_binding: pending.clone(),
    };

    // The server's signing keys, pinned. Without one the companion cannot verify an
    // activation ticket or a lease, so it shares but offers no control.
    let trust = {
        let mut root = shiksha_companion_transport::jwt::TrustRoot::new();
        for k in &args.trust_keys {
            let pk = shiksha_companion_transport::jwt::public_key_from_b64url(k)
                .ok_or("--trust-key must be a raw 32-byte Ed25519 public key in unpadded base64url")?;
            let kid = root.pin_derived(pk).map_err(|e| format!("--trust-key rejected: {e:?}"))?;
            println!("Pinned server signing key {kid}");
        }
        if args.trust_keys.is_empty() {
            eprintln!("No --trust-key given: this computer can share its screen but will not accept control.");
            None
        } else {
            Some(Arc::new(root))
        }
    };

    // The coordinator: turns an owner's request to share into a share. Windows only, and
    // only if there is an emergency Stop and a safe input adapter to go with it.
    #[cfg(windows)]
    if let Some(kit) = kit.clone() {
        if input_ok {
            let rt = Arc::new(
                tokio::runtime::Builder::new_multi_thread()
                    .worker_threads(2)
                    .enable_all()
                    .build()
                    .map_err(|e| e.to_string())?,
            );
            let (base, sec) = (args.api_base.clone(), secret.clone());
            coordinator::spawn(coordinator::Coordinator {
                rt,
                driver: driver.clone(),
                kit,
                creds: creds.clone(),
                clock,
                pending: pending.clone(),
                slot: outbox.clone(),
                revoke: revoke_tx.clone(),
                make_api: Arc::new(move |timeout| make_api(&base, &sec, https_only, timeout)),
                trust: trust.clone(),
                sharing_flag: sharing_flag.clone(),
                disabled: disabled.clone(),
            })?;
        }
    }

    // Say what was actually set up. The coordinator (sharing) only starts on Windows with
    // the Stop chord and a safe input adapter; control also needs a pinned key.
    let shares = cfg!(windows) && kit.is_some() && input_ok;
    let control = shares && trust.is_some();
    println!("{}", running_line(shares, control));
    loop {
        let sharing = sharing_flag.load(std::sync::atomic::Ordering::SeqCst);
        status.update(|v| v.phase = Phase::Running { control, sharing });
        worker.step();
        if let Some(why) = creds.lock().ok().and_then(|c| c.needs_pairing().cloned()) {
            return Err(format!("credentials are no longer usable ({why:?}); run with --pair"));
        }
        thread::sleep(WORKER_PERIOD);
    }
}

fn read_string(store: &dyn SecretStore, name: &str) -> Result<Option<String>, String> {
    match store.get(name).map_err(|e| format!("{name}: {}", e.0))? {
        Some(b) => String::from_utf8(b).map(Some).map_err(|_| format!("{name}: not text")),
        None => Ok(None),
    }
}

fn hostname() -> String {
    // Shown to the owner in their device list. Never sent anywhere else.
    std::env::var("COMPUTERNAME").unwrap_or_else(|_| "Windows computer".to_string())
}
