# Continuing on Linux (Ubuntu)

**As of 2026-12-01.** The Windows-only work is finished as far as it can be without hardware
(see `WINDOWS-REMAINING.md`). Everything below can be done on Linux. Trust `git log` over this
page.

## Update 2026-12-05 — read before §1

Done since this page was written (all pushed; see `BROWSER-DRIVE-2026-12-04.md`):

* **RC-015 has now been driven in a real browser.** Five client bugs were found and fixed; the
  canonical `shared/` branch is `astra-shared-canonical` (`node shared/sync.mjs --check` clean).
* The consent dialog shows an "Allow becomes available in N s" countdown.
* The "control ended" notice names the reason (`local_stop` is the owner's own computer, not a fault).
* The collaboration **snapshot now returns the full `Grant`** (`controller`, `target`, `reason`),
  as the contract says — backend `1cda28b`. The client's per-grant fetch is now redundant.
* Pause is now **held** by the companion and Resume works end to end on Linux with scripted consent
  (`E2E_SCENARIO=resume`, see `RESUME-DESIGN.md`). The UI still hides Pause/Resume
  (`PAUSE_SUPPORTED = false`) until the real native dialog is verified on Windows.

Still open on Linux: the early-packet harness race (`reliable sequence gap: got N, expected 1`, ~1 run in 4); whether to drop the client's redundant
per-grant fetch (touches `shared/` + all three apps). Still open and needs Windows: why the
"not approved" log line was absent in the failed runs — the code in `control.rs`/`coordinator.rs`
does print it, so suspect how the companion was launched (stderr lost).

## 0. Set up

```bash
git clone <repo> && cd shiksha-backend && git checkout docs/shiksha-remote-plan-on-dev
sudo apt install -y build-essential pkg-config libssl-dev libclang-dev libx11-dev \
    libgl1-mesa-dev libxext-dev libglib2.0-dev python3.12 python3.12-venv
# Rust via rustup. Python: use the project's pinned requirements (the Windows machine only had
# Python 3.15, so the backend was tested there against UNPINNED, newer packages).
python3.12 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
```

🔴 **clang 21 or newer is required, and your distro probably does not have it.**
`webrtc-sys` refuses to build against an older clang because libwebrtc ships a hermetic libc++
that needs 21. It is a real gate, not a version check to paper over: GCC ignores libwebrtc's
`trivial_abi` annotations and silently breaks the calling convention for `unique_ptr`/`shared_ptr`.
Ubuntu/Pop!_OS noble ship at most clang-20.

```bash
wget -qO- https://apt.llvm.org/llvm-snapshot.gpg.key \
  | sudo tee /etc/apt/trusted.gpg.d/apt.llvm.org.asc >/dev/null
echo "deb http://apt.llvm.org/noble/ llvm-toolchain-noble-21 main" \
  | sudo tee /etc/apt/sources.list.d/llvm-21.list
sudo apt update && sudo apt install -y clang-21 lld-21
```

🔴 **Then pin clang to a GCC whose libstdc++ headers you actually have.** clang-21 picks the
highest GCC *directory* it finds, which on noble is gcc-14 — but only gcc-13's C++ headers are
installed, so every C++ compile dies with `'algorithm' file not found`. Check with
`ls -d /usr/include/c++/*` and point at that version:

```bash
export CC=clang-21 CXX=clang++-21
export CFLAGS="--gcc-install-dir=/usr/lib/gcc/x86_64-linux-gnu/13"
export CXXFLAGS="$CFLAGS"
```

GLib/GIO link flags are already handled by `.cargo/config.toml` — see the comment there.

## 1. First, make sure it all builds and tests on Linux

**Done 2026-12-01: the full workspace builds and passes on Linux — `cargo test --workspace`
= 404 passed, 0 failed**, with the toolchain set up as in §0. That is the first time `livekit`
and `app` have been built anywhere but Windows.

```bash
cd shiksha-remote-companion
cargo check --workspace --all-targets && cargo test --workspace
```

🔴 **`cargo check` is not enough to call Linux green.** The GLib/GIO gap is a *link*-time
failure, so `check` passed clean for an hour while `cargo test` could not link a single binary
that touches libwebrtc. Always finish with `cargo test --workspace`.

🔴 **Watch the real exit code.** `cargo … ; echo "done"` reports the *echo's* status. Two runs
here looked like exit 0 while cargo had exited 101. Write `$?` somewhere you will read it.

The app's Windows-only modules (`control`, `share`, `coordinator`) and imports are `cfg(windows)`;
off Windows `AppInput` is `Unavailable("not_windows")`.

**2026-12-01 result on this box:** `cargo check --all-targets` and `cargo test` are green for the
four crates that build on Linux — `core` (including its test binaries), `transport`,
`platform-windows`, `watchdog` — 387 passing tests total, 0 failures. `livekit` and `app` **do
not build here**: `webrtc-sys`'s `build.rs` hard-fails because the prebuilt libwebrtc ships a
hermetic libc++ that requires clang 21 or later, and this box only has clang 18 (Pop!_OS 24.04 /
Ubuntu noble's own repos top out at clang-20). Fix: install clang-21 from `apt.llvm.org` (add its
noble repo, `apt install clang-21`) and point `CC`/`CXX` at it before building those two crates.
Treat this as a Linux setup requirement, not a code bug — nobody has fixed `webrtc-sys` itself.

## 2. Backend: run the tests properly and get the patches reviewed

```bash
export DJANGO_SETTINGS_MODULE=config.settings_test TEST_DB_PATH=/tmp/shiksha_test.sqlite3
python manage.py test sessions_app          # expect the 6 legacy sessions_app.tests failures
                                           # and the JWT alg test to be an artefact of the
                                           # Windows venv: confirm they pass here
```

Four unreviewed backend commits need a human owner: `Grant.policy` + OD-03 enforcement
(`f224cb04`), `pending_host_binding` + `room_label` (`76e7e78e`), the activation-ticket capture
binding + `print_control_public_key` (`d0955a55`), and their contract updates. Open decisions are
in `grant-session-policy-proposal.md` and `host-binding-discovery-proposal.md`.

## 3. The real-room test (passing on Linux as of 2026-12-01)

```bash
./room-test/run.sh          # Docker livekit-server --dev; 23 checks, exit 0 = all passed
```

**`ALL CHECKS PASSED` (23/23) on Linux**, including the checks that need real media: the
controller decoded 18 real frames at 640x360, keys and pointer moves reached the adapter through
the gate, a stranger's identical bytes injected nothing, Stop was honoured and the server told to
revoke, and a second grant died of `heartbeat_timeout` after 1.0s on the real clock. It had
previously passed 4/4 on Windows against `livekit-server` v1.13.11.

**No Docker needed.** `run.sh` only uses Docker to start the server; the harness itself doesn't
care. If `docker` is absent, drop the same binary in and skip that step:

```bash
# livekit-server v1.13.11, the version this harness is verified against
curl -sL https://github.com/livekit/livekit/releases/download/v1.13.11/livekit_1.13.11_linux_amd64.tar.gz \
  | tar xz -C /tmp && install /tmp/livekit-server ~/.local/bin/
~/.local/bin/livekit-server --dev --bind 0.0.0.0 --node-ip 127.0.0.1 &
SKIP_SERVER=1 ./room-test/run.sh
```

`--dev` mode uses key `devkey` / secret `secret`, which is exactly what `run.sh` and the
compose file default to, so nothing else changes.

## 4. What's left: a Linux-only full-stack run with no Windows code

🔴 **Most of this section's original premise is done.** `shiksha-remote-companion/e2e/`
(`run.py`, `lib.py`, `seed.py`, landed 2026-12-01: `2568ac6`, `7203090`, `2e0d565`, `4c0f987`)
already drives the **real backend over HTTP** instead of building claims by hand: real login,
cookies, CSRF, `Origin`, idempotency keys, and real LiveKit participants the server actually
checks (see `e2e/README.md`). It proved pairing -> share -> assistance request -> owner approval
-> native consent -> activation -> pointer/keyboard control on the real cursor -> every grant
ending (owner terminate, silent controller, Stop chord), plus key refusals — against the real
Django backend and a real LiveKit server, on real Windows hardware. Read `HANDOFF-NEXT.md` before
doing anything below; it is the current state, not this page.

What `e2e/` does **not** give you: it requires **Windows** (the app under test is the real
Windows companion binary, `run.py` polls the real cursor via `ctypes.windll.user32.GetCursorPos`,
and it needs a person at the keyboard to click the native Allow dialogs). So there is still no run
that proves the protocol end-to-end **on Linux with no Windows code at all** — the gap the
original task described is narrower than it was: only the companion side needs reinventing, not
the browser-simulation side.

1. Start Django (`daphne config.asgi:application`; note there is no device socket, the
   host-binding heartbeat reply carries `approved_grants`) with `settings_test`, a **persistent**
   sqlite file, `LIVEKIT_URL/KEY/SECRET` pointing at the dev server, and
   `COLLABORATION_CANONICAL_URL` equal to the exact base URL the harness signs against (it is the
   DPoP `htu`).
2. Play the **companion** with the real `transport` code on Linux: pair (`create_pairing`,
   browser confirm, `finalize`), heartbeat, see `pending_host_binding`, `begin`/`share`, join
   LiveKit, `report_ready`, read `approved_grants` from the heartbeat reply, `get_grant`,
   `activate_grant` (real signed ticket and lease), lease loop. Use `FakeInputAdapter` — there is
   no real Windows input/cursor to check against, so assertions are on packets/state, not
   `GetCursorPos`.
3. Reuse `e2e/lib.py` and `e2e/seed.py` for the **owner's and controller's browsers**: they
   already do real login/cookies/CSRF/idempotency and real LiveKit participants, and are plain
   Python with no Windows dependency — don't rewrite them.
4. Assert the same things `room-test/` and `e2e/` do, now against real tokens and real state, but
   entirely on Linux.

### What I learned about driving the live backend (so you do not rediscover it)

* **Auth is real cookies, not the test shortcut.** The tests use DRF `force_authenticate`; a live
  server needs `POST /api/accounts/login/` with `{email, password}` (user must be
  `is_verified`), which sets httpOnly JWT cookies (and a tracked session id, the JWT `sid`).
  Browser mutations then need: `GET {base}/csrf/` for the CSRF token, header `X-CSRFToken`, an
  `Origin` in `COLLABORATION_ALLOWED_ORIGINS` (and `CSRF_TRUSTED_ORIGINS`), and an
  `Idempotency-Key` header. Learners may need `POST /api/accounts/profile/select/` first (the
  `context`/`active_profile` claims).
* **Cache is process-local in `settings_test` (locmem).** Browser bindings, host bindings and
  consent state live in the cache, so the harness must go through the live server's HTTP, never
  poke Django from another process. The DB (sqlite file) can be shared for seeding.
* **Bindings need real LiveKit participants.** `POST bindings/` makes the server ask LiveKit's
  RoomService whether `identity` holds `participant_sid` in the room. The group-session
  identity is `{user.id}_{session.id}`, so the owner's and controller's LiveKit participants must
  be joined under exactly those identities, and you pass their real SIDs.
* **Flags and data to seed:** `GlobalSettings.collaboration_bindings_enabled` and
  `collaboration_control_enabled`; a `GroupSession` with `status="live"`,
  `session_type="instant"` and a `room_name`; participants; the owner's `PairedDevice` comes from
  real pairing.
* **Trust the server's key:** `python manage.py print_control_public_key`; the companion derives
  the `kid` itself (cross-checked against Python).
* **Real fixtures exist:** `crates/transport/tests/fixtures/server/*.json` are real serializer
  and token output; regenerate them when the contract changes (the dump trick: a temporary
  Django test that writes JSON, run once, delete).
* **Pairing endpoints:** `pairings/` (anonymous, DPoP), `pairings/confirm/` (browser, recent
  auth), `pairings/{id}/poll/`, `pairings/{id}/finalize/` (`local_confirm`), `device-token/`.

### Status: built and passing (2026-12-01)

`e2e/run_linux.py` + the `live_companion` example. **22/22, and repeatable** —
it unlinks previously paired devices first, because an account may hold only
five and every run pairs a new one.

```bash
# one-time: migrate + seed against a persistent sqlite file, then
#   livekit-server --dev   and   daphne -p 8100
E2E=.../e2e
export PYTHONPATH=$E2E DJANGO_SETTINGS_MODULE=settings_e2e
export E2E_DB=$E2E/work/e2e.sqlite3 SEED_OUT=$E2E/work/seed.json
export E2E_BASE=http://127.0.0.1:8100      # 8000 is usually taken already
python manage.py migrate && python $E2E/seed.py
cargo build -p shiksha-companion-livekit --features testkit --example live_companion
python $E2E/run_linux.py
```

Proven against real tokens rather than fixtures: anonymous DPoP pairing, the
browser's confirm, finalize, the device credential, `device-heartbeat`, a
participant binding whose SID the server verifies against LiveKit,
`host-bindings/` create, **the pending share arriving on the heartbeat reply**
(the only way a device learns of one — there is no device socket), `share`,
joining the real room through `core`'s `JoinPermit`, publishing a real screen
track, `ready` being accepted after the server checks the SID with LiveKit, the
owner enabling assistance, the controller requesting, the owner approving,
**the approval arriving on the host-binding heartbeat** (again, no socket),
`get_grant` with its one-use `consent_nonce` and the OD-03 policy
(`recording: off, broadcast: false`), `request::ready_from` accepting it,
`activate` returning a real signed ticket and first lease, and **a lease
renewal on the activation's epoch**.

`e2e/probe_browsers.py` is the browser half alone (10/10) — run it first to
tell "the stack is down" apart from "the companion is wrong".

🔴 **Three traps this run paid for, all in `settings_e2e`/the driver, none of
them in product code:**

* **`transaction_mode: IMMEDIATE` is required**, not just WAL and a busy
  timeout. SQLite returns `SQLITE_BUSY` *immediately*, ignoring the timeout,
  when a deferred transaction holding a read lock tries to upgrade to a write.
  With three writers (two 2s heartbeats and the browsers) it surfaced as a 500
  on whichever request lost — which reads as a bug in that endpoint.
* **Unlink devices first.** Five per account, one new one per run: the fourth
  run fails `device_limit_reached` and looks like a pairing bug.
* **The plane is not uniformly named.** Bindings use `binding_id` /
  `host_binding_id`; grants use `id`. The browser sees `ready: true`, the device
  sees a `state` string. Approval is at `grants/<id>/decision/`, not `/decide/`.

**Input and the endings are now covered too** (`E2E_SCENARIO=owner|silent|chord`,
default `owner`). The controller publishes real wire packets on the LiveKit data
channel — echoing a live `challenge` nonce from the companion's status packets,
with ordered reliable sequence numbers — and they are injected through the real
core into `FakeInputAdapter`. Each ending is then exercised and the gate checked:

| Scenario | Ending | Result |
|---|---|---|
| `owner` | browser `terminate/` with `user_stop` | 29/29, gate closed, injected 5 → 5 |
| `chord` | companion's own `owner_stop()` latch | 28/28, gate closed, injected 2 → 2 |
| `silent` | controller stops heartbeating, deadline ends it | 29/29, but see below |

Activation goes through `runtime::activate_grant` — the same call the Windows app
makes — so the ticket is really verified against the pinned server key and the
first lease really adopted, and the lease loop renews against the live server.

⚠ **`silent` is flaky on this stack: 2 runs in 3.** The failures are
`on_lease refused: NoOutstandingRequest` or a first lease rejected `Late` —
authority lapsing before the renewal lands, because a lease round-trip against
local sqlite sometimes exceeds the 3s lease bound. That is a property of this
environment, not a product bug; but it is worth knowing that the bound is
marginal here, and worth re-checking against Postgres before reading anything
into a `Late`.

🔴 **Four things the core refuses that cost an hour each.** All are the core
being right and the harness being wrong, and all present as something else:

* `capture_published()` must be called after publishing or activation is refused
  **`NoCapture`** — the ticket names a track and generation and the core compares.
* `DeviceIdentity.key_thumbprint` must be the REAL thumbprint of the device key
  (`dpop::thumbprint`). A placeholder is refused **`Ticket(WrongKey)`**, an empty
  one `WrongDevice`.
* **One clock.** `Mono` values are only comparable within a single `SystemClock`;
  building a second one for `activate_grant` makes the first lease's deadline
  meaningless and it is rejected **`Late`** — which reads as a slow server.
* `terminate/` takes `user_stop`, not `owner_stop`
  (`TERMINATE_REASONS`, grants.py:107).

## 5. Then the website (partly built — check before rebuilding)

🔴 **Corrected 2026-12-01.** This section used to read "`shiksha-frontend` has no Astra work.
Nothing is started." **That is false**, and it is the usual cross-repo staleness: the Astra docs
live in `shiksha-backend` and never learned what landed in the frontend repo. Verified by
`git log` in `shiksha-frontend` (branch **`Dev`**, not `main`):

| Already built and committed | Where |
|---|---|
| Control-plane REST client (grants, bindings, pairing, CSRF + `Idempotency-Key`, typed `CollaborationError`) | `src/api/collaborationService.js` (`bf2d355d`, RC-010) |
| Binding lifecycle, heartbeat/poll loop, signaling WebSocket via `getWsTicket` | `src/hooks/useCollaboration.js` |
| Consent/assistance UI: request, approve, pause, resume-intent, terminate, companion pairing | `src/components/live/assistance/*` (`01817891`, RC-011) |
| Wired into the live room | `src/components/live/GroupSessionClassroomUI.jsx` |

Related: `evidence/rc010-blocked-shared-tree-missing.md` reports RC-010 as **blocked** because the
sibling `shared/` tree is unversioned. That report is accurate *for the machine it was written on*
and misleading everywhere else — `shared/` has no remote and exists only on the original laptop,
where RC-010 was in fact completed. Do not read it as "RC-010 was never done".

**What is genuinely left is narrower than this section implied: input capture and the wire
protocol.** There are no mouse/keyboard handlers and no serialisation anywhere in the frontend;
`collaborationService.js` deliberately stops at consent ("only the companion can open an
injection gate").

### RC-015 status (2026-12-01): protocol done, UI written, NOT mounted

Two commits on `shiksha-frontend` branch **`Dev`**: `992e1f2d` (protocol) and
`95a66b6d` (capture surface).

| File | State |
|---|---|
| `src/collaboration/inputTransport.js` | done — envelope, two lanes, coalescing, heartbeat, releaseAll |
| `src/collaboration/coordinates.js` | done — letterbox inversion; dead area REJECTED, not clamped |
| `src/collaboration/inputTransport.test.js` | 18 golden tests, `npm test` (Node's own runner) |
| `src/components/live/assistance/RemoteInputSurface.jsx` | written, **mounted nowhere** |
| `assistance.css` | `sa-input-surface` styles added |

### ✅ Mounted in shiksha-frontend (`9dcb7382`). 🔴 The teacher app needs RC-011 first.

`ControlledScreen` wraps the spotlight and renders children unchanged unless
this user is the controller of an **active** grant AND the spotlight is the
companion's own `rcdev_<host_binding_id>` track. Frontend is done.

🔴 **The teacher dashboard is NOT a two-line mount — RC-011 was never
integrated there.** It now has the assistance *files* (synced 2026-12-01) but
nothing mounts them: `grep -rl AssistanceProvider` outside
`components/live/assistance/` returns nothing, and its
`GroupSessionClassroomUI.jsx` has zero `assistance` imports. `ControlledScreen`
calls `useAssistance()`, so it throws without a provider above it.

What the teacher app still needs, which is RC-011 work rather than RC-015:
`AssistanceProvider` around the room (session / participantSid / currentUserId
/ the `enabled` gate), `AssistanceMenu` in the control bar,
`ControlRequestDialog`, `ControlStatusBar`, and **the OD-01 disclosure at
admit — a hard requirement, not a nicety** (see the comment at
shiksha-frontend's `GroupSessionClassroomUI.jsx:155`). Then the spotlight wrap
is one line, as in the frontend.

Mount anchor there: `GroupSessionClassroomUI.jsx:603`,
`<div className="tgs-spotlight-main"><VideoTrack trackRef={screenShareTrack} />`.

Original note, still true of the file layout:

**It is in TWO apps now** —
`shiksha-frontend` and `shiksha-teacher-dashboard` each have their own
`components/live/GroupSessionClassroomUI.jsx`, and both are generated from
`shared/src/`, so **edit the canonical copy and sync**, never the app copies.

The tile is `GroupSessionClassroomUI.jsx` ~line 659: `{screenShareTrack ? (…)
<VideoTrack trackRef={screenShareTrack} />`. Three things make this a design
step rather than a wrap, all worth settling before writing code:

1. **`screenShareTrack` is the wrong track.** It is
   `trackRefs.find(t => t.source === ScreenShare)` — the FIRST screenshare in
   the room, which is usually a teacher presenting. The input surface must bind
   to the **companion's** track specifically: match the grant's `track_sid`, or
   the publisher identity `rcdev_<host_binding_id>`. Binding to the wrong one
   means capturing input over somebody else's video.
2. **`VideoTrack` is a LiveKit component, not a `<video>`.** `RemoteInputSurface`
   needs a real element to measure (`videoWidth`/`videoHeight` drive the
   letterbox inversion). Either get a ref through/around `VideoTrack`, or
   measure the rendered `<video>` child. Guessing here silently produces a
   wrong `contentBox` and a cursor that lands in the wrong place — the exact
   failure `coordinates.js` is written to make impossible.
3. **Mount only for the controller of an ACTIVE grant** — `useAssistance()`'s
   `active`, with `controller.user_id === currentUserId`. The owner must never
   get an input surface over their own screen.

Then **drive it** — do not ship it on reasoning. `e2e/run_linux.py` gives you a live companion on
this box with no Windows needed: engage the surface and watch the companion's
`INJECTED` count rise and the adapter's action list grow.

### 🔴 Two decisions, resolved 2026-12-01 with evidence

**1. The controller's app has NO collaboration code at all. This blocks RC-016.**

`shiksha-teacher-dashboard` has its own live classroom —
`src/components/live/GroupSessionClassroomUI.jsx`, reached at
`/teacher/group-session/live/:id` (`pages/GroupSessions.jsx`). Teachers do
**not** go through `shiksha-frontend`'s `/live/room/:id`. And that app has
none of RC-010/011: no `collaborationService.js`, no `useCollaboration.js`, no
`assistance/` directory.

So the consent surface shipped into the two apps where the **owner** is, and
into the public site, but not into the app the **controller** uses. As things
stand a teacher cannot request control at all, and RC-015's input engine is
currently in an app the controller never opens. There are three separate
classroom implementations (frontend, student, teacher); assistance exists in
two of them.

This is not a placement nit — it is a missing dependency for RC-016
("validate end-to-end group assistance"), which cannot pass without it.

**2. Therefore: these files belong in `shared/`, canonical + synced. Not
hand-copied.**

The question stops being a matter of taste once the answer to (1) is "at least
three apps". `shared/sync.mjs` exists for exactly this and says so: the copies
under `shared/src/**` are "the ONLY files anyone should edit"; apps receive
copies so builds stay self-contained. RC-010/011's two hand-copies are
**currently byte-identical** (`diff` is clean), which makes right now the
cheapest possible moment to consolidate — before drift starts and someone has
to reconcile three versions of a consent surface.

Move these to `shared/src/` and add entries to `SHARED_FILES`:
`api/collaborationService.js`, `hooks/useCollaboration.js`,
`components/live/assistance/*`, `collaboration/*`.

🔴 **BLOCKED on pre-existing drift — do not sync yet.** Measured 2026-12-01,
`node shared/sync.mjs --check` reports **3 drifted files**, all in
`shiksha-student-dashboard`, and a sync overwrites app copies from canonical:

| File | What a sync would change in the student app |
|---|---|
| `src/shared/ProfileSwitcher.jsx` | **restores `type="password"`** on the teacher-PIN input |
| `src/shared/SettingsModal.jsx` | teacher signup `/signup?role=teacher` → `/become-a-teacher` |
| `src/contexts/AuthContext.jsx` | 174 differing lines, incl. register/OAuth refresh-URL handling |

Nothing in the tree says whether those copies are *older* than canonical or
*edited in place* (the anti-pattern `sync.mjs`'s own header forbids). Either
way the overwrite is silent and user-visible — PIN masking and a signup route
are not cosmetic — so a person has to adjudicate each before the migration's
first step can run. `shared/` additionally has an uncommitted
`ProfileSwitcher.jsx` (`onBeforeLogout`) that is someone's in-progress work.

**Order of operations:** resolve the three drifts → commit/stash the
in-progress change → move the collaboration files to `shared/src/` → add
`SHARED_FILES` entries (`APPS_ALL` already covers all three apps) → sync →
`--check` → build all three apps.

### Other things that will bite

* **The data channel already carries an unrelated protocol** — `raise-hand` /
  `force-mute` JSON on `publishData`, received by `GroupSessionClassroomUI`'s
  `dataReceived` handler. Extend that dispatcher; do not replace it. Note this
  now exists in three classroom files, which is argument (2) again.

So, in order: the **browser input engine (RC-015)** — heartbeats every 250 ms from the start, echo
of live challenges, ordered reliable sequence numbers; the room harness's `Wire` type is a working
reference. Then RC-016.

🔴 **Transport seam to know about before starting RC-015.** Today the Astra control plane is REST
plus *its own* WebSocket, and **no Astra traffic uses the LiveKit data channel at all**. RC-015
will be the first. The data channel is already carrying an unrelated ad-hoc JSON protocol
(`raise-hand` / `lower-hand` / `force-mute` via `publishData`, sent from
`GroupSessionControlBar.jsx` and received by the `dataReceived` handler in
`GroupSessionClassroomUI.jsx`). That handler is a plain string-`type` dispatcher with no framing
or sequence numbers — extend it for the binary input protocol rather than replacing it.

Gating item for all of it: the backend patches being accepted.

## 6. Open contract decisions (need a named owner, not code)

* The recording/broadcast signal and the `known-on` policy (`grant-session-policy-proposal.md`).
* How a device discovers a pending share and what the owner is shown
  (`host-binding-discovery-proposal.md`).
* **Gap #4:** the device learns of a grant only from a notification event; a missed event across
  a reconnect is never recovered. Suggest `pending_grant` in the 2 s host-binding heartbeat reply.
