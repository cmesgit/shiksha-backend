# Shiksha Remote companion: hand-off guide (2026-12-01)

Start here if you are picking this up. It says what is true now, how to prove it, what is left,
and the traps. When this page and `git log` disagree, trust `git log`. Older detail lives in
[HANDOFF.md](HANDOFF.md) (history), [WINDOWS-REMAINING.md](WINDOWS-REMAINING.md) and
[LINUX-NEXT.md](LINUX-NEXT.md).

## 0. 🔴 START HERE

🔴 **2026-12-09: RC-018 (the browser half of private transfers) is built, unit-tested and
building green in all three web apps — and NOT yet driven in a real browser.** Branches
`rc018/private-transfers` (shared) and `feat/rc018-private-transfers` (the three app repos),
cut from each repo's `Dev`. 38 new tests;
teacher-dashboard `vitest run` 104 → 142 passing with no new failures. **Binding discovery was
DECIDED by the owner on 2026-12-09**: the two tabs ask each other over the LiveKit data channel,
directed to one identity and never a broadcast, on `shiksha.collab.bind.v1` — now ratified in
[realtime-event-contracts.md](realtime-event-contracts.md) §"Browser↔browser binding discovery",
which is the source of truth for the topic and both frames. The REST alternative
(`GET participants/`) was not taken and stays the fallback.
Detail: [evidence/rc018-private-transfer-ui.md](evidence/rc018-private-transfer-ui.md) §1.
**Next: a real two-browser run of it**, then RC-019 (durable transfers).

🔴 **2026-12-09: RC-017 is done** (private file transfer consent service; owner decisions:
anyone→anyone in the room, risky types warned not blocked, 10 MiB realtime cap kept, Windows-safe
names). Ships OFF behind `collaboration_transfers_enabled`. The browser half is RC-018, above.
Evidence: [evidence/rc017-private-transfers.md](evidence/rc017-private-transfers.md).

🔴 **2026-12-09: RC-016's Linux half is done** — every role pairing and five fault rounds
(kill switch, room deadline, controller drop, API outage, companion crash) against real Django +
real LiveKit with webhooks. It found and fixed two server bugs (`3a5765df`, `d4a54908`) and
explained the first-packet flake (a core fix is *proposed*, not made — safety path). What RC-016
still needs is the **Windows half**: real OS control, two real browsers, held keys on a kill,
audio. Evidence and the list: [evidence/group-e2e.md](evidence/group-e2e.md).

🔴 **2026-12-05: one job is open — Resume needs a Windows session** (review + drive the real
dialog, then flip `PAUSE_SUPPORTED`). Full guide:
[WINDOWS-GUIDE-RESUME.md](WINDOWS-GUIDE-RESUME.md) (summary: first block of [WINDOWS_TODO.md](WINDOWS_TODO.md)). Design and what is proven: [RESUME-DESIGN.md](RESUME-DESIGN.md).

**[REMOTE_FINAL.md](REMOTE_FINAL.md)** — everything in one page: where the code
is, what is done, what is left in order with file/line anchors, the decisions
already taken, the traps, and an honest verification table. Written to be
sufficient on its own.

## 0b. On a Windows machine?

**[WINDOWS_TODO.md](WINDOWS_TODO.md)** — the ranked list of what only Windows
can finish, and [TESTING-ON-WINDOWS.md](TESTING-ON-WINDOWS.md) to run it.

[TESTING-ON-WINDOWS.md](TESTING-ON-WINDOWS.md) — branches, both feature gates,
the companion, and what a working run looks like. Start there; it is shorter
than this page.

## 1. State in one paragraph

