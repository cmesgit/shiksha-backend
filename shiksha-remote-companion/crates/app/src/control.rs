//! One control request, from "the server says it is approved" to "the grant is live".
//!
//! ```text
//! grant id -> get_grant -> ready_from -> GrantKit::ask (native consent) -> activate_grant
//!          -> GrantGuard::arm -> caller polls the guard and calls grant::apply / supervise
//! ```
//!
//! Every rule lives elsewhere (core's gate and dialog, transport's activation); this
//! only joins them in a fixed order so no step can be skipped.
//!
//! ⚠ **This paragraph used to say "nothing calls `handle_grant` yet". That is no longer
//! true, and believing it cost a reviewer an afternoon.** `coordinator.rs` calls it for
//! every id in the host-binding heartbeat's `approved_grants`, and on `Outcome::Active`
//! hands off to `run_grant`, which runs a real `LeaseWorker`. There is no WSS trigger and
//! there does not need to be: the 2 s heartbeat reply is how a device learns of an
//! approval (there is no device notification socket). `Context::recording` is supplied
//! too — the grant carries the OD-03 policy, and a live run observes
//! `recording: "off", broadcast: false`.
//!
//! Proven end to end on real Windows hardware, and on Linux with no Windows code at all by
//! `e2e/run_linux.py` + the `live_companion` example (pairing through activation, input
//! injected through the core, and every ending).

use shiksha_companion_core::adapter::InputAdapter;
use shiksha_companion_core::clock::{Entropy, MonotonicClock};
use shiksha_companion_platform_windows::grant::{AskError, GrantGuard, GrantKit};
use shiksha_companion_transport::device_api::{ApiError, DeviceApi};
use shiksha_companion_transport::http::Http;
use shiksha_companion_transport::jwt::TrustRoot;
use shiksha_companion_transport::request::{ready_from, require_held_for_resume, Context, NotReady};
use shiksha_companion_transport::runtime::{activate_grant, lock_driver, ActivateError, ActivateParams, SharedDriver};
use shiksha_companion_transport::session::Effects;

/// What happened to one request.
pub enum Outcome {
    /// Live. Poll the guard; send the effects (ready + first challenge) to the room.
    Active { guard: GrantGuard, effects: Effects },
    /// The server's record is not something to ask the owner about.
    NotReady(NotReady),
    /// The owner said no, or it timed out, or the dialog refused to open. Nothing was
    /// activated; the server was told (best effort).
    NotApproved(AskError),
    /// The owner said yes but activation failed. The indicator is gone and nothing is live.
    ActivationFailed(ActivateError),
    /// Could not read the grant.
    Api(ApiError),
}

#[allow(clippy::too_many_arguments)]
pub fn handle_grant<H, A, C, E>(
    api: &mut DeviceApi<H>,
    driver: &SharedDriver<A, C, E>,
    trust: &TrustRoot,
    kit: &GrantKit,
    clock: C,
    access: &str,
    fresh_access: &dyn Fn() -> Option<String>,
    grant_id: &str,
    ctx: Context,
    wall_now_unix: i64,
) -> Outcome
where
    H: Http,
    A: InputAdapter,
    C: MonotonicClock + Copy + 'static,
    E: Entropy,
{
    let grant = match api.get_grant(access, grant_id) {
        Ok(g) => g,
        Err(e) => return Outcome::Api(e),
    };
    let ready = match ready_from(&grant, ctx) {
        Ok(r) => r,
        Err(n) => return Outcome::NotReady(n),
    };
    // A resume is only for a pause this companion itself saw and is still holding. Anything
    // else (a restart, a lapsed hold, another grant) is not asked about: the server's say-so
    // that a grant is paused with an intent is not, on its own, a reason to open a dialog.
    if let Err(n) = require_held_for_resume(&ready, lock_driver(driver).companion().held_grant()) {
        return Outcome::NotReady(n);
    }

    // A dialog opened under a live grant could be answered by the input it asks about.
    let grant_active = lock_driver(driver).companion().is_controlled();
    let approved = kit.ask(clock, ready.prompt.clone(), grant_active);

    // 🔴 Read the token again: the dialog waits for a person, and a refresh while it was open
    // rotates the device's credentials, which kills every older access token at once
    // (`device_token_stale`). Found in the real-browser run, 2026-12-09: an owner who took
    // ~20 s to answer had their Allow refused.
    let access_now = fresh_access();
    let access = access_now.as_deref().unwrap_or(access);

    let approved = match approved {
        Ok(a) => a,
        Err(e) => {
            // Tell the server we are not doing this. Best effort: it also expires on
            // its own, and the failure to tell must not look like consent.
            let _ = api.terminate(access, &ready.grant_id, "local_stop", ready.version);
            return Outcome::NotApproved(e);
        }
    };

    // The owner's physical Allow, with exactly the capabilities they saw.
    let result = activate_grant(
        api,
        driver,
        &clock,
        trust,
        approved.decision.origin,
        ActivateParams {
            access_token: access,
            grant_id: &ready.grant_id,
            consent_nonce: &ready.consent_nonce,
            expected_version: ready.version,
            capture_generation: ready.capture_generation,
            approved_capabilities: approved.decision.capabilities.clone(),
            wall_now_unix,
            resume: ready.resume,
        },
    );
    match result {
        Ok(effects) => {
            // Anything the owner did while answering, or while the request was in
            // flight, happened before input could be injected and must not end this.
            approved.guard.arm();
            Outcome::Active { guard: approved.guard, effects }
        }
        // Dropping the guard here removes the indicator: nothing is live.
        Err(e) => Outcome::ActivationFailed(e),
    }
}
