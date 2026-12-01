# Continuing on Linux (Ubuntu)

**As of 2026-12-01.** The Windows-only work is finished as far as it can be without hardware
(see `WINDOWS-REMAINING.md`). Everything below can be done on Linux. Trust `git log` over this
page.

## 0. Set up

```bash
git clone <repo> && cd shiksha-backend && git checkout docs/shiksha-remote-plan-on-dev
sudo apt install -y build-essential pkg-config libssl-dev libclang-dev libx11-dev \
    libgl1-mesa-dev libxext-dev docker.io python3.12 python3.12-venv
# Rust via rustup. Python: use the project's pinned requirements (the Windows machine only had
# Python 3.15, so the backend was tested there against UNPINNED, newer packages).
python3.12 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
```

## 1. First, make sure it all builds and tests on Linux

Only `core` and `platform-windows` were type-checked for Linux from Windows; `transport`,
`livekit` and `app` have **not** been built on Linux since the share/coordinator/pump/harness
work. An earlier Linux run found four small cfg gaps; expect a similar handful.

```bash
cd shiksha-remote-companion
cargo check --workspace --all-targets && cargo test --workspace
```

The app's Windows-only modules (`control`, `share`, `coordinator`) and imports are `cfg(windows)`;
off Windows `AppInput` is `Unavailable("not_windows")`. Fix any residue and commit.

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

## 3. The real-room test (already passing)

```bash
./room-test/run.sh          # Docker livekit-server --dev; 23 checks, exit 0 = all passed
```

It uses only core/transport/livekit. It passed 4/4 on Windows against `livekit-server` v1.13.11.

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
