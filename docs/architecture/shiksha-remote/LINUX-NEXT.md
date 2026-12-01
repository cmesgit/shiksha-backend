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

## 4. The best next task: a full-stack run on Linux with no Windows code

The real-token fixtures found two seam bugs the unit tests could not. The same class of bug is
probably still hiding between the live Django server and the companion's protocol code. Extend
the room harness so it drives the **real backend over HTTP** instead of building claims by hand:

1. Start Django (`daphne config.asgi:application`; note there is no device socket, the host-binding heartbeat reply carries `approved_grants`) with
   `settings_test`, a **persistent** sqlite file, `LIVEKIT_URL/KEY/SECRET` pointing at the dev
   server, and `COLLABORATION_CANONICAL_URL` equal to the exact base URL the harness signs
   against (it is the DPoP `htu`).
2. Play the **companion** with the real `transport` code: pair (`create_pairing`, browser
   confirm, `finalize`), heartbeat, see `pending_host_binding`, `begin`/`share`, join LiveKit,
   `report_ready`, read `approved_grants` from the heartbeat reply, `get_grant`, `activate_grant` (real signed
   ticket and lease), lease loop. Use `FakeInputAdapter`.
3. Play the **owner's and controller's browsers** with `requests`/`reqwest` (see below) plus two
   LiveKit participants.
4. Assert the same things the room harness does, now against real tokens and real state.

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

## 5. Then the website (nothing is started)

`shiksha-frontend` has no Astra work. In order: the owner's "Share this computer" and enable
assistance screens; the controller's request/approval UI; the **browser input engine (RC-015)**
that sends the wire protocol over the LiveKit data channel (heartbeats every 250 ms from the
start, echo of live challenges, ordered reliable sequence numbers: the room harness's `Wire`
type is a working reference); RC-016. Gating item for all of it: the backend patches being
accepted.

## 6. Open contract decisions (need a named owner, not code)

* The recording/broadcast signal and the `known-on` policy (`grant-session-policy-proposal.md`).
* How a device discovers a pending share and what the owner is shown
  (`host-binding-discovery-proposal.md`).
* **Gap #4:** the device learns of a grant only from a notification event; a missed event across
  a reconnect is never recovered. Suggest `pending_grant` in the 2 s host-binding heartbeat reply.
