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

## Done 2026-12-05 (companion, Linux-tested; not yet driven on Windows)

1. **`transport/src/share.rs`** — `resume_grants` parsed with the same sanitising and bound as
   `approved_grants`; `HeartbeatReply { approved, resume }` and `heartbeat_full`. `app/src/share.rs`
   keeps them and exposes `take_resume()`. Nothing consumes `take_resume()` yet (step 3).
2. **A held pause in `core/src/companion.rs`.** `TransportEvent::ServerPaused` used to end the
   grant, and the `RevokeToServer` it emitted is what turned a pause into a terminal grant. Now
   `hold_pause()` tears injection down exactly like any stop (gate closed first, queue
   discarded, keys released, controller told `owner_paused`) but **emits no terminate**, and
   remembers the grant for `PAUSE_HOLD_MS` = 55 s (server holds 60 s; shorter on purpose).
   `held_grant()` exposes it. Remembering authorises nothing: `activate()` is unchanged and
   still needs a physical origin and a fresh ticket. Eight tests in `core/tests/gate.rs`.
   * Every *other* ending still tells the server and forgets the hold.
   * A hold is discarded by: the owner's Stop, session lock, display change, account change,
     disconnect, emergency-stop loss, `ServerInactive`, the controller or companion leaving /
     changing SID, and the 55 s lapse.
   * 🔴 **Physical input does NOT discard a hold** (an earlier version of this note said it
     should). Clicking or pressing Allow on the resume dialog *is* physical input; discarding the
     hold on it would make Resume impossible. It still ends a *running* grant, as before.

Workspace: `cargo test --workspace` 417 passed, 0 failed (was 404).

3. **Wiring (done, Linux-tested with fakes).** `device_api.resume()` posts the same body to
   `grants/{id}/resume/`; `ActivateParams.resume` selects it; `ready_from` accepts `paused`
   (still demands the server's nonce, which it withholds without a live intent, and a matching
   capture generation, so a capture moved during the pause is refused) and reports
   `Ready.resume`. `control::handle_grant` refuses a resume the core is not holding
   (`NotReady::NotHeld`) before any dialog opens. `coordinator::keep` feeds `take_resume()` to
   the control thread with a 35 s per-grant cooldown (one prompt per 30 s intent window). The
   dialog is the **same** `kit.ask` as first approval: same dwell, same wording. A dismissed or
   early-answered dialog terminates the paused grant as `local_stop`, as it does for a first
   approval. `cargo test --workspace` 423 passed, 0 failed.

## Left

* **A full-stack Linux resume scenario.** `live_companion` has no lease-worker pause detection
  and `run_linux.py` has no pause/resume-intent step, so nothing yet exercises pause → hold →
  intent → resume against a real server end to end. It can be built with the fake input
  adapter and a scripted consent, and would prove the protocol before Windows is involved.
* **Windows verification** of the real native dialog, below.
* **`ControlStatusBar.jsx`** — flip `PAUSE_SUPPORTED` only after that, and make "Resume" say a
  confirmation will appear on the owner's computer.

## What must be verified on Windows (not provable here)

* Pause → hold: the cursor stops, the owner can still Stop, and the grant is `paused`, not
  `failed` (the server must no longer see a terminate after a pause).
* Resume intent → native dialog appears; **answered early or dismissed** ends it cleanly and
  says why (`local_stop`, shown by the ended notice); answered after the dwell resumes with a
  new epoch and input lands again.
* The hold lapsing ends the grant as `expired` on the server and the companion drops it first.
* The owner's Stop during a hold ends it for good.

🔴 Items 2 and 3 touch the local-input safety path. They want a human reviewer and a mutation
sweep (run it with `run_in_background`; see CLAUDE.md).
