# RC-016 — group assistance end to end: the Linux half (2026-12-09)

**Scope of this file:** everything RC-016 asks for that can be proven without a
Windows PC and a person. The real-OS half (real `SendInput`, the native consent
dialog, two real browsers on real accounts, held keys released on a crash,
audio) is **not run** here and is listed in §6 with what it still needs.

**Verdict:** the Linux half is done. It found **two server defects**, both now
fixed with tests that fail without the fix, and it explained the "first-packet
flake" that `RESUME-DESIGN.md` left open. It also found that the harness had
been **passing runs it should have failed**; those are fixed too.

Branch `docs/shiksha-remote-plan-on-dev`, commits `3a5765df` and `d4a54908`
(server fixes), plus the harness/evidence commit that adds this file.

---

## 1. What ran, and how to run it again

Real Django (daphne, sqlite, `settings_e2e`), a real `livekit-server` v1.13.11
**with webhooks pointed at the backend**, the companion played by the real
`transport` + `core` code (`live_companion` example, `FakeInputAdapter`), and
two simulated browsers doing real login, cookies, CSRF, `Origin`, idempotency
keys and real LiveKit participants whose SIDs the server checks.

```bash
cd shiksha-backend   # the -on-dev worktree
E2E=$PWD/shiksha-remote-companion/e2e
export REPO=$PWD PYTHONPATH=$E2E DJANGO_SETTINGS_MODULE=settings_e2e \
       E2E_DB=$E2E/work/e2e.sqlite3 SEED_OUT=$E2E/work/seed.json \
       E2E_BASE=http://127.0.0.1:8100
# + the DB_*/SECRET_KEY/DJANGO_ENV placeholders from backend-run-env
python manage.py migrate && python $E2E/seed.py
export E2E_TRUST_KEY=$(python manage.py print_control_public_key | awk '/trust-key/{print $2}')
(cd $E2E && livekit-server --dev --config livekit-webhook.yaml --bind 127.0.0.1 --node-ip 127.0.0.1) &
python -m daphne -b 127.0.0.1 -p 8100 config.asgi:application &
export E2E_DAPHNE_PID=<daphne's pid>        # api_outage only; SIGSTOP/SIGCONT
# clang-21 toolchain: LINUX-NEXT.md §0
(cd shiksha-remote-companion && cargo build -p shiksha-companion-livekit --features testkit --example live_companion)
E2E_WEBHOOKS=1 E2E_PAIR=teacher_student E2E_SCENARIO=owner python $E2E/run_linux.py
```

Knobs (all opt-in; the old rounds are unchanged in meaning):

| Variable | Values |
|---|---|
| `E2E_PAIR` | `teacher_student` (default: the host teacher controls a student), `student_teacher`, `students`, `teachers` |
| `E2E_SCENARIO` | existing: `owner`, `silent`, `chord`, `resume`. New fault rounds: `flag_off`, `room_end`, `ctrl_drop`, `api_outage`, `crash` |
| `E2E_CPU_LOAD=N` | N busy processes for the whole run |
| `E2E_WEBHOOKS=1` | assert that LiveKit's webhooks arrived and that the companion changed nobody's attendance |
| `E2E_DATA_TRACE=1` | log every data packet's sender/SID/topic/seq on both sides (never payload content) |

## 2. Results — final sweep

Every row was run on the final harness against the final server, one after the
other, with `E2E_WEBHOOKS=1`. Logs: `e2e/work/final-*.log` (ignored by git).

| Round | Checks | Result |
|---|---|---|
| `owner`, pair teacher→student | 37 | **pass** |
| `owner`, pair student→teacher | 37 | **pass** |
| `owner`, pair student→student | 37 | **pass** |
| `owner`, pair teacher→teacher | 37 | **pass** |
| `silent` (controller goes quiet) | 37 | **pass** |
| `chord` (Stop chord) | 36 | **pass** |
| `resume` (pause → resume) | 48 | **pass** |
| `flag_off` | 40 | **pass** |
| `room_end` | 39 | **pass** 3/3 on rerun — the first sweep run failed one over-strict check, see below |
| `ctrl_drop` | 43 | **pass** |
| `api_outage` | 40 | **pass** |
| `crash` | 34 | **pass** |
| `owner` under CPU load (12 busy processes, all cores) | 37 | **pass** |
| `ctrl_drop` under CPU load (12 busy processes) | 43 | **pass** |

