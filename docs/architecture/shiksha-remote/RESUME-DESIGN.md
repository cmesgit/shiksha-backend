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

## Proven end to end on Linux (2026-12-05)

`E2E_SCENARIO=resume python e2e/run_linux.py` — real backend, real LiveKit, the `live_companion`
example with scripted consent (no native dialog). **40 checks**, in order: the owner pauses from
the browser → the companion **holds** it (no terminate; the server still reports `paused`) → the
controller is told `owner_paused` → the owner asks to resume (grant stays `paused`) → the
heartbeat lists the grant in `resume_grants` → `ready_from` accepts it as a resume → the device
resumes through `/resume/` → **new epoch** → the controller gets a fresh challenge → input flows
again → owner terminate ends it with no input after. Passed 3 of 4 consecutive runs.

🔴 **The one failure in four is not the resume path.** It is an older harness race that exists
without any of this work (4 failures in ~10 baseline `owner` runs, with and without these changes):
the controller's first reliable packets arrive before the companion accepts them, so the companion
logs `reliable sequence gap: got N, expected 1` and ends the grant before any pause. Unexplained;
worth a look separately.

Things the run found:
* **`binding_stale` is the harness going quiet, not a product bug.** A browser binding lives 6 s
  and real browsers renew it every 2 s. `run_linux.py` did not, which only mattered once a run got
  long enough (a held pause). It now renews both bindings, **for the resume scenario only**, so
  the other scenarios behave exactly as before. This is the cause of the "`binding_stale` did not
  reproduce, unexplained" note in `BROWSER-DRIVE-2026-12-04.md`.
* **`activate_grant` swallowed the server's refusal reason** (every 4xx read as `ServerRefused`).
  It now logs `activation refused by the server: <status> <code>: <detail>`.

## Mutation sweep (2026-12-05, Linux, done)

Two sweeps, each mutation applied by hand-rolled script, tests run, file restored from git
(tree verified clean afterwards). **Round 1: 23 mutations — 17 killed, 1 build-break, 5 survived.**
The survivors were real findings, fixed in `tests:` commit after `58858e3`:
* *Hold lasts forever* survived because the lapse test advanced the clock by `PAUSE_HOLD_MS`
  itself, so a wrong constant moved the test with it. Now literal times (10 s / 54 s / 56 s) and an
  assertion that the hold is shorter than the server's 60 s.
* *`held_grant` ignores expiry* and *`tick` never expires the hold* each hid behind the other (the
  lapse is enforced twice). `held_grant`'s read-time expiry now has its own test (clock advanced,
  no tick). `tick`'s clearing is hygiene and is left as defence in depth.
* *`handle_grant` prompts for a pause it does not hold* survived because that guard lived in
  `control.rs`, which only compiles against the Windows dialog kit. It is now the pure
  `request::require_held_for_resume` with tests.
* *Activation ignores the resume flag* survived and is **not a bug**: the server's `/activate/` and
  `/resume/` are the same transition (`approved|paused → active`), so the flag only chooses the
  contract's path name.

**Round 2 (after the fixes): 8 mutations — 7 killed, 1 survived.** The survivor is *`control.rs`
skips the guard entirely*: the call site cannot be exercised without the native `GrantKit`.
**Only the Windows run covers it** — see the checklist item "restart the companion while a pause is
held".

## The first-packet flake — what is ruled out (still unexplained)

`run_linux.py` fails ~1 run in 4 with `reliable sequence gap: got N, expected 1` before any pause.
Read from the committed core code, **not** the cause: the `Ready` status and first challenge are
emitted at the exact moment the core becomes ready, so packets sent after `ready` are not dropped by
the first-lease `NotYet` branch; a refused packet *consumes* its sequence number, so a stale
challenge or bad validation would not leave a gap; a wrong epoch or sender would also affect the
later packets that do get through. Remaining suspects: the packet being lost or reordered before it
reaches the core (the `livekit` pump / data-channel delivery), which no core test can see. A next
step is logging in the pump's receive path, not more reading of the core.

## Left

* **Windows verification** of the real native dialog, below. **2026-12-07/08: done, all 10 rows (row 8 via a lapsed hold, 2026-12-08)**
  ([evidence](evidence/resume-windows-2026-12-07.md)); only the restart-then-Resume row (the
  `control.rs` guard's call site) is still unproven end to end. It also settled the "log-line
  mystery": `grant …: not approved (…)` does print — the earlier runs just lost stderr.
* **`ControlStatusBar.jsx`** — DONE 2026-12-08: `PAUSE_SUPPORTED` is `true` (shared `879aa08`). Originally: flip `PAUSE_SUPPORTED` only after that, and make "Resume" say a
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
