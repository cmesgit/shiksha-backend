# RC-015 driven in a real browser — findings (2026-12-04)

Closes the one open claim in `REMOTE_FINAL.md` §3.2: **pointer movement, keyboard,
left, right and middle click, scroll and the Stop chord now work from the real
page.** Getting there needed five frontend fixes (below), all pushed to
`shiksha-frontend` `Dev` and **ported to the canonical `shared/` tree** on
`cmesgit/shared`, now on **`astra-shared-canonical`** (`c5e6297`, fast-forwarded in as
`1212576`). The
**teacher dashboard** has them too (`c71f33d`, pushed) and was driven in its own
classroom. The **student dashboard** has them too (`ae834f4`, pushed) and its
**owner-side** classroom flow was driven end to end.

🔴 When this page and `git log` disagree, trust `git log`.

## Result

With the real companion on this Windows PC, a simulated owner, and the controller
as a **real browser tab** on `shiksha-frontend`'s `/live/room/:id`:

* The controller page offered **Request control**, the owner approved, and after
  the native consent dialog the grant went `active`.
* The status bar read "You are controlling e2e_owner's computer".
* One click engaged the surface (focus-only, nothing forwarded). Hovering the
  video then moved the **real** cursor to the mapped point, within ~1 px:

  | hover (u, v) | expected | actual |
  |---|---|---|
  | 0.526, 0.498 | (808, 429) | (809, 428) |
  | 0.250, 0.250 | (383, 215) | (384, 214) |

* Stop from the page's button ended the grant (`revoked`); a later hover left
  the cursor where it was.

Screen 1536×864 as seen by a DPI-unaware Python (`GetCursorPos`); the video was
1920×1080, `object-fit: contain`, filling its box exactly (no letterbox).

