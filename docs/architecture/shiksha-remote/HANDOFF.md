# REMOTE — Shiksha Remote handoff

> **Picking this up? Start with [HANDOFF-NEXT.md](HANDOFF-NEXT.md)** (current state, how to prove it, what is left, traps).

Everything another chat needs to continue the remote-control feature for
shikshacom.com. Written 21 November 2026.

Read [CLAUDE.md](CLAUDE.md) first for workspace facts (SSH, repo layout,
credentials, gotchas). This file is the project.

---

## 1. What is being built

A teacher or peer can **see and control another participant's desktop** from
inside an existing live session. Four parts:

| part | where | state |
|---|---|---|
| Django control plane — identity, consent, grants, leases | `shiksha-backend` | **done** |
| Browser UI — setup, consent dialog, status bar | `shared/` → 3 web apps | **done** |
| **Native companion — the app that captures and injects** | `shiksha-remote-companion/` | **core written (RC-012 part 1); tests not yet run** |
| Browser input engine — controller sends mouse/keys | not started | not started |

The companion is the thing that actually does the controlling. **Nothing
works without it.** The Rust in `rc003-spike/` and `rc003-livekit/` is
throwaway measurement code, not a starting point for it — Phase 0's rollback
is explicitly "delete isolated spike; keep documents/tests".

### The shape that matters

Two independent gates, and conflating them is the mistake to avoid:

1. **The server** decides who *may* ask and records consent.
2. **The companion** independently decides whether to *inject*, and only
   with a local physical confirmation on the controlled machine.

"No write to frontend state can open native gate." A browser can never start
control on its own, and `approved` is a deliberately separate state from
`active` for exactly this reason.

---

## 2. The spec pack is the source of truth

`shiksha-backend/docs/architecture/shiksha-remote/`

Reading order for a new contributor:

1. `README.md`
2. `task-dependency-graph.md` — the 31 tasks and what blocks what
3. `architecture-decisions.md` — ADRs **and** the open decisions (OD-01…)
4. `tasks/phase-N/RC-0NN.md` — the task you are doing
5. `evidence/` — what each completed task actually proved

Then the contracts, which no task may fork:
`api-contracts.md`, `realtime-event-contracts.md`,
`remote-control-protocol.md`, `permission-security-model.md`,
`frontend-ux-specification.md`, `security-test-plan.md` (T01–T24).

**Docs branches:** `docs/shiksha-remote-plan-on-dev` and
`docs/shiksha-remote-plan-on-main`. Evidence commits go to the `-on-dev` one.

---

## 3. Where the work stands

**RC-001 … RC-011 are done and merged.** That is 11 of 31 tasks: all of
Phase 0, 1 and 2.

Evidence in `evidence/`: `runtime-baseline.md`, `contract-freeze.md`,
`collaboration-schema.md`, `participant-bindings.md`, `device-pairing.md`,
`consent-state-machine.md`, `activation-and-leases.md`,
`control-grant-routes.md`, `legacy-retirement.md`, `host-bindings.md`,
`companion-presence.md`, `collaboration-socket.md`, `sendinput-fidelity.md`,
`livekit-sdk-windows.md`, `screen-publish.md`, `controller-subscribe.md`,
and others.

### RC-003's measured budget — the headline result

| stage | cost |
|---|---|
| `SendInput` injection | 0.73 ms p95, **0 px error over 81 samples** |
| BGRA→I420 conversion | 1.5 ms p50 |
| WGC first frame | 16.6 ms |
| control hop, one way | ~75 ms |
| **screen to glass** | **185 ms p50, 234 ms p95** |

**The loop a controller feels is ~260 ms plus the remote app's redraw, and it
is dominated entirely by transport.** Everything we write totals under 20 ms.
Do not spend effort optimising capture or injection — the levers are the
encoder and the network.

Design consequence: 260 ms is fine for pointing, clicking and filling forms.
It is **not** fine for dragging or freehand drawing. Prefer click-to-place
interactions.

### RC-012 part 1 — 26 Nov 2026, second machine

`shiksha-remote-companion/` now holds three crates. **Read
`evidence/companion-core.md` before trusting any of it** — the short version:

