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
//! 🔴 Nothing calls [`handle_grant`] yet. The trigger is a `grant.changed` WSS event
//! from the device channel (`ws-ticket` with `host_binding_id`), and the companion has
//! no WebSocket client. Also: `Context::recording` can only be `Unknown` today because
//! the grant carries no recording indicator, so the consent dialog refuses to open and
//! no request can succeed until the contract supplies one. Never run end to end; the
//! consent window and the activation call are each tested separately, not together.

use shiksha_companion_core::adapter::InputAdapter;
use shiksha_companion_core::clock::{Entropy, MonotonicClock};
use shiksha_companion_platform_windows::grant::{AskError, GrantGuard, GrantKit};
use shiksha_companion_transport::device_api::{ApiError, DeviceApi};
use shiksha_companion_transport::http::Http;
use shiksha_companion_transport::jwt::TrustRoot;
use shiksha_companion_transport::request::{ready_from, Context, NotReady};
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

    // A dialog opened under a live grant could be answered by the input it asks about.
    let grant_active = lock_driver(driver).companion().is_controlled();
    let approved = match kit.ask(clock, ready.prompt.clone(), grant_active) {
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