**Not covered:** any second machine. The first run injected
no clicks (the video shows the tester's own desktop); the follow-up used a safe
target window — see below.

## Follow-up run: clicks and keys (same day)

Same stack, but input went into a small always-on-top Tk window (so nothing could
reach the tester's own windows), which logged clicks and keystrokes.

| | result |
|---|---|
| pointer move | ✅ (above) |
| **keyboard** | ✅ `a` pressed in the page arrived in the remote window (`keydown KeyA` → `{code, down}` → injected) |
| **click** | ❌ before the fix: never arrived. The browser fired `pointerdown/up` and the transport published them, but the target logged nothing, even with the remote cursor confirmed inside its window |
| **click** | ✅ after the fix (`84dad76d`): one click through the engaged page landed at (629, 368), exactly the remote cursor, and a following `b` key arrived too |
| **right click** | ✅ landed at the remote cursor (629, 368); no stray left click logged |
| **middle click** | ✅ landed at (628, 381), the point the packet carried; no stray left or right click. 🟡 The event was **synthetic**: the browser pane's mouse tool has no middle-click action, so a `button: 1` `PointerEvent` pair was dispatched on the engaged surface from the page. Same handler, transport, wire and companion injection as a real one; it does not cover a physical middle button or the browser's own middle-click behaviour (autoscroll) |
| scroll | ❌ after the wire fix: still dropped (bug 5 below) |
| **scroll** | ✅ after `c9e763ba`: 3 notches down arrived as `-360` (3 × `WHEEL_DELTA`; negative is Windows' "down") |

### 4. Button and wheel wire shape — `inputTransport.js` vs the companion 🔴 (fixed, `84dad76d`)
The spec (`realtime-event-contracts.md` lines 30 and 41–42) and the companion's
`Body::Button` / `Body::Wheel` (`core/src/wire.rs:59-60`) require
`{button:"left"|"middle"|"right", down, u, v, motion_seq}`. The browser sends
`{button: 0, down, u, v}`: a **number**, and **no `motion_seq`**. The companion
cannot parse it and drops it without a visible error. The heartbeat's `buttons`
array carries numbers too (`[0]`) where the companion expects names.

The 18 golden tests in `inputTransport.test.js` encode the numeric shape
(`t.button(0, …)`, `buttons: [0]`), so they passed against the bug. Wheel had the
same missing `motion_seq`, and was also sent as kind `scroll` where the codec
only accepts `wheel`.

**Fix (`shiksha-frontend` `84dad76d`):** map `0/1/2` to `left/middle/right` (3 and
4 are never sent); send `wheel`; send `u`, `v`, `motion_seq` on both, flushing a
pending move first so `motion_seq` references the move just sent; send nothing
when no pointer position is known, and release held buttons at the last known
position. Tests updated to the real shape and extended: 23 pass. Ten generated
packets (key, buttons, wheel, heartbeat, moves, releases) also decode with the
companion's own `decode_input`, via a throwaway test that was not kept.

Also learned: a remote click applies at the packet's own `u,v`, so a click needs
no preceding move.

### 5. Wheel units — `RemoteInputSurface.jsx` vs the companion 🔴 (fixed, `c9e763ba`)
With bug 4 fixed, right click arrived but scroll still did not. The page forwarded
the raw DOM delta: one browser notch is ~100 px, and three notches arrived as
`dy: 300`. `wire.rs` accepts only `-10..=10` ("normalized logical wheel steps"),
so the companion rejected the packet as out of range and dropped it without a
visible error. The Windows adapter treats a step as one notch (`WHEEL_DELTA` 120)
and flips the sign itself, so the browser must send **notches, positive = down**.

**Fix:** `wheelSteps(delta, deltaMode)` in `inputTransport.js` — pixels/100,
lines/3, pages×10, clamped to ±10 — called by the surface; `scroll()` clamps too,
so a wheel packet is always decodable. Two new tests; 25 pass.

Horizontal scroll (same path, `dx`) was driven later from the teacher classroom — see
that section. Not covered: browsers whose pixel notch is not ~100 (Firefox reports
differently; the divisor is an approximation).

### The Stop chord (Ctrl+Alt+Shift+F12) ✅
Driven with a **physical** key press by the tester, with a live grant and the remote
cursor confirmed inside the test window (629, 368) immediately beforehand:

* the grant went `revoked`, `reason: local_stop` (the device ended it);
* the page dropped out of "You are controlling…";
* a hover afterwards did **not** move the cursor, which was nowhere near where a
  still-driven hover would put it (~(1172, 591)).

The target window logged `Control_L`, `Alt_L`, `Shift_L` and no F12, consistent with
the chord handler taking the F12 itself (not separately confirmed).

🟡 **One unexplained event:** the same window logged a single wheel event of `+120`
(one notch up) at (629, 368) — the remote cursor's exact position — during that run,
when no scroll was sent from the page. Possibly the page, possibly the tester's own
wheel or touchpad; not traced, and it did not affect the chord result. If a stray
wheel notch shows up in a later run, start from `RemoteInputSurface.onWheel`.

First attempt: the tester was asked to press it and nothing happened for 40 s; the
second attempt, with an explicit "press now", ended the grant at once. Treat the
first as a missed press, not a failure — it was not distinguishable from an ignored
chord, so the second attempt is the evidence.

## The teacher dashboard classroom (2026-12-05)

Driven as host and controller in `shiksha-teacher-dashboard`
(`feat/counsellor-console-v2`, `/teacher/group-session/live/:id`) with the five fixes
applied from the canonical files. Its shared copies were **byte-identical to the
pre-fix canonical files**, so it carried every bug above.

| step | result |
|---|---|
| room joins, "Set up remote assistance" present | ✅ (the `363f392` mount works) |
| Request control → "Waiting for e2e_owner" dialog | ✅ |
| owner approves, control dialog answered | ✅ grant `active` |
| "You are controlling e2e_owner's computer" + Stop control | ✅ |
| pointer move into the remote test window | ✅ (627, 380) |
| left click | ✅ logged at (627, 380) |
| key `t` | ✅ arrived |
| scroll down, 3 notches | ✅ `-360` at (626, 380) (3 × `WHEEL_DELTA`; negative is Windows' "down") |
| scroll up, 1 notch | ✅ `+120` at (626, 380) |
| scroll right, 3 notches | ✅ `+360` at (626, 380), carrying Tk's Shift modifier (how Tk reports a horizontal wheel, so the companion injected a real `MOUSEEVENTF_HWHEEL`) |
| scroll left, 1 notch | ✅ `-120`, Shift modifier; right is positive, left negative |
| right click | ✅ at (627, 380); no stray left click |
| middle click | ✅ at (628, 381); no stray left/right click, wheel or keys. 🟡 **Synthetic** `button: 1` pointer-event pair dispatched on the engaged surface (the pane's mouse tool has no middle click), same caveat as the frontend row |
| Stop chord (Ctrl+Alt+Shift+F12) | ✅ grant `revoked`, `reason: local_stop` within 1 s; the page left "You are controlling…"; a later hover did not drive the cursor. 🟡 **Synthetic** key events (`keybd_event`, all keys released in a `finally`), sent at the tester's request after one 40 s wait with no physical press — so it exercises the hotkey handler, not the physical keyboard path (that was verified in the frontend classroom) |

Committed as `c71f33d` on `feat/counsellor-console-v2` (five files only; that branch
carries unrelated work) and pushed.

🟡 **A grant ended by itself ~30 s after going active:** `state: failed`,
`reason: disconnected`, ended by the device; companion log
`lease renewal failed: server 409 binding_stale`. **Cause not determined.** The
server accepts a lease only if the binding's last heartbeat is at most 3 s old
(`BINDING_LEASE_FRESHNESS_SECONDS = 3`, `bindings.py`) and the browser heartbeats
every 2 s, so one late heartbeat ends control. That thin margin is a hypothesis, not
a finding: the access log showed no failed request near the end and is buffered, so
I could not tell which binding went stale. The frontend app held grants for 30 s up
to ~2 min in earlier runs.

**Re-run (same day): did not reproduce.** One grant stayed active ~4.5 min: ~110 s
fully idle, then the engage click, two hovers and screenshots, then a left click and
a key into the logging window (the same sequence that preceded the failure), then 70 s
more. A recorder in the page (an `XMLHttpRequest` wrapper plus a 500 ms timer) logged
**138 binding heartbeats, all `200`; longest gap 2,002 ms (none over 2,500 ms);
slowest response 33 ms; the page's timer never stalled for more than 513 ms.** So the
browser kept the binding well inside the 3 s limit, and the 2 s versus 3 s margin did
not bite. Treat the original end as an **unreproduced one-off**: the cause stays
unknown, and a single slow heartbeat remains a plausible trigger because there is only
one heartbeat of slack. Not worth changing the constants on this evidence; worth
watching for in the next long run. The recorder was a throwaway page script, not
kept: wrap `XMLHttpRequest.prototype.open` and `send`, and log each `/heartbeat/`
request's start time, duration and status.

Scroll and right click were driven in a later run (same day) on a fresh grant. The
run before it lost its control dialog to the 30 s approval window (grant `expired`,
log `Denied(Expired)`); the next request, answered in time, went through. During
that run the foreground window was Claude, not the test window, so **no keys were
sent** — wheel and right click go to the window under the cursor, which was the
always-on-top test window. Middle click was driven in a third run the same day, on a
grant whose control dialog was answered first time. The Stop chord was a fourth run.
The test window logged **no keys** for the synthetic chord, i.e. the system hotkey took
the F12 and the modifiers never reached a window.

Horizontal scroll was a fifth run, and it needed three control requests. The first two
ended **exactly 5.1 s after approval** with `local_stop` and no `active` state, even
though the tester waited ~4 s. Reading `consent.rs` explained it: the control dialog
opens with **Deny focused and Allow disabled**; **Tab only reaches Allow once the 3 s
dwell is over** (before that it leaves focus on Deny); and **Enter or Space on Deny
denies the request**, which the companion reports as `local_stop`. The dialog also
opens a few seconds *after* the browser's "Request control" click (the companion hears
about the approval on its heartbeat), so a count that starts from the click can end
before the dwell does. The third request, with Tab pressed once after Allow looked
enabled, went active in ~5 s. This is inferred from the code and the timing; the
dialog itself was not observed.

**Setup that was needed here (none of it a repo change):**
* The seeded teacher had the `TEACHER` role but **no `TeacherProfile`**, so teacher
  mode answered `no_teacher`. Created and approved one (academy track) in the local
  test database.
* The classroom passes `audio={isHost}` to `LiveKitRoom` and treats a denied mic as
  fatal (`NotAllowedError` → "Unable to join group session"). 🟡 That also means a
  real host who denies mic permission cannot enter the room; worth its own look.
  The browser pane blocks the mic, so a silent fake stream was injected by the
  throwaway Vite config.
* The teacher app redirects unauthenticated or non-teacher-context users to the
  hosted dev site (`dev.shikshacom.com`); the redirect URLs were pointed at
  localhost so nothing was entered there. Cookies on `localhost` are shared across
  ports, so one login serves both apps.
* **The share dialog expires 30 s after it opens** (`APPROVAL_DEADLINE_MS`), with
  `Denied(Expired)` and nothing else in the log. Two re-run attempts lost to it before
  the tester clicked **Allow with the mouse** (mouse movement only matters once a
  grant is active; the control dialog still wants the keyboard).
* The overnight session end left the owner with `left_at` set, so binding returned
  `409 presence_stale`; cleared in the test database. Re-run `seed.py` (it needs
  `REPO` and `SEED_OUT`) to bring the session back to `live`.

## The student dashboard classroom, owner side (2026-12-05)

There the student is the share **owner**, so this is a different test from the other two
apps: the real student UI (`shiksha-student-dashboard` `Dev`, `ae834f4`,
`/group-session/live/:id`) as `e2e-owner` in learner context, with the controller
simulated by a script (`e2e-controller` joins the room, waits for the owner's share to be
ready and open, requests control, and reports grant states). The seeded student already
had a learner profile; one `POST /api/accounts/login/` put the browser in learner context.

| step | result |
|---|---|
| classroom loads, "Set up remote assistance" | ✅ |
| setup dialog lists the device | ✅ **Online** (it first showed Offline for a few seconds after the companion started; reopening fixed it) |
| "Allow remote assistance" → native share dialog → Allow | ✅ page shows "Display shared; control not allowed yet" |
| untick "Stop people asking to control my computer" | needed (see finding 1) |
| controller requests → in-page consent dialog | ✅ "Allow e2e_controller to control your computer?", lists what they can do ("Move the mouse pointer") |
| Allow in the page → "Confirm on your computer" | ✅ |
| native control dialog answered (Tab once after the dwell, Enter) | ✅ grant `active` |
| status bar | ✅ "e2e_controller is controlling your computer" with **Stop control** and **Pause** |
| Stop control in the owner's page | ✅ grant `revoked`, `reason: user_stop`; page back to baseline, the box stayed unticked |
| **Pause** in the owner's page (before the fix) | ⚠️ the bar changed to "Control paused — input stopped" with "Resume — needs confirming on your computer", the server recorded `paused`, and **~1 s later the grant ended `failed` / `disconnected`** (finding 6) |
| **Resume** | not testable: the grant was already terminal; **not implemented** in the companion (see "Fixes verified" below) |
| after the fixes: owner's bar while active | ✅ only **Stop control** is offered (no Pause) |
| after the fixes: a pause (sent through the API) | ✅ controller sees `stopped owner_paused`; the grant ends `revoked` / `user_stop`, not `failed` / `disconnected` |
| after the fixes: the owner's page once the grant ended | ✅ "Control stopped. Control was stopped." with Dismiss |
| OD-01 admit disclosure | not exercised (it renders on the host's join-request list, i.e. the teacher side) |

No input was injected in this run: the controller script sent heartbeats only.

**Findings**

1. ✅ **Fixed 2026-12-08** (shared `d9313eb`: positive "Let people in this meeting ask to control my computer" switch, off by default, a missing field counts as off). 🟡 **The UI and the server disagree about the default.** The owner's UI computes
   `allowRequests = myHostBinding?.allow_requests !== false`, i.e. "allowed unless told
   otherwise", but the server's snapshot reports `allow_requests: false` until the owner
   enables it. So after sharing, the box "Stop people asking to control my computer in
   this meeting" is **ticked** (requests blocked), and a new owner has to **untick** it
   before anyone can ask. A tick that means "block" and is on by default reads backwards.
2. 🟡 **An incoming request took a long time to appear** in the owner's page. The
   in-page dialog was first seen **13.0 s** after the controller script started (about
   11.5 s after its request). In the next two runs Allow became clickable and was clicked
   **11.2 s** and **16.3 s** after the request, which includes the dialog's own dwell, so
   those two are upper bounds on the delay. That is the same order as
   `SNAPSHOT_MS = 15000`, the polling **backstop**, rather than the live events the code
   comment says drive the common case. It is not proof: the notification WebSocket did
   connect (`WSCONNECT /ws/collaboration/v1/`), and it is unknown whether its events do
   not arrive or the local Vite `/ws` proxy drops them. Worth checking on a real
   deployment before relying on the feature: an owner could miss a 30 s consent window.
3. 🟡 **The owner's "Control stopped" notice cannot fire.** `AssistanceProvider` shows
   `EndedNotice` ("Control stopped. …") only for a terminal grant it first saw live, and
   it decides whether the grant involves this user from `g.controller` / `g.target`. The
   snapshot's grant rows carry **no** `controller` or `target` at all (see bug 2), and the
   `useCollaboration` patch fetches full grants only for the *live* states
   (`requested|approved|active|paused`). A terminal row therefore never matches the
   user, and the notice never shows. Observed: after a `failed`/`disconnected` end, and
   again two minutes after the paused-then-failed grant, the owner's page showed no
   notice, only its baseline. (An `expired` grant that was never live is *meant* to be
   silent.) This is inferred from the code plus the absence of the notice, not from a
   debugger. A client fix is small: fetch and cache full detail for any grant row that
   lacks parties, not only live ones.
   **Fixed** (`useCollaboration.js`, see "Fixes verified"): a finished grant the page saw
   live is now fetched in full (cached per id@version), so the notice matches the user.
   Old finished rows the page never saw live are still not fetched.
4. The first request ended `expired` because the native dialog went unanswered; the
   expiry **was** logged by the companion this time (`not approved (Declined { outcome:
   Denied(Expired) ... })`), unlike a denial by Enter on Deny.
5. 🟢 *My script's fault, not the product's:* the next attempt went `active` and ended
   1.1 s later as `failed`/`disconnected`, because the controller sent no input
   heartbeats and the companion ends a grant after `HEARTBEAT_TIMEOUT_MS = 1000`. With
   heartbeats (still no moves, clicks or keys) the grant held until Stop.

6. 🔴 **Pause ends the grant instead of suspending it.** Clicking Pause in the owner's
   page moves the server record to `paused` (`reason: user_pause`); about **1 s later** the
   companion ends it: final state `failed`, `reason: disconnected`, `ended_by: device`
   (version 1→5: requested, approved, active, paused, failed; `ended_at` one second after
   the pause). The companion log reads `lease renewal failed ...: server 409 not_active`,
   and the controller was sent `STATUS stopped server_inactive` at the moment of the
   pause. **Cause (from the code):** the companion keeps renewing its lease; a paused
   grant answers `409 not_active`; `classify_lease_error` maps `not_active` (with
   `stale_epoch`, `capture_lost`, `expired`, ...) to `AuthorityGone`, which becomes
   `TransportEvent::ServerInactive` and then `StopReason::ServerInactive`, and
   `server_reason()` reports that to the server as `disconnected`, a **terminal** reason.
   `remote-control-protocol.md` says the opposite: *active → paused* "hold reservation
   ≤60s", then *paused → active* on resume intent plus a native confirmation; `failed` /
   `disconnected` is for a disconnect, SID change, capture loss or crash and "never
   reactivates". So the owner's **Resume button cannot work**: by the time it could be
   pressed the grant is terminal. The companion's own test
   (`lease_errors_classify_the_way_the_server_means_them`) pins `not_active` as
   "authority gone", so this looks like an unhandled case rather than a regression.
   Not checked: a pause started on the companion's own side (the spec's "owner local
   pause", which closes the gate first), and whether the controller's heartbeats change
   anything (the companion hears about the pause from the server either way).
   **Resolved the honest way** (see "Fixes verified"): the companion has no resume, so a
   pause still ends control, but as an owner stop (`user_stop`, `revoked`) and the owner's
   UI no longer offers a Pause or a Resume that cannot work. **Real resume is not built.**
7. 🟡 **The device flapped Online/Offline** while the companion was running and healthy:
   polling `GET /devices/` every ~2.5 s gave Online 6 times and Offline twice in eight
   samples. The setup dialog reads the list once when it opens, so it twice showed
   "Offline - Open the companion app" for a running companion and needed a close/reopen.
   Likely the online window is close to the heartbeat period; not investigated.

8. 🔴 **A key release ended the grant (`local_activity`).** The companion's input monitor
   (`platform-windows/src/provenance.rs`, `PhysicalState::on_key`) treated every real key
   event as owner activity, **key-ups included**. The owner approves the control dialog with
   a key press, the grant activates within milliseconds, and the **release of that same
   Enter** then arrived as "the owner used the keyboard" and ended the grant a second after
   it began (`revoked` / `local_stop`, controller told `stopped local_activity`). Whether
   the release landed before or after activation is a race, which is why some runs
   survived. It ended four runs in a row, and an A/B (the original companion, without the
   pause change) failed identically, which ruled the pause change out. **Fixed:** a key
   release is no longer activity; every real keystroke still has a key-down that counts,
   modifier held-state still sees releases, and a release alone never vouches for an
   approval. Three new tests; the monitor's 17 tests pass. 🔴 This edit is in the
   local-input safety monitor and wants a human reviewer: it can only make the monitor
   stop ending grants on a release, never approve anything.

**Setup used (none of it a repo change):** `run_controller.py` (scratchpad, not kept); the
student dev server on `localhost:5173` through a throwaway Vite config with the same
`/api` and `/ws` proxy; and the companion started by hand with `--api-base ... --dev-http
--trust-key ...` (no `--pair`, the device was already paired).

## Fixes verified (2026-12-05)

Verified live in the student classroom, owner side, with a scripted controller:

* The owner's bar offers only **Stop control** while a grant is active.
* A pause sent through the API ended the grant **`revoked` / `user_stop`** (ended by the
  device, version 5), and the controller received `stopped owner_paused`. Before: `failed` /
  `disconnected`.
* Once the grant ended, the owner's page showed **"Control stopped. Control was stopped."**
  with Dismiss.
* The grant survived the owner's approving Enter (no `local_activity`).

| change | where | commit |
|---|---|---|
| a pause ends control as `OwnerPaused` → `user_stop` (new `ServerPaused` event, grant lookup on `not_active`); key release is not activity | `shiksha-backend` `docs/shiksha-remote-plan-on-dev`, `shiksha-remote-companion/crates/{core,transport,platform-windows}` | `95ff580e` |
| ended-notice fetch + `PAUSE_SUPPORTED = false` | `cmesgit/shared` `astra-shared-canonical` (fast-forwarded) | `8abe779` |
| the same two web files | `shiksha-frontend` `Dev` / teacher `feat/counsellor-console-v2` / student `Dev` | `b3f7b6c1` / `1b8fd68` / `82cc904` |

Tests: the companion's core and transport suites (every target) and the platform-windows
provenance tests (17) pass; `node shared/sync.mjs --check` passes across the three apps.

**Update 2026-12-07 — Resume IS now built and mostly verified.** The Linux machine built it (held
pause, `resume_grants` in the host heartbeat reply, `/resume/` behind the same native dialog, new
epoch; see `RESUME-DESIGN.md`), and 9 of 10 rows were then driven on real Windows with the real
dialogs (`evidence/resume-windows-2026-12-07.md`). Only the restart-then-Resume row is unproven, so
`PAUSE_SUPPORTED` is still `false`. The paragraph below is the 2026-12-04 state, kept for history.

**Still not built: real Resume.** It would need a device `resume` call, a native
re-approval dialog, a fresh epoch and lease, resume intents surfaced to the companion (the
host heartbeat reply would have to list them, as it lists approved grants), and core
changes with tests, and it is security-sensitive. `PAUSE_SUPPORTED` in
`ControlStatusBar.jsx` is the switch to flip when it exists.

**Pitfalls in the test scripts** (mine, not the product's; worth knowing if you reuse them):
* The companion ends a grant if no valid controller heartbeat arrives within **1 s** of
  activation, so the script must notice `active` quickly (poll every 0.1 s while approved).
* Heartbeats must echo the grant's real **`capture_generation`**. `e2e/run.py` hardcodes
  `1` (line 221), which is only right for the first share after the companion starts; any
  re-created share needs the value from `GET /grants/{id}/`, or every heartbeat answers
  `error: stale_capture` and the grant times out.
* The owner's approving key must not be followed by other input (see finding 8).

## Bugs 1–3, found first (the simulated harnesses cannot see them)

`run.py` / `run_linux.py` simulate both browsers, so none of these could appear
there. All of them were in files that are **generated copies of `shared/`**, so each
fix was also made in the canonical `shared/src/**` (see "Local state" below);
otherwise a sync would revert it.

### 1. Endless rebinding — `src/hooks/useCollaboration.js` 🔴
The binding effect lists `refresh` in its dependencies. `refresh` depends on
`bindingId`, and the effect calls `setBindingId`. Every successful bind therefore
tore the binding down and recreated it: ~90 requests/s, the provider never
settled, "Request control" never stayed on screen.

Local patch: read `refresh` through a ref (`refreshRef`) and drop it from the
dependency list.

### 2. Snapshot shape mismatch — same file + `AssistanceProvider.jsx` 🔴
The server's snapshot is the contract's compact shape; the UI reads another one.

| | server sends | UI reads |
|---|---|---|
| host id | `host_binding_id` | `id` |
| host owner | `owner.user_id`, `owner.display_name` | `owner.id`, `owner.name` |
| host ready | `ready: true` | `state === "ready"` |
| grant parties | **absent** from snapshot grants | `grant.controller.user_id`, `grant.target.user_id` |

Without the first three no host is offerable; without the last, `incoming`,
`outgoing`, `active` and `ControlledScreen` can never match the user.

Local patch (client side, in `refresh`): map hosts to the UI shape, and fetch each
**live** grant (`requested|approved|active|paused`) in full from `GET /grants/{id}/`,
cached per `id@version`. The full grant carries `controller`/`target`.

🟡 Design call still open: the alternative is to have `_own_grants` in
`sessions_app/collaboration/views.py` include `controller`/`target`, which removes
the extra request per state change. The client patch is correct either way.

### 3. Doubled `/api` — `src/api/collaborationService.js` 🟡 (fixed, `63df6b04`)
`BASE = "/api/sessions/collaboration/v1"` is appended to an axios `baseURL` that
already ends in `/api` (`urls.js` says so explicitly), so every call goes to
`/api/api/sessions/...` and 404s. During the first runs a throwaway Vite config
proxied `/api/api` → `/api` to get past it.

**Fix (`shiksha-frontend` `63df6b04`):** `BASE = "/sessions/collaboration/v1"`,
the relative form `groupSessionService` already uses. Verified in the browser:
csrf, bindings, snapshot, ws-ticket and heartbeat all hit
`/api/sessions/collaboration/v1/...` and return 200/201 (ws-ticket was a 404).

Not checked: whether a production proxy rewrote it, masking the bug there. The
student and teacher dashboards share `urls.js` (`API_URL` ends in `/api`), so they
carried the same bug. Confirmed later by cloning both: their shared files were
byte-identical to the pre-fix canonical ones.

## What the failed runs actually were

Four runs ended with the grant `revoked`, `reason: local_stop`, `ended_by: device`,
about 6 s after the request, with nothing printed in the companion log. The run that
worked differed in one way: the tester waited ~4 s after the dialog appeared before
answering. `CONSENT_DWELL_MS` is 3 s, and Enter/Space cannot approve before it.

🔴 **That is the likely cause, not a proven one.** Two things to note either way:

* An early answer ends the grant with no log line. `control.rs` terminates with
  `local_stop` on a failed `kit.ask`, and `coordinator.rs` prints
  `grant …: not approved (…)` — but that line never appeared. Either stderr is lost
  on that path or the cause is elsewhere. Worth a look before T22.
* A dwell that silently kills the request, with no hint in the browser, will read
  as "broken" to a real user. The consent UX needs to say "wait 3 s". **Strengthened by
  the horizontal-scroll run:** the mechanism is a Tab pressed too early, or Enter on
  the default-focused Deny, ending the grant as `local_stop` with no log line, and
  the browser just shows the request vanish. That happened to the tester repeatedly
  across these sessions, following written instructions. Consider a visible "Allow is
  available in N s" on the dialog, and a reason shown to the controller (the grant
  already records `local_stop`).

Also seen and explained:

* `device_proof_invalid` at pairing — daphne started without `E2E_BASE`, so the
  server's canonical URL (`htu`) said port 8000 while the app signed for 8100.
  Start daphne with the **same** `E2E_BASE` as the harness.
* A stale daphne on the port keeps the old setting; `taskkill` by PID, not image.
* Share request TTL is ~30 s: the owner must answer the share dialog promptly.
* `local_activity` ends control on any physical mouse movement, including the
  Allow click — answer dialogs by keyboard.

## Reproducing

1. `livekit-server --dev --node-ip 127.0.0.1` (v1.13.11).
2. Backend with `settings_e2e`, `E2E_BASE=http://127.0.0.1:8100`, daphne on 8100.
3. `shiksha-frontend` `Dev`, `VITE_ASSISTANCE_ENABLED=true`, dev server on
   `localhost:5173` (matches `settings_e2e` origins). `VITE_API_URL` must be the
   backend's `/api`; the run used a same-origin Vite proxy (`/api` → `:8100`,
   `VITE_API_URL=http://localhost:5173/api`) so the login cookies are first-party.
   The old `/api/api` rewrite is no longer needed.
4. Companion paired; share dialog → Allow (keyboard, quickly).
5. Log the controller in, open the room, click **Request control**, answer the
   control dialog **after ~4 s**, then click the video once and move the pointer.

Python 3.15 note: `requirements.txt` pins `psycopg-binary==3.3.3`, which has no
wheel there; the run used relaxed pins.

## Local state left behind

Nothing uncommitted in the frontend. All five fixes are on `origin/Dev`: bugs 1–2
`73442c91`, bug 4 `84dad76d`, bug 3 `63df6b04`, bug 5 `c9e763ba`.

**Ported to the canonical `shared/` tree (2026-12-05):** `cmesgit/shared` branch
`astra-browser-drive-fixes`, one commit `c5e6297` off `astra-shared-canonical`
(`f7ec60d`), touching `useCollaboration.js`, `collaborationService.js`,
`inputTransport.js` + its test, and `RemoteInputSurface.jsx`. The frontend copies
were exactly canonical plus these changes, so it was a straight copy; the
canonical collaboration tests pass (25). See `SHARED-TREE-SYNC.md` for that tree.

**Merged (2026-12-05):** `astra-shared-canonical` was fast-forwarded from `f7ec60d` to
`1212576` (no force; `main` and `rc011/assistance-consent-ui` untouched), so a sync
from the canonical branch no longer reverts the fixes. `1212576` also changes
`sync.mjs` (skip an app that is not checked out; compare modulo CRLF/LF) and adds a
"Working across machines" section to that repo's README. `D:\shiksha\shared` on the
machine that did this work is a clone of it, next to the three apps, and
`node shared/sync.mjs --check` passes there. See `SHARED-TREE-SYNC.md`.

Nothing is owed on the three apps: the teacher dashboard is `c71f33d`
(`feat/counsellor-console-v2`) and the student dashboard is `ae834f4` (`Dev`), both
pushed, both straight copies of the canonical files, 25 collaboration tests passing in
each. Still open about `shared/`: the original laptop's local tree has not adopted
`1212576` yet (see `SHARED-TREE-SYNC.md`), and the repo's default branch is still
`main`, the unrelated older tree.

Still untested: a physical middle button (autoscroll on
`pointerdown` button 1 was not checked), a **physical** chord press from the teacher
page (synthetic was verified there), **Resume** (not implemented, see "Fixes verified"), a
pause started on the companion's own side, a second machine, and the
student classroom's controller-side input (the student app is the owner there; input
is covered by the other two apps). The one `binding_stale` end above did not reproduce
and is unexplained.

The test window that received the injected input is not kept (it lived in the
session scratchpad): an always-on-top Tk window that logs left/right clicks, wheel
events and key symbols with screen coordinates. `e2e/keytarget.py` is the existing
key-only equivalent.