The Windows companion (`shiksha-remote-companion/`, Rust workspace) works **end to end on real
hardware** against the real Django backend and a real LiveKit server: pairing, share, assistance,
request, owner approval, the app learning of it, native consent, activation, lease renewal,
pointer moves landing on the real cursor, keyboard typing, and every way a grant can end
(owner terminate, silent controller, Stop chord). Key refusals (unsupported key, prohibited
chord, missing capability) are proven too. The first end-to-end run found nine bugs that no unit
or fake-server test could see; all are fixed and tested (list in HANDOFF.md, "FIRST END-TO-END
RUN" entry, plus the refused-packet sequence gap found later).

Branch: `docs/shiksha-remote-plan-on-dev` (backend repo). Last verified commit: `4c0f9874`.

## 1b. Linux status (2026-12-01)

* ✅ **The whole workspace now builds and passes on Linux: `cargo test
  --workspace` = 404 passed, 0 failed.** First time `livekit` and `app` have
  been built anywhere but Windows. Setup recipe in
  [LINUX-NEXT.md](LINUX-NEXT.md) §0 — it needs three things that are easy to
  miss:
  1. **clang 21+** from apt.llvm.org (`webrtc-sys` refuses older; libwebrtc's
     hermetic libc++ needs it, and GCC silently breaks `trivial_abi`).
  2. **Pin clang to gcc-13** (`--gcc-install-dir=…/gcc/x86_64-linux-gnu/13`).
     clang-21 auto-selects gcc-14, whose libstdc++ headers are not installed on
     noble, giving `'algorithm' file not found`.
  3. **GLib/GIO link flags**, now in `.cargo/config.toml`. libwebrtc's Linux
     capture path talks to xdg-desktop-portal over D-Bus and `webrtc-sys` does
     not emit them.
* ✅ **`room-test/run.sh`: `ALL CHECKS PASSED` (23/23) on Linux**, including
  real frame decode, injection through the gate, stranger-packet refusal, Stop,
  and a `heartbeat_timeout` death on the real clock. Docker is not required —
  see LINUX-NEXT §3 for the plain-binary path.
* 🔴 **`cargo check` is not evidence Linux works.** The GLib gap is link-time
  only: `check` was clean while nothing that touches libwebrtc could link.
  Finish with `cargo test --workspace`, and read cargo's real exit code — a
  trailing `echo` masked a 101 as a 0 twice here.
* Backend: `sessions_app` = **615 tests, 5 failures**, all the pre-existing
  legacy `sessions_app.tests` ones. The `DPoPProofTest` failure listed in §2
  below is **fixed** — it was the test unable to build its own attack payload on
  a newer PyJWT, not the defence. Note this box runs PyJWT 2.15.1 against a
  pinned 2.10.1.

## 2. Prove it still works (15 minutes, a person at a Windows machine)

1. Unit and integration: `cd shiksha-remote-companion; cargo test --workspace` (expect all green).
2. Room harness against a real LiveKit server (no person needed):
   `.\room-test\run.ps1 -Server C:\path\to\livekit-server.exe` -> `ALL CHECKS PASSED` (23).
3. Backend: `python manage.py test sessions_app.tests_collaboration_grants
   sessions_app.tests_collaboration_leases sessions_app.tests_collaboration_approved_grants
   sessions_app.tests_host_binding_routes` (settings `config.settings_test`). The `DPoPProofTest`
   failure that used to appear on newer PyJWT is **fixed** (`dfc6d0b`): the test forged its HS256
   token with `jwt.encode`, and PyJWT >= 2.11 refuses a JWK as an HMAC secret, so the test died in
   its own setup. It now builds the JWS by hand. The defence was never implicated.
4. **The full run**: follow [shiksha-remote-companion/e2e/README.md](../../../shiksha-remote-companion/e2e/README.md).
   It prints a PASS/FAIL list for six rounds (`keys`, `refusals`, `nocap`, `owner`, `silent`,
   `chord`). A person must click Allow on the native dialogs.

### Hands-off rules during the e2e run (why a run fails when you "just touched it")

* **Click Allow only after the ~3 s dwell**, and answer within ~30 s: the dialogs expire. A run
  started while nobody is at the screen simply times out; it is not a bug.
* **After the control dialog, do not touch the mouse or keyboard.** A real mouse move beyond 8 px
  or any real key press ends control (`local_activity`) by design. That is the safety feature.
* Launch the app **visible**. A hidden window hides its first dialog.
* Do not press the Stop chord yourself unless the run asks: `E2E_AUTO_CHORD=1` presses it with
  synthetic keys. A human press does register (2026-12-09), but its modifier keys end the grant
  as `local_activity` a few ms before the chord completes; `run.py` now judges a human chord by
  the share ending `Stopped` (WINDOWS_TODO §1.1).
* The keyboard rounds type into a small window the run opens (`e2e/keytarget.py`), never into
  your own windows.

## 3. How the pieces fit (the parts that surprised us)

* **Approval -> device.** There is no device notification socket on the server. The 2 s
  host-binding heartbeat reply carries `approved_grants`; the coordinator reads each grant,
  shows the native consent dialog, and activates. (The `transport::notify` and `ws` code is
  tested but unused.)
* **Two gates, independent.** The server decides who may ask; the companion injects only after
  local *physical* consent. Approved is not active.
* **Stop vs. gate closing.** `StopLatch::stop()` closes the gate for any reason;
  `owner_stop()` (chord or status button) also bumps `owner_generation()`. Only the owner's Stop
  ends the whole share. A grant ending (silence, stale lease) must not.
* **Leases.** The server stores `activation_hash` on the grant (migration 0021) and repeats it in
  every lease; the core rejects a lease without it (`WrongActivation`).
* **Refused packets keep their sequence number.** On the reliable lane a refused packet (invalid,
  stale, or decoder-refused) consumes its number if it is the next one, so the next packet is not
  a "gap". See `Active::consume_refused_seq` and `Companion::on_malformed_packet`.
* **Physical-activity baseline** follows injected moves, so a real sensor twitch after a remote
  move is not mistaken for a large move.
* **Device identity** (id and key thumbprint) must be given to the core at start; empty means
  every ticket is refused `WrongDevice`.

## 4. What is NOT done

| Item | Notes |
|---|---|
| App reconnecting mid-grant | ✅ 2026-12-09 (signalling cut via `e2e/relay.py`): authority ends and does not return; found and fixed revokes waiting behind undeliverable status packets (server ended the grant 0.5 s after the cut, was ~32 s). Full network loss (media too) not simulated. See WINDOWS_TODO §1.2. |
| Two displays | Only the primary display is shared; selection UI not written (`AppInput::retarget` exists). |
| Human Stop-chord press during a live grant | ✅ 2026-12-09: registers (share ended `Stopped`); the grant itself ends `local_activity` first, from the modifier keys. See WINDOWS_TODO §1.1. |
| Accessibility passes | Keyboard-only and screen-reader use of consent/status/pairing windows; high DPI and per-monitor DPI changes. |
| Elevated (administrator) window in front | Positive side of the warning untested. |
| Cursor in the captured video; CPU/encoder cost over a class length | Nobody has looked. |
| T22 walkthrough with the safeguarding owner; dwell length (3 s is a placeholder) | Needs a person and a decision. |
| Shipping | Signed installer, code signing, auto-update trust, TPM-held key, cleanup helper shipped and signed with the app. |
| Browser input engine (controller side) | **Built and mounted in `shiksha-frontend`** (RC-015): wire protocol, coordinate transform, 18 golden tests, focus-only capture surface, bound to the companion's `rcdev_*` track. NOT yet driven in a browser. |
| RC-011 in the teacher dashboard | 🔴 Never integrated — no `AssistanceProvider` is mounted there, so the **controller's own app cannot request control**. Blocks RC-016. See LINUX-NEXT §5. |
| Dead-code warnings | `Coordinator.api_base`, `allow_insecure`, `Sharing::host_binding_id` are now unused. |

## 4b. The two plan branches (measured 2026-12-01)

`-on-main` is **not simply "behind"** `-on-dev`, and the standing advice to
"cherry-pick before starting new work there" needs this detail to be actionable:

* `-on-main`'s 35 unique commits are the **original** RC-001…RC-008pt1 work plus
  merges of unrelated release traffic (`Release dev to main`, Dashboards v2,
  counsellor console). `-on-dev` carries the same Astra work under **different
  hashes**, so commit logs will not line up — compare trees, not logs.
* The content gap is large: 229 files, +56,772/−168 overall; 173 files and
  +40,549 of that is the companion and the spec pack.
* 🔴 **Neither branch contains `origin/main` or `origin/dev`.** Verified with
  `git merge-base --is-ancestor`: all four combinations are false. So this is
  not a fast-forward in any direction, and "sync `-on-main`" is a port of ~84
  commits across a different base, not a catch-up.

Nothing in the current workflow reads `-on-main` — all work, including every
hardware verification, happens on `-on-dev`. Treat reconciling them as its own
scheduled task with a person watching, not as a prelude to something else. A
past cherry-pick in this repo silently reverted work by replaying an old-base
commit.

## 5. Traps

* **Run Django from a Python 3.12 environment** with the pinned requirements; the e2e driver also
  needs `requests livekit livekit-api daphne`. Restart daphne after any backend change.
* `COLLABORATION_CANONICAL_URL` must equal the exact base the app signs DPoP proofs against.
* Auth cookies are `Secure`; over plain HTTP the simulated browsers copy them by hand
  (`e2e/lib.py`). Bindings require real LiveKit participants with identity
  `{user.id}_{session.id}`. The cache is process-local in tests: drive the server over HTTP.
* Smart App Control can block unsigned builds (os error 4551); turning it off is one-way.
* Repo files are CRLF in the Windows working copy and LF in the repository (autocrlf).
* Never kill processes by a broad filter: an early e2e run took down the Django server that way.