- `core` (std-only authorisation: gate, latch, leases, sequencing, executor,
  fake adapter) passes `cargo check --all-targets` and its 188 tests **were
  executed on the Windows machine 2026-11-28 (after 51c91aab): see the table.**
  `cargo test --workspace` now builds and runs here, exit 0 (the earlier Application
  Control block (os error 4551) did not recur; cause not investigated).

  | crate | passed | failed |
  |---|---|---|
  | core | 193 (131 unit + 62 gate) | 0 |
  | transport | 95 (30 lib: 13 notify + 11 request + 6 share, 27 device_api, 10 fixtures, 12 session, 9 share, 10 ws loopback) | 0 |
  | app | 14 (6 pump routing, 6 offer, 2 coordinator) | 0 |
  | platform-windows | 92 (85 unit + 7 through-the-gate) | 0 |
  | livekit | 5 (capture) | 0 |

  (Counts as of 2026-11-30; the table above first recorded 188 / 35 / 86 on 2026-11-28.)

  Matches the Linux run for core and transport. platform-windows is 86 here vs 79 on
  Linux: the 7 extra are the cfg(windows) tests (DPAPI etc). **Still unproven:** every
  test is logic or fake-sink. No real SendInput, hook, hotkey or window has run; T09/T13
  are not done. `app` and `livekit` build as part of the workspace but have no tests.
  **Manual harness:** `crates/platform-windows/examples/manual.rs` (modes `status`,
  `consent-injected` = T13, `consent-physical`, `consent-keyboard`, `t09`, `t09-chord`).
  **Hardware results so far (2026-11-28, Windows 11 Home, one machine, one person):**
  - Stop chord closes the latch: PASS. Status-window Stop button closes the latch: PASS.
  - Consent, real mouse click on Allow: approved first try, judged Physical, capabilities exact: PASS.
  - **T13 (injected approval), mouse: 18/18 injected SendInput clicks judged Injected and refused (3 runs, hands off). PASS for that vector.**
  - 🔴 **T13 caveat: one earlier run, with a keyboard attacker (injected Space), was judged Physical and APPROVED the dialog.** No trace was on, so the cause is unproven. Likely real input from the tester within 500 ms (a later run showed the tester's touch registering), but that is a guess. It did not recur in ~8 further runs. Do not call T13 certified until this is explained; the 500 ms correlation window is the known weakness and a keyboard attacker was the vector.
  - Harness pitfalls found: launching with a hidden window style hides the dialog (use a normal launch); keyboard-based injection often does not reach the dialog (focus), so those runs prove nothing and now report INCONCLUSIVE.
  - **T13 keyboard attacker, explained (2026-11-28 pm):** with injected Tab+Space, 60/60 attempts refused when the tester was hands-off (physical_obs=0). The one run that approved had 26 physical observations in the same run, i.e. real input from the tester (mouse/touchpad) vouched for an injected keypress inside the 500 ms window. So the weakness is real and was observed, not just theorised.
  - **Mitigation verified on hardware (2026-11-28, after Smart App Control was turned off):** `PhysicalState::take_deliberate()` (set only by a real key or button/wheel event, never by movement) now feeds the consent correlator. Unit tests 3/3 pass (82 platform-windows unit tests total). (A) a real mouse click still approves first try, judged Physical: PASS. (B) injected Tab+Space x6 while the tester moved the mouse continuously (self-reported): 6/6 refused, 0 deliberate observations: PASS (single run; movement was not instrumented). Residual: an injected press within 500 ms after a real *key or click* still passes; a same-kind, shorter window would narrow it. T13 is much stronger but still not certified.
  - **Kind-matched approval evidence, 250 ms window (2026-11-30, verified on hardware):** `PhysicalCorrelator` now keeps key and button evidence separately; an Allow made by key needs a real key press, one made by mouse needs a real button press, within 250 ms (was 500 ms, any kind). The window pump records which device produced each approval (the WM_COMMAND does not say). Timer 25 ms. Core unit tests 131 (+3), platform 82; all pass. Hardware: injected mouse 12/12 and injected keyboard 18/18 refused; real click approves; real Tab+Space approves. **Residual narrowed, not gone:** an injected press of the same kind within 250 ms after a real one of that kind still passes. A click held >250 ms is now refused (owner re-clicks). `SHIKSHA_UI_TRACE=1` also logs key codes inside the dialog.
  - **T09 variations (2026-11-30):** held MIDDLE button, hard kill of the app: 3/3 released in 2-26 ms. **Helper killed while Shift held: FAIL, a real gap** — Shift stayed down and was still down after the app was also killed (nothing left to release it). Fixed: `HoldSink::healthy()` / `HelperHealth` / `grant::supervise()` end the grant (which releases every tracked hold) as soon as the helper is gone; unit tests 2 (84 platform-windows unit tests). Hardware, harness doing the same release: 3/3 released 23-54 ms after the helper kill. **Not wired in `app`**: it still has the refusing stand-in adapter, so `supervise` has no caller yet. **Still open:** helper and app dying together (e.g. a job-object kill) leaves a held key held; the OS does not release it. A restart-the-helper or OS-level hold is the only answer.
  - **T09 chord variation (2026-11-30, 1 run, tester pressed the chord ~3 s in):** with injected Left Shift held, pressing Ctrl+Alt+Shift+F12 closed the latch, the harness released Shift (`release() -> Ok`), key state up immediately and stayed up. The harness does the release itself; the real app's cleanup path (`sync_after_latch_stop` -> `end()` -> `adapter.release`) is covered by core's tests and by this pairing, not yet run end to end.
  - **Control-request path (RC-014 part 4, 2026-11-30):** `DeviceApi::get_grant` / `GrantView` (names from the server record, optional `consent_nonce`), `transport::request::ready_from` (only `approved`, nonce present, capture generation matches, capabilities non-empty; prompt built from the server's names, capabilities never widened; 8 tests + 3 `get_grant` tests, all pass), and `app/src/control.rs::handle_grant` (get_grant -> ready_from -> `GrantKit::ask` -> `activate_grant` -> `arm`; best-effort `terminate local_stop` on decline). **`handle_grant` compiles but has no caller and has never run.**
  - **Companion now reads `Grant.policy` (2026-11-30):** `GrantView.policy {recording, broadcast}`, mapped in `request::ready_from` fail-closed: absent/malformed/unrecognised = unknown (dialog refuses); `off` + no audience opens; `on` refused (`RecordingOn`); broadcast refused (`Broadcast`). 11 request tests + 4 `get_grant` tests pass. Product input: Shiksha does not record these sessions, so the server can emit `recording: "off"` as a constant for group/instant/private contexts (proposal §1a). **The only remaining blocker for a real request on the contract side is the server emitting `policy`.**
  - **Real input adapter wired in `app` (2026-11-30):** `AppInput::Real(GuardedAdapter<WindowsInput, PipeHoldSink>)` replaces the refusing stand-in; any missing prerequisite (per-monitor DPI, a display, the helper exe beside the app) yields `Unavailable`, which refuses everything and keeps `emergency_stop_ready` false so core refuses activation. The watchdog thread now calls `grant::supervise` (helper death ends the grant). `WindowsInput::retarget` lets the share flow point it at the owner's chosen display (1 test). **Compiles and the workspace is green, but the app binary was NOT run** (it needs a paired device, so `build_input` has only been exercised through the same constructs in the manual harness). Scope input: no screen capture for now (deferred, not dropped: ADR-03 ties pointer safety to capture ownership).
  - **Device notification socket (2026-11-30):** `transport::notify` (sans-IO: 8 KiB ceiling, nothing trusted before `authenticated`, duplicate event_id / non-increasing version ignored, unknown types ignored, ping/pong + ack deadlines; 13 tests), `transport::ws::run` (blocking worker, 10 loopback tests against a real tungstenite server), `ws::check_ws_url` (a ticket goes only to `wss` on the API's own host), `DeviceApi::ws_ticket` (`Debug` hides the ticket). **Dependency decision (owner-approved):** `tungstenite 0.29` (`handshake`, `rustls-tls-native-roots`) chosen to match the one LiveKit's SDK already pulls in, so the binary has one WebSocket parser; TLS built explicitly on `rustls 0.23` + `ring` + OS trust roots; no aws-lc/openssl/native-tls in the tree. **NOT exercised:** the TLS path (loopback tests are plain `ws://`, the dev switch) and no real server. **Not wired:** nothing calls `ws_ticket`/`run` or maps a `Change{Grant}` to `handle_grant`, because that needs a host binding from the share flow (not built). Reconnect policy (new ticket per connection, backoff, snapshot refetch on gap) is also not written.
  - **Screen capture (2026-11-30):** `crates/livekit/src/capture.rs`, using WebRTC's own desktop capturer shipped in the LiveKit SDK (no hand-written Windows capture; GDI/WGC FFI not needed). Source list, cursor included, BGRA->I420 via libyuv (tests check BT.601 values for 5 colours, odd sizes, padded strides), a `ScreenShare` thread at a target fps feeding a `NativeVideoSource` flagged as a screencast. **Coordinate safety:** every frame's (left, top, width, height) must equal the approved display's bounds exactly or it is dropped and the state turns `Mismatch`; `find_source` matches a source to a display by probing real geometry (this machine: 1 source, `display_id=-1`, so ids cannot be trusted). **Hardware (this machine, 1920x1080):** 42 frames/3 s (~14 fps), sampled frames not black, and a region off by 1 px published 0 frames. **Not run:** publishing the track to a LiveKit room (no server), CPU cost/encoder load, multi-monitor selection, whether the cursor is actually drawn (not looked at), high-DPI. `ScreenShare::start` must run inside a Tokio runtime (the SDK source spawns a keep-alive task and panics otherwise).
  - **Share flow written (2026-11-30), compiled and unit-tested in pieces, NEVER run end to end:** `transport::share` (get_host_binding -> share -> ready -> heartbeat -> DELETE; 8 tests against a fake server incl. refusing before any share request unless `awaiting_local_share`, identity check, room read from the join token), `livekit::share::publish_screen` (screen-share track, compile-only), `GrantKit::confirm_share` + `ShareGuard` (the physical-only confirmation dialog and an always-visible indicator; Stop read from the latch generation so the chord and the button both work), `Companion::end_share` (2 gate tests: forgets the approval, ends a live grant), and `app/src/share.rs` (`start`/`tick`/`end`; no caller). Order is the safety argument: a capture source is found BEFORE the owner is asked, nothing reaches the server or the room before their physical yes, and any failure undoes exactly what was built.
  - 🔴 **CONTRACT GAPS 2 and 3** (`host-binding-discovery-proposal.md`): the device has NO way to learn a host binding exists for it (heartbeat returns only server_time/minimum_version/disabled; every host-binding route needs the id), and neither the device binding view nor the share reply carries a room name or meeting title. So a share cannot start on its own, and the dialog cannot name the meeting. Recommendation A: `pending_host_binding` plus `room_label` in the device heartbeat reply.
  - **Not wired / not run:** nothing starts a share (gap 2); `livekit::run` (room events into the core, i.e. a controller's input arriving) is not wired; the screen track was never published to a real room; CPU/encoder cost, multi-display choice, cursor rendering and high DPI are untested; the confirmation wording is a placeholder for T22.
  - **Room events wired (2026-11-30), compiled, routing unit-tested, NEVER run against a room:** `app/src/pump.rs` + `share::start` now spawn `livekit::run` on the runtime after the core knows the capture, so a controller's packets reach the core and its status/revokes leave through an `OutboxSlot`. The app's watchdog thread no longer throws away `tick()`/`supervise`/chord outputs: it routes them (to the room if one is joined, revokes always to a `revoker` thread that owns its own `DeviceApi` and calls `terminate`). 6 tests pin the routing (no room => revokes still reach the server; full or closed queue drops status, never the revoke; no double revoke). `end()` sends the core's `stopped` status while the room is still up, waits 300 ms, then tears down. **Unproven:** that `livekit::run` actually receives and publishes in a real room (no server; it cannot be constructed without one), and that input then flows through the adapter.
  - 🔴 **Bug found and fixed on the way:** `StopReason::code()` strings (`stale_lease`, `heartbeat_timeout`, ...) are NOT valid `terminate` reasons (server accepts only `user_stop, completed, local_stop, disconnected, capture_lost, protocol_error, session_ended`), so anything that sent them would have been rejected. `transport::share::server_reason` maps every reason exhaustively (compile-enforced) with 3 tests, including one asserting the core's codes are invalid. The revoker uses it. `activate_grant` already passed a literal `protocol_error`, which is valid.
  - 🔴 **Bug found by testing against REAL server output (2026-11-30):** `crates/transport/tests/fixtures/server/*.json` are produced by the Django serializers/routes themselves (not hand-written). They showed an approved grant has `capture_generation: null` (the companion supplies it at activation), but `request::ready_from` REQUIRED it, so it would have refused every real request. Fixed (the local generation is used; a server value, if present, must match). The same samples confirm: `policy` parses, `consent_nonce` is present, the device binding view has `identity: null` until the device shares, and `pending_host_binding`/`room_label` parse. `Heartbeat.pending_host_binding` is now parsed (malformed or empty => no share offered). A real approved grant now flows parse -> `ready_from` -> `ConsentDialog::open` in one test. The companion still does NOT start a share from `pending_host_binding` (no caller).
  - **HANDOFF TO LINUX (2026-12-01):** the Windows-only work is complete as far as it can be without hardware or people. Read `WINDOWS-REMAINING.md` (proven vs compiled-only vs still needs Windows, with the end-to-end acceptance procedure) and `LINUX-NEXT.md` (setup, verify the Linux build first, the full-stack-on-Linux task, live-backend driving notes). Last Windows additions: native pairing confirmation (replaces a console stand-in whose typed answer counted as physical), lost-Stop-chord detection (`EmergencyStopLost` was never raised), administrator-window warning on the indicator (UIPI drops input silently), app Linux gating. Linux compile status: `core` + `platform-windows` type-check for `x86_64-unknown-linux-gnu` (verified from Windows); `transport`, `livekit`, `app` NOT verified on Linux since the share/coordinator/harness work.
  - **Real-room test harness RUN and PASSING (2026-12-01):** `shiksha-remote-companion/room-test/` + `crates/livekit/examples/room_harness.rs` (+ `mint_token`, `src/testkit.rs` behind the `testkit` feature so none of it ships). Run on this Windows 11 machine against the official `livekit-server` v1.13.11 (`--dev`, checksum verified): **23/23 checks, four consecutive runs, and once via `run.ps1`**. It puts a controller, the real companion room code (`join`, `publish_screen`, `run`, directed status, the core gate with activation/lease/challenge on the real clock) and a bystander in one room with a synthetic screen. **PROVEN against a real SFU:** join with the companion's room/identity checks; screen track publishes; **the controller subscribes and decodes real frames (21-22 frames, 640x360) = LiveKit subscription works**; the companion (auto-subscribe off) holds NO subscription to anyone, including a publishing stranger whose track it can see; the controller's key press and lossy pointer move reach the adapter through the gate; a stranger's bytes and a stale/invented challenge inject nothing; status is directed (the bystander receives none); the owner's Stop sends `stopped(local_stop)`, ends injection and queues the server revoke; a controller that goes silent ends the grant with `heartbeat_timeout` after 1.0 s on the real clock; a second grant activates after the first ends. Uses only core/transport/livekit, so it also runs on Ubuntu (`room-test/run.sh`, Docker). **Still NOT covered:** TLS/`wss://`, LiveKit Cloud, load, packet loss/reconnect (the SDK's transparent reconnect = loss of authority is untested live), a real browser as the controller, the real Windows adapter in the loop, and the coordinator threads. The first runs' failures were all harness mistakes (late heartbeats, a stranger packet consuming the controller's sequence, two clocks) and are written up in the README.
  - **Activation, leases and grant events wired in `app` (2026-12-01), compiled, pieces tested, NEVER run end to end:** `coordinator.rs` now also runs, while a share is live and a server key is pinned (`--trust-key <b64url>`, repeatable; `python manage.py print_control_public_key` prints it; the companion derives the `kid` itself, cross-checked against Python), a `notify` thread (device socket, a NEW ticket per connection, backoff 1/2/5/10 s) and a `control` thread (grant id -> `control::handle_grant` -> native consent -> `activate_grant` -> `LeaseWorker` every 1 s with a 1.5 s HTTP bound, guard events -> core cleanup). Without `--trust-key` it shares but offers no control. **Superseded 2026-12-01 by the first end-to-end run (next entries): the socket was never built on the server; the host-binding heartbeat now carries `approved_grants`.**
  - 🔴🔴 **Two seam bugs found by testing against REAL server output (2026-12-01):** (1) the backend never wrote the grant's `track_sid`/`companion_identity`/`companion_sid`/`display_descriptor`, so every real activation ticket had `null`/empty capture claims; (2) the companion's strict parser then rejected `display_id: null` and, had it parsed, `validate_activation` would refuse on `WrongCapture`/`WrongCompanion`. Together every real activation would have failed. FIXED on the backend (activation now reads the live host binding and binds the ticket; refuses 409 if the share is not live or the generation differs; test fixtures now use a real ready binding; commit d0955a55). `crates/transport/tests/fixtures/server/signed_tokens.json` is a real server-signed ticket+lease; tests verify it, parse it, run it through the companion's own `validate_activation`, and check the refusals. The companion parser stays strict (a null `display_id` still fails closed).
  - **Share starts from the heartbeat (2026-12-01), compiled, pieces tested, NEVER run end to end:** `DeviceWorker` now keeps the heartbeat's `pending_host_binding`; `app/src/coordinator.rs` (Windows only, own thread and own API client so the device heartbeat never stalls behind a 30 s dialog) offers it to the owner through `share::start`, keeps the share alive (`tick` every 100 ms) and takes it down. A request is put to the owner ONCE (`offer.rs`, 6 tests: a re-reported request is not re-prompted, a new id is, a stale report is ignored); `share::start` prechecks the binding is still `awaiting_local_share` BEFORE the dialog (`transport::share::precheck`, tested to send only GETs) and shows the room label in the dialog; the server kill switch (`disabled`) stops a live share and offers nothing. The app modules `control`/`share`/`coordinator` are now `cfg(windows)`. Still: no activation/lease path, no notification socket use, so control cannot start.
  - **Backend patches written (2026-11-30), unreviewed:** (1) `Grant.policy` + OD-03 enforcement (`policy.session_policy`/`assistance_block`; refused at request, Allow, nonce, activation and EVERY lease renewal; declining/stopping never blocked; recorded in the activation audit row; 18 tests, mutation-checked) and (2) `pending_host_binding` + `room_label` on the device heartbeat/host-binding view (12 tests, mutation-checked; an existing pairing test that pinned the exact heartbeat keys was updated). Contract updated (`api-contracts.md`, `build_openapi.py` -> `openapi.yaml`, 27 contract tests pass). **Test environment caveat:** Python here is 3.15 and the pinned requirements have no wheels for it, so the backend was tested in a throwaway venv with unpinned (newer) packages except Django 6.0.9; 6 unrelated failures in `sessions_app.tests` + `test_the_alg_is_never_taken_from_the_header` pre-exist on a clean tree in that environment. Re-run on the project's Python 3.12 before trusting. The companion already reads `Grant.policy`; it does NOT yet parse `pending_host_binding` or start a share from it.
  - **Proposal drafted:** `grant-session-policy-proposal.md` (a server-verified `Grant.policy {recording, broadcast, as_of}`, with six decisions and what is unverified). Note OD-03 already decided *unknown => refuse*, so the refusal below is the decided behaviour, not a bug; the gap is that no trustworthy signal exists to make the product usable. Awaiting a named decision owner.
  - 🔴 **CONTRACT GAP: the `Grant` object has no recording or public-broadcast indicator.** The consent dialog must refuse when recording policy is unknown (spec: "refuse MVP activation if policy unknown"), and `Context::recording` can only be `Unknown` today, so with the contract as written **every control request is refused**. Test `with_recording_policy_unknown_the_dialog_will_not_open` pins this. Needs a backend/contract decision (a field on `Grant` or `SessionRef`), not a companion change.
  - **FIRST END-TO-END RUN, 2026-12-01 (real Windows app + real Django + real LiveKit; scripts in `shiksha-remote-companion/e2e/`): PASSED, after fixing seven bugs no earlier test could see.** Pairing, share (screen published, host binding `ready`), assistance, request, owner approval, the app learning of it, native consent, activation, three `pointer.move` packets each landing within 0 px of target on the REAL cursor (`GetCursorPos`), then owner terminate -> the app stopped in ~0.2 s and the cursor stopped following. Bugs found, each now fixed and tested: (1) **the device notification socket was never built on the server** (`ws-ticket/` is browser-only; `host_binding_id` is refused), so the app could never hear of an approval. Fix: the 2 s host-binding heartbeat reply carries `approved_grants` (contract + `approved_grant_ids_for_host` + coordinator; the app's `notify` thread and socket use are gone, `transport::notify`/`ws` stay tested but unused); (2) the app built the core with an EMPTY `DeviceIdentity`, so every ticket was refused `WrongDevice`; (3) the core's `end()` closes the same latch the Stop chord uses, so ANY grant ending (even a controller's silence) looked like "the owner pressed Stop" and tore down the whole share: `StopLatch::owner_stop`/`owner_generation` now separate them; (4) `share::end` panicked ("no reactor running", `tokio::time::sleep` built outside `block_on`); (5) an injected move did not move the physical-activity baseline, so a real sensor twitch afterwards looked like a large move and ended control with `local_activity`; (6) **the server put `activation_hash` only in the first lease, never stored it**, so every renewal was rejected (`WrongActivation`) and control died ~3 s in: new `RemoteControlGrant.activation_hash` column (migration 0021); (7) lease and activation failures were silent: now logged without secrets. Follow-up rounds the same day passed too: controller silent (`heartbeat_timeout` at 1.00 s, share survives) and the Stop chord during a live grant (synthetic press: `local_stop` in ~0.2 s, share ends). Keyboard also passed ("hi" typed into a focused window the run opens). Key refusals passed too (unsupported key, prohibited chord, missing capability) after fixing a refused-packet sequence gap (a refused reliable packet left a gap that ended the grant). NOT covered: reconnect, two displays, and a human chord press during a live grant (two attempts did not register).
  - **Trigger is missing:** the device learns of an approved grant from a WSS `grant.changed` event (`ws-ticket` with `host_binding_id`, frames `authenticate`/`ping` only, then refetch). The companion has no WebSocket client and no `ws_ticket` call. Also missing for the flow: `share` composition (host binding, capture generation) and capture itself.
  - **Dialog focus fix (verified, 60/60 run after it):** WM_ACTIVATE now puts focus back on Deny, so after Alt+Tab a stray Space/Enter can only deny.
  - **Application Control** blocked every new executable ~14:00-15:00 on 2026-11-28, then cleared after Smart App Control was turned off. Test runs after that: whole workspace exit 0, platform-windows 82 unit + 7 integration.
  - **T09 (hard kill while holding Left Shift): 5/5 PASS (+1 earlier).** Shift confirmed down via GetAsyncKeyState while held; after TerminateProcess it was up within 3-24 ms, stayed up, and the helper exited. **Scope:** keyboard Shift only, TerminateProcess (same as `taskkill /F`). NOT tested: held mouse button, other keys, the `t09-chord` path (needs a person to press the chord), killing the helper itself, power loss/BSOD, crash in the middle of the hold announcement. Held-input release is demonstrated for the one case above, not certified in general.
  - Not exercised: keyboard-only and screen-reader use, high DPI, elevated windows, multi-monitor.
  - `SHIKSHA_UI_TRACE=1` turns on stderr tracing in the consent window.
- History: earlier on this machine Application Control blocked unsigned executables
  (os error 4551), stopping test binaries and build scripts. Not worked around; it later
  cleared by itself. If it returns, that is the cause, not the code.
- LiveKit join and status wiring (`crates/livekit`, `transport::session`; evidence Part 2)
  now compiles; `transport::session` is tested (12), the livekit crate has no tests and
  has never joined a room.
- The DPoP client, credential refresh state machine and typed device API are
  written (evidence file Part 3): pure parts in `core` are checked, the HTTP/key
  parts in `transport` are not.
- A DPAPI-backed secret store exists (`crates/platform-windows`, evidence Part 4;
  type-checked, never run). 🔴 DPAPI does not stop other code running as the same
  user; a TPM-held non-exportable key would — decide before the pilot.
- Driver decision logic is in `core::drivers` (checked); the blocking workers
  (`transport::runtime`) and a CLI shell (`app`: `--pair`, refresh + heartbeat)
  are written but never compiled (evidence Part 5).
- **RC-013 part 1** (evidence Part 6): `crates/platform-windows` now has the
  `SendInput` adapter, key map, display geometry and a physical-input monitor,
  all **type-checked**, with 44 compile-time assertions that rustc actually
  evaluated (key coverage, `INPUT` = 40 bytes, and a proof that the pixel-centre
  absolute-coordinate formula is exact for every pixel under two rounding models;
  the "obvious" formula is not). **Capture (WGC) is not started.**
- **RC-014 part 1** (evidence Part 7): the consent dialog as a tested state
  machine (`core::consent`: deny-by-default, dwell, physical-only approval,
  deny-on-timeout), no activation without a registered physical Stop, the
  Ctrl+Alt+Shift+F12 hotkey, and a process-kill cleanup helper with a pipe-death
  signal. **Part 8: native consent/status windows written (plain Win32 controls,
  x64) — type-checked, never drawn.** **Part 9: `grant.rs` owns the chord → monitor →
  consent → status-window order; `app` registers the chord but nothing calls `ask` yet.** **T09 has not been run, so held-input
  release is NOT certified.** The dwell length is a placeholder that needs a
  safeguarding owner's decision.
- Not built: the share/control flows and LiveKit composition. They need RC-013
  (capture/input adapter) and RC-014 (native consent UI). `--pair` confirms on the
  console, which is a dev stand-in only. The Windows adapter and native UI are RC-013/014.

Still open in RC-003: **multi-monitor and fractional DPI**. Needs no code —
only a second display placed to the **LEFT** of primary so the virtual-desktop
origin goes negative.

### Decisions that constrain everything downstream

- **ADR-02 Option C.** The companion's LiveKit token must grant
  `can_subscribe: true` — LiveKit has no data/media split. Media isolation
  moves client-side and authority moves into the signed payload.
- **OD-01, RESOLVED 11 Nov 2026, split by context.** In an **instant
  collab**, anyone the host admitted may request control — including an
  identity-free guest. In **classrooms**, teacher-initiated only. Several
  documents still say "OD-01 blocks RC-011" in retained historical framing,
  and one line in `adr-02-revision-proposal.md` is simply stale.
- **OD-02, RESOLVED.** Audit records retained **90 days**, then auto-deleted.
  Ninety because safeguarding complaints arrive late; not indefinite because
  these are records about minors.

---

## 4. What exists in code

### Backend — `shiksha-backend/sessions_app/collaboration/`

| file | owns |
|---|---|
| `grants.py` | the nine-state consent machine; every write to a v1 grant |
| `leases.py` | Ed25519 activation tickets and ≤3 s leases |
| `host_bindings.py` | Redis capture-binding lifecycle |
| `companion_tokens.py` | `rcdev_` prefix, join tokens, ADR-02 Option C |
| `grant_views.py`, `host_binding_views.py` | route surfaces |

Load-bearing details that are easy to break:

- **Lock the device row before the grant row, always.** `_lock_grant` peeks
  `device_id` unlocked, takes the device, then the grant.
- **`_sweeps_expiry` runs the expiry sweep in its own committed transaction
  before the decorated atomic block opens.** Without it a caller that finds an
  elapsed grant refuses, the rollback discards the expiry write, and the stale
  row holds the device slot forever. The partial index has no `NOW()`.
- **`_assert_live` reports 410/409 before `_check_version`**, or the sweep's
  version bump makes an expired grant look like a version conflict.
- **`assert_may_request_control` restates OD-01 directly** and must never read
  `group_session_policy.remote_control_enabled` — legacy, inverted meaning.

### Shared frontend — `shared/src/`

`api/collaborationService.js`, `hooks/useCollaboration.js` (RC-010), and
`components/live/assistance/` (RC-011): `AssistanceProvider`,
`AssistanceMenu`, `CompanionSetupDialog`, `ControlRequestDialog`,
`ControlStatusBar`, `assistance.css`.

43 tests live in `shared/` and run against the **canonical** source, not the
three synced copies. `sync.mjs` guarantees those are byte-identical, and the
apps have no component-test dependencies at all.

`ControlRequestDialog.jsx` carries **T22** and should not be edited without a
safeguarding reviewer: Allow opens disabled and unfocused, Deny takes initial
focus, a dwell timer gates approval, Escape denies, the copy names the real
capability, and there is no auto-approving countdown or trust-forever option.

---

## 5. Do this next: finish RC-012

**Part 1 is in** (see §3 and `evidence/companion-core.md`). First action on a
machine that can execute binaries: `cd shiksha-remote-companion && cargo test
--workspace`, fix `transport` compile errors, then mutation-check the core
(suggested breaks are listed in the evidence file). Then the LiveKit join and
DPoP/pairing client. Everything below still applies to that remaining work.

`tasks/phase-3/RC-012.md` — *Implement native authenticated core and
transport*. Then RC-013 (capture/input adapter), RC-014 (native consent and
emergency cleanup), RC-015 (browser input engine), RC-016 (end-to-end
validation). Those five are the critical path to a session you can actually
use.

**The research is already done.** RC-012 is construction against known
numbers, not exploration. What the spikes proved, with the exact traps:

- **The LiveKit Rust SDK builds, links and joins a room on Windows.** It needs
  `-C target-feature=+crt-static` (the prebuilt WebRTC is `/MT`; the error
  names `MT_StaticRelease` first and misleads you into the opposite fix, which
  fails byte-identically). Consequence: the companion links the CRT statically
  and needs **no MSVC redistributable**.
- **TLS is not enabled by default.** `livekit` 0.12 has `default = ["native"]`
  with no TLS; it compiles and then fails at connect time with a message that
  never mentions Cargo features. Use `rustls-tls-native-roots` — it reads the
  OS trust store, which matters because schools run TLS-inspecting proxies
  whose roots are installed system-wide.
- **Capture is pixel-exact** and `CreateFreeThreaded` is required (plain
  `Create` wants a `DispatcherQueue`; a service process has none and the
  failure is an opaque `RPC_E_WRONG_THREAD`).
- **`SendInput`'s `INPUT` struct is 40 bytes on x64.** A 56-byte struct
  returns 0 with `lastError=87` and *looks* like an environment problem.
- **`is_screencast: true`** sets maintain-resolution degradation. Wrong value
  = blurred text only on constrained connections, i.e. only at a pilot site.
- **Default simulcast gives screen content a useless 960×540 @150 kbps
  layer.** Illegible text is a failed control session, not a degraded one.
- **`I420Buffer::new` returns uninitialised memory.** Use `new_black` or
  assert `stride == width`, or padding bytes leak heap into the video stream.

Read `evidence/livekit-sdk-windows.md`, `screen-publish.md`,
`controller-subscribe.md` and `sendinput-fidelity.md` before writing companion
code. They exist so this is not rediscovered.

---

## 6. How to operate

**There is no Node on the Windows machine.** Everything JS runs on the dev VM
(Node 20). `python` is the Microsoft Store stub and errors.

```bash
ssh shiksha-dev                      # User is root; see CLAUDE.md
```

| task | how |
|---|---|
| run shared frontend tests | VM: `cd shared && npm install && npm test` |
| sync shared → an app | VM, from the app dir: `node ../shared/sync.mjs` |
| verify parity | `node ../shared/sync.mjs --check` |
| build an app | VM: `npm run build` |
| push | from `/tmp/sharedpush/<repo>` clones on the VM, as `appuser` |
| deploy to dev | VM: the deploy script; pulls **`Dev`**, backs up `dist`, builds, restores on failure |

⚠ **The dev server deploys from `Dev`; PRs have been merging to `main`.** They
have diverged both ways. RC-011 only reached dev after merging `main` **into**
`Dev` in all three apps (one conflict each in `collaborationService.js` —
main's copy is canonical). Decide deliberately which branch PRs should target.

**Never copy a shared file past `sync.mjs` with `cp`.** That is how a
122-line change became 1,268.

---

## 7. Release state

**Nothing is user-visible and nothing is on production.**

The feature is gated twice: `VITE_ASSISTANCE_ENABLED` (absent by default) and
the server feature flags (off, so every collaboration route answers 404 and
`available` stays false). Both halves must be on before any surface renders.
Dev has the code deployed; production has never been touched by this work.

### Before a human uses this

- RC-012 … RC-016 — the companion and the input engine
- **RC-028** — a **signed** companion installer. A Windows code-signing
  certificate has days-to-weeks lead time and can be started now; without it
  every teacher meets a SmartScreen warning while installing software that
  asks to control their computer.
- RC-029 safety/load/compatibility review, RC-030 staged rollout
- **T22's scripted peer-pressure walkthrough, judged by a safeguarding
  owner.** The 43 passing tests are evidence about the dialog and explicitly
  **not** evidence that consent was freely given.

Not on the path for a basic Windows group session: file transfer
(RC-017–019, 031), private/classroom/skill adapters (RC-020–022), macOS,
Linux and Flutter (RC-023–027).

---

## 8. How to work on this

Habits that caught real bugs here, each earned:

- **Mutation-test anything load-bearing.** Delete the guard and expect red. A
  consent test that stripped `disabled` off a button and clicked it passed
  whether or not the guard existed, because React decides `onClick` from the
  element's *props*. A test that cannot fail is worse than none — it counts as
  coverage.
- **Write positive tests, not only refusal tests.** A dead lease path was
  caught by four *success* tests; every refusal test passed happily.
- **Silent failures argue confidently for the wrong conclusion.** 0/81
  injection, a luminance range of 1.7/255, a build that stays green because
  nothing imports the broken module.
- **When a measurement says the world is static and the code says it is
  changing, photograph the world.**
- **Check `git show --stat` after every commit from Windows.** If the number
  is near twice the file length, it is CRLF.
- Commit messages explain **why**, including what was tried and rejected.
  Match the style on the docs branch.
- Report "not run" and "failed" plainly; never infer a pass.