Earlier on the same day, 10 consecutive traced `owner` runs on the final
join order had **zero unattributed packets** (§4.1). One of them failed
`binding_stale` (harness §4.5); the keepalive is now always on.

**`room_end`'s first sweep run** failed only "lease refused as `expired`": the
grant had ended 0.3 s *before* the deadline, through the companion's own copy
of it (the server signs the room deadline into the activation ticket, and the
core stops `activation_expired` when its clock reaches it), so no lease was
ever refused. That is a correct and safe ending — the check now accepts either
path, and three reruns passed (−0.8 s, +0.2 s, +0.1 s from the deadline, all
`activation_expired`).

Before the final sweep, each fault round also passed on its own while it was
being built (`g-*.log`); those runs are superseded by the table above.

### What each fault round proves

| Round | Fault | Measured |
|---|---|---|
| `flag_off` | `collaboration_control_enabled` turned off mid-grant (the kill switch) | authority ended in **2.6 s** (bound 4.3 s = one 3 s lease + one 0.8 s renewal + one sample); lease refused `not_found` (a disabled plane is absent); a new request 404s; server records `failed (disconnected)` |
| `room_end` | the room's own deadline arrives mid-grant | ended between **−0.8 s and +0.2 s** of the deadline, not at the grant's 10 minutes — by the ticket's signed deadline (`activation_expired`) or, if a renewal lands after it, the lease refused `expired`; server no longer holds it active |
| `ctrl_drop` | the controller's tab/network goes (no binding or input heartbeats, leaves LiveKit), then comes back under a new SID | authority ended in **0.4–0.9 s** (input heartbeat timeout); the old binding refuses the new SID **and is closed** (§3.1); the old binding cannot ask again (404); a fresh binding's request is only `requested` and the owner can decline it |
| `api_outage` | the Django process frozen with SIGSTOP for ~7 s, input still arriving | authority ended in **2.6 s** with no server help; **nothing injected** for the rest of the outage though moves kept coming; the API coming back did **not** revive it; the revoke then landed: `failed (disconnected)` |
| `crash` | the companion SIGKILLed mid-grant | server records `failed (disconnected)` from LiveKit's `participant_left` (§3.2); the meeting carries on |

Every round, faults included, also asserts afterwards: no input after the
ending; the grant was **not** ended by a protocol error first (§4.1); the
server no longer holds the grant `active`; the classroom's own non-Astra data
(the `raise-hand` style JSON on `publishData`) still reaches the owner; both
people are still connected; and, with webhooks, attendance holds only the two
people, the owner's attendance has exactly one interval (their companion's
join/leave neither reopened nor closed it), and LiveKit really did tell the
backend about the companion (`participant_joined`, `track_published`,
`participant_left`, all processed without error) — so the attendance check is
not vacuous.

## 3. Server defects found and fixed

### 3.1 A SID change refused the old binding but left it usable — `3a5765df`

`ctrl_drop` found it. A reconnected tab heartbeats its **old** binding with its
**new** SID and is told 409 `participant_sid_changed`, "register a new
binding" — but the record stayed live until its 6 s TTL. The old binding
could still open a control request, and that ghost request then blocked the
reconnected tab's real one as `request_pending` for up to 60 s.

`remote-control-protocol.md` §states already says a SID change takes
approved/active/paused grants to `failed` (`disconnected`). The heartbeat now
deletes the binding and runs the same cascade page-leave runs, then returns
the same 409. The frontend already rebinds on that 409
(`useCollaboration.js`), so no client change.

### 3.2 A crashed companion left its grant `active` for 10 minutes — `d4a54908`

`crash` found it. The only thing that ever ended a grant server-side was the
companion's own revoke; a dead companion sends none. The owner's page kept
saying "someone is controlling this computer" and the device's one live-grant
slot stayed taken until the grant's hard expiry. Nothing could inject — this
was availability and honesty, not safety.

