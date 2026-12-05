# Resume — what exists, what was added, what is left

Written 2026-12-05. Context: `BROWSER-DRIVE-2026-12-04.md` finding 6. Today a pause
**ends** control (`user_stop` / `revoked`) and the owner's UI offers no Pause or Resume
(`PAUSE_SUPPORTED = false` in `ControlStatusBar.jsx`). Trust `git log` over this page.

## Already on the server (no change needed)

* `grants.pause` — `active → paused`, bumps the epoch, `paused_until = now + 60 s`.
* `POST grants/{id}/resume-intent/` (browser, target only) — grant **stays paused**, opens a
  30 s `resume_intent_expires_at` window.
* `issue_consent_nonce` — on a paused grant it refuses (`resume_intent_required`, 409)
  unless that window is open.
* `POST grants/{id}/resume/` — the same `activate` transition as first approval:
  needs the consent nonce, current `capture_generation`, and `local_confirm`; returns a
  fresh activation JWT and lease. `paused → active` is a legal transition.

So **no browser-only resume exists and none should be added.**

## Added 2026-12-05 (backend, tested)

The device had no way to *hear* about a resume intent: the heartbeat reply listed only
`approved_grants`. It now also carries **`resume_grants`** — paused grants on this host
binding and device whose intent window is still open
(`grants.resume_intent_grant_ids_for_host`, `host_binding_views.heartbeat`,
`contracts/build_openapi.py` → `openapi.yaml`). It informs only: the nonce and `activate`
still refuse without a live intent and a physical confirmation. Six tests in
`tests_collaboration_approved_grants.py`.

## Left — the companion (Rust, security-sensitive, needs Windows to prove)

1. **`transport/src/share.rs`** — parse `resume_grants` exactly like `approved_grants`
   (`approved_grants()` at ~line 203 sanitises and bounds it; copy that, with its test).
2. **A held state in `core/src/companion.rs`.** Today `TransportEvent::ServerPaused` calls
   `end(StopReason::OwnerPaused)` (~line 732). Resume needs it to **close the input gate and
   stop injecting but keep the grant**, with a local deadline equal to the 60 s hold. While
   held: no input, no lease renewal (a renewal on a paused grant is `409 not_active`, which
   is what used to read as "authority gone"), capture stays published. Hold expiry, a Stop
   chord, any physical input (`local_activity`), a capture change or a session lock must
   still end it — the existing end-paths all have to be re-checked against the new state.
3. **`app/src/coordinator.rs` + `control.rs`** — when an id arrives in `resume_grants`, run
   the same path as a new approval: `get_grant` → the **native consent dialog, identical to
   first approval** (no shorter dwell, no pre-ticked answer) → activate. The activation
   call must hit `/resume/`, with a fresh lease nonce, and the core must adopt the **new
   epoch** from the reply.
4. **`ControlStatusBar.jsx`** — flip `PAUSE_SUPPORTED` only after 1–3 are verified, and make
   "Resume" say a confirmation will appear on the owner's computer.

## What must be verified on Windows (not provable here)

* Pause → hold: the cursor stops, the owner can still Stop, and the grant is `paused`, not
  `failed`.
* Resume intent → native dialog appears; **answered early or dismissed** ends it cleanly and
  says why (`local_stop`, shown by the ended notice); answered after the dwell resumes with a
  new epoch and input lands again.
* The hold lapsing at 60 s ends the grant as `expired`.
* A physical key/mouse event during the hold ends it, and the resume dialog cannot be
  approved by the input it caused.

🔴 Items 2 and 3 touch the local-input safety path. They want a human reviewer and a mutation
sweep (run it with `run_in_background`; see CLAUDE.md).