The protocol says a crash takes the grant to `failed`. LiveKit's **signed**
`participant_left` for the companion's `rcdev_<host_binding_id>` identity is
the server's evidence, and the webhook already recognised the companion — it
returned early. It now ends every non-terminal grant on that one host binding,
on commit (the cascade must not run inside the handler's atomic block). It can
only end authority; a grant its own revoke already ended is left alone.

**Tests:** `sessions_app/tests_collaboration_e2e.py`, 14 tests over the real
routes and webhook handler. Run against the server *without* each fix: 6 of
9 fail for §3.1 and the crash test fails for §3.2; the rest are guards that
must pass either way (a correct SID still renews; only the binding's own
principal can trigger the close; another share, a malformed identity, an
already-ended grant and attendance are untouched).

**Regressions:** `python manage.py test sessions_app livestream` (settings
`config.settings_test`) — 769 tests, `FAILED (failures=5, errors=1, skipped=5)`. The 5 failures + 1 error are all
in the legacy `sessions_app.tests` module and are **identical on `HEAD`
without either change** (checked by running that module against the
unmodified views).

**Rollback:** two independent commits, no migrations, no flag. Revert either
alone; nothing else depends on them.

## 4. The harness was weaker than the product — and passed runs it should not have

Each of these made the run test the harness instead of the system. All fixed.

1. **🔴 False passes.** Every round's ending checks only asked "did input
   stop?" — and a grant killed early by a protocol error has stopped. Two runs
   that logged `reliable sequence gap` still exited 0. Every round now fails if
   the grant ended of a sequence gap or protocol error before the ending under
   test.
2. **No share heartbeat after approval.** The example stopped heartbeating its
   host binding once a grant was approved, so any grant older than a few
   seconds died of `binding_stale` (host). The app's share loop never stops
   (`app/src/share.rs`). Now it doesn't here either.
3. **Revokes never reached the server.** The example collected the core's
   revokes and dropped them; the app sends them (`app/src/pump.rs`). So every
   ending except the browser's own terminate left the grant `active`. Now sent,
   and the process waits for them before exiting.
4. **Watchdog tick on the network thread.** The tick shared a thread with the
   blocking lease call, so a hung API froze the tick too — an outage test would
   have measured that, not the product. Split, as the app does.
5. **Bindings not renewed in the plain rounds.** Real pages renew every 2 s;
   the harness only did in `resume`. The first lease then had to land within
   3 s of the controller binding's creation, and 1 run in 10 failed
   `binding_stale`. Always on now.
6. **A blocking subprocess on the event loop** (the harness's own Django
   pokes) froze the keepalive. Moved off the loop.
7. **The keepalive swallowed its own failures.** It now reports each distinct
   non-200 once.

### 4.1 The "first-packet flake" — explained

`RESUME-DESIGN.md` recorded `reliable sequence gap: got N, expected 1` in ~1
run in 4, cause unknown, with "logging in the pump's receive path" as the
next step. That logging (`E2E_DATA_TRACE=1`) shows it plainly:

```
DATA_OUT reliable seq=1 ...                      (controller)
DATA_IN  +58ms  topic=shiksha.rc.input.v1 seq=1 from=NONE
DATA_IN  +462ms topic=shiksha.rc.input.v1 seq=2 from=NONE
DATA_IN  +706ms participant_connected <controller>@<sid>
DATA_IN  +870ms topic=shiksha.rc.input.v1 seq=3 from=<controller>@<sid>
reliable sequence gap: got 3, expected 1
```

The packets **arrive**. LiveKit forwards a newly joined participant's data
before it announces the participant, so the companion's SDK delivers them with
no sender. The core correctly refuses to attribute them — but a silently
ignored packet does not consume its sequence number, so the first attributable
one is a "gap" and the grant ends. In passing runs the announcement was
already queued before the first packet.

* **Not** the token: giving the harness the real `can_publish=True` grant was
  tested and ruled out (3 of 10 still failed). Kept anyway, for fidelity.
* **Harness fix:** the controller joins the room at the start, as in a real
  class, rather than seconds before asking. With that: **10 of 10 runs had
  zero unattributed packets** (was 3 of 10).
* **Real-world exposure:** small but not zero. The window is the first few
  hundred ms after a controller joins LiveKit, and a real controller is
  normally in the class long before, with an owner's approval and a 3 s
  consent dwell in between. The case that can still hit it is a controller
  who joins (or reconnects) and is approved within seconds. The browser engine
  (`shared/src/collaboration/inputTransport.js`) does not wait for `ready` or a
  challenge before sending, so it would not avoid the window either.

**Proposed core fix — NOT implemented (safety path, wants the designated
reviewer, a mutation sweep and a Windows run):** treat a gap as fatal only
once a reliable packet has been accepted. While `reliable_last == 0`, the
first *attributed* packet establishes the floor (`reliable_last = seq - 1`)
instead of ending the grant. Why that is safe: nothing has been injected yet,
so no key or button can be held; sender, epoch, challenge freshness and
capture generation are still enforced on that packet; and every later gap
still ends the grant. Alternatives considered and rejected: buffering
unattributed packets (violates "never buffer stale input" and cannot be
re-attributed — the SDK does not say who sent them), and holding `ready`
(the browser engine does not wait for it).

## 5. Findings recorded, not fixed

* **The app's revoker tries once.** `app/src/pump.rs` sends one `terminate`
  and does not retry. If the API is *unreachable* (refused, not merely frozen)
  at that moment, the server keeps the grant `active` until its hard expiry
  unless something else ends it. §3.2 now covers the companion-gone case and
  leases cover input; what is left is the stale indicator and the occupied
  slot, which the owner's Stop clears. A bounded retry in the revoker is the
  fix; it is Windows-app code and was left for the Windows session.
  **FIXED 2026-12-09 (Windows session, unit-tested, not re-run live):**
  `pump::send_with_retry` retries a revoke after 0.5, 1, 2, 4 and 8 s (about
  15.5 s in all) when the server could not be reached, answered 5xx, 408 or
  429, or no access token was usable; any other 4xx, or a 2xx, ends it at once.
  It is bounded because one thread sends every revoke. **Driven live on Windows
  2026-12-09** (`E2E_SCENARIOS=api_outage` in `e2e/run.py`; the app's API goes
  through `relay.py --all`, which cuts it while the browsers' API is untouched):
  the gate closed 3.0 s after the cut (`stale_lease`), the API came back 2 s
  later, and the app logged `revoke of a grant reached the server after 3
  retries`; the grant is `failed (disconnected)` with `ended_by = device` at
  21:20:21.49, 1.5 s after the restore — the app's revoke, not the server's
  own sweep. Side effect seen: the ~5 s outage also ended the **share**
  (`share ended: ServerClosed`; the host binding's heartbeats lapsed), so a
  short API blip costs the owner their share, not only the grant. Recorded,
  not changed. **Changed 2026-12-09 (decision: a share rides out a short
  outage; control does not):**
  - **Server** (`host_bindings.HOST_RECONNECT_GRACE_SECONDS = 30`): a ready
    record is stored for 6 + 30 s, but `get()` hides it once its last heartbeat
    is older than 6 s. So for everyone else it lapses exactly as before: not
    listed, not requestable, vouches for no identity.
  - Only `heartbeat()` from the same device, with the same SIDs and
    generation, revives it. A changed capture still fails it.
  - `close()` reaches a lapsed share, so an owner's Stop during the outage is
    not undone by the reconnect.
  - **App**: gives up after 30 s instead of 5 s. After 4 s it adds
    "Reconnecting to Shiksha..." to the indicator, and removes it on the first
    good heartbeat.
  - Control still ends at once: a lease needs a heartbeat no older than 3 s.
  - Tests: `sessions_app/tests_host_binding_reconnect.py` (8), plus 226 related
    collaboration tests green.
  - **Live on Windows**, API cut for about 13.5 s, past the 6 s TTL: the gate
    closed `stale_lease` 3.5 s after the cut, and the revoke landed after 5
    retries. The app logged the reconnecting notice, then "Reconnected to
    Shiksha; the share continues". The share is `ready`, with no
    `share ended`. ALL PASS 8/8.
* **The controller is told `stale_lease`, not "the owner stopped it".** On an
  owner terminate the companion learns of it from the refused lease, so the
  controller's `stopped` reason is `stale_lease`. Pre-existing; affects only
  the wording the controller sees. **Changed 2026-12-09:** when a lease renewal
  is refused for good, the companion asks the server why (`GET grants/{id}/`).
  If the grant ended with reason `user_stop`, the controller is told the new
  `user_stopped` (core `StopReason::UserStopped`, from
  `TransportEvent::ServerUserStopped`). A pause is still a pause. Anything
  else, or no answer, stays `server_inactive`. The server cannot say *which*
  person stopped it (`ended_by` is only user/device/system), so the code says
  "a person stopped it", not "the owner". A `stale_lease` that wins the race
  (the lease runs out before the refused renewal comes back) still reads
  `stale_lease`. Tests: runtime 3, gate 1. The e2e owner rounds now expect
  `user_stopped`. **Live on Windows 2026-12-09** (`E2E_SCENARIOS=owner`): the
  owner's browser terminated the grant and the controller was told
  `user_stopped` 1.00 s later. The cursor did not follow and the share
  survived. ALL PASS (4/4).
* **One unexplained `binding_lapsed` (host) at activation**, in the run
  immediately after an `api_outage` run; the immediate re-run passed and it did
  not recur in the sweep. Recorded rather than guessed at.
* **A lapsed browser binding is not re-bound by the harness** after an
  outage (it heartbeats a 404 forever); the real `useCollaboration` re-binds on
  404. Harness only; no effect on any assertion.

## 6. Security test plan (T01–T24): what this covers

| Case (security-test-plan.md) | Here |
|---|---|
| Revoke with the companion unable to reach the server, still receiving input → stop by the lease deadline | **Pass** — `api_outage` (2.6 s, nothing injected while the API stayed down, no revival) |
| End the session / flip policy during an active grant → stop, no refresh around it | **Pass** — `room_end` (deadline), `flag_off` (kill switch) |
| Kill the controller browser / the companion process independently | **Pass** for the server and meeting side — `ctrl_drop`, `crash`. **Held keys released on a kill: NOT RUN** (needs the Windows input path and watchdog) |
| Replay under an old LiveKit SID | **Pass** server-side — `ctrl_drop` (old binding refuses the new SID, is closed, cannot ask again). Core-level replay is covered by the companion's own tests |
| Approval does not carry over a reconnect | **Pass** — the fresh request is `requested` and needs the owner again |
| Flood / malformed / NaN, lane loss and reorder | Not re-run here; covered by the core and RC-015 golden tests |
| T22 coerced consent, T23 stolen credential, T24 guest requester | **Not run** — need the native dialog / a policy decision |
| Transfer cases | Out of scope (RC-017+) |

## 7. Not done here — the Windows half of RC-016

**2026-12-09: two real browsers driven against real OS control, student → teacher.** See
[rc016-real-browsers.md](rc016-real-browsers.md). That run covered:
- pairing, sharing, request and approval, the pointer following the teacher, and Stop from the
  meeting;
- one fixed defect: a slow Allow was refused with `device_token_stale`;
- three recorded ones: notices covering the controlled video, a slow request push, and a wrong
  `--api-base` costing the pairing.

Still open from the list below: the other pairings, keyboard and clicks from a real browser, and
audio.

Needs a person at a Windows PC with the real companion (see
`TESTING-ON-WINDOWS.md`, `e2e/run.py`):

* real OS control A→B and B→A, and a teacher pair, with two real browsers and
  accounts (here: simulated browsers, all four pairings, `FakeInputAdapter`);
* the native consent dialog in the loop (here: scripted);
* held Shift/drag released when the companion or watchdog is killed;
* audio and video still working after stop/crash (here: the data plane and
  room membership only — the simulated browsers publish no media);
* CPU load on a real desktop capture (here: N busy processes on Linux, §2).

Then RC-016 is done; the next integration task after it is the deploy plan
(`REMOTE_FINAL.md` §3.5 — nothing in `sessions_app/collaboration/` is on
`main` or `dev`).
