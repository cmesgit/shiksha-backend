# Windows TODO — what only a Windows machine can finish

# 🔴 RESUME — THE OPEN JOB (read this first, written 2026-12-05)

**One job is left on Shiksha Remote's Pause/Resume, and only a Windows machine with a person at
it can finish it.** Everything else is built, pushed and proven. Do not rebuild any of it.

**State:** Pause is *held* and Resume works end to end on **Linux** with scripted consent —
`E2E_SCENARIO=resume python e2e/run_linux.py` (40 checks; see `RESUME-DESIGN.md`). The browser
buttons are **hidden** (`PAUSE_SUPPORTED = false`) because the real **native consent dialog** has
never been driven through a pause → resume on Windows, and the change touches the input-safety path.

**DONE 2026-12-08 — Pause/Resume is ON.** `PAUSE_SUPPORTED = true` is committed in `cmesgit/shared` `astra-shared-canonical` (`879aa08`) and the three apps (frontend `efcfb60b` on `Dev`, student `3d11f8e` on `Dev`, teacher `0b869c0` on `feat/counsellor-console-v2`); app tests (25/25 each under `node --test src/collaboration/`) and builds pass. Steps 4 and 5 below are complete. **UPDATE 2026-12-08 — all 10 rows now pass (row 8 in its lapsed-hold form: `grant …: not ready (NotHeld)`, no dialog; see the evidence file). The 2026-12-07 note below says 9 of 10 and "row 8 open"; that is superseded.** **UPDATE 2026-12-07 — Windows run done, one row still open.** Step 2 (review) and step 3 were
executed on a real Windows PC with the real native dialogs: **9 of 10 rows pass** (pause, moves ignored
while paused, Stop chord, Resume dialog, early/dismissed answer, new epoch, 60 s expiry, real input
during a pause, real mouse ends an active grant). **Row 8 — restart the companion, then Resume, no
dialog — is NOT proven end to end** (the restarted companion was not sharing, so the guard in
`control.rs` was probably never reached; the native dialogs then stopped appearing). Evidence:
[evidence/resume-windows-2026-12-07.md](evidence/resume-windows-2026-12-07.md). `PAUSE_SUPPORTED`
stays **false**; steps 4 and 5 are not done. To finish: on a Windows session where the dialogs appear,
with the companion **sharing**, pause and click Resume about 54 s later (the companion's 55 s hold has
lapsed, the server's 60 s has not) — expect `grant …: not ready (NotHeld)` in the companion's stderr
and no dialog. Test discipline: no typing or mouse during an active grant (your own keypress ends it
as `local_activity`).

**The complete step-by-step guide is [WINDOWS-GUIDE-RESUME.md](WINDOWS-GUIDE-RESUME.md) — follow
that; the list below is only the summary.**

**Do these, in order. Do not skip 2.**

1. **Get current.** Backend branch `docs/shiksha-remote-plan-on-dev` at (or after) `58858e3`;
   canonical `shared/` branch `astra-shared-canonical` at (or after) `eb5bab4`;
   `node shared/sync.mjs --check` must pass. `git log` beats this page.
2. **Human review** of the core change (a Linux mutation sweep is already done: 24 of 31 killed,
   the survivors explained or fixed — see `RESUME-DESIGN.md`; do not redo it, review the *code*): `shiksha-remote-companion/crates/core/src/companion.rs`
   (`hold_pause`, `teardown`, `held_grant`, the `PhysicalActivity` arm of `on_transport`) and
   `crates/app/src/{control,coordinator}.rs`. Run a **mutation sweep with `run_in_background`**,
   never under a foreground timeout (CLAUDE.md says why). Questions the reviewer must answer:
   can a held pause ever inject input? can a resume skip the native dialog? does a hold survive
   anything that should end it (list in `RESUME-DESIGN.md`)?
3. **Drive the real dialog on Windows** (`TESTING-ON-WINDOWS.md` for the stack). With the real
   companion: share → controller requests → owner approves → native dialog → active, then:
   * Pause from the owner's page. Expect: cursor stops, grant is `paused` on the server (**not**
     `failed`), controller sees `owner_paused`, Stop still works.
   * Ask to resume. Expect: the **native dialog appears again, identical to first approval**.
   * Answer it **early** and **dismiss** it: grant must end cleanly as `local_stop` and the owner's
     page must say why. Then answer **after the 3 s dwell**: control resumes under a **new epoch**
     and the controller's input lands again.
   * Let a pause sit past ~55 s: the companion must drop it and the server must end it `expired`.
   * Press the Stop chord during a pause: it must end for good.
   * **Restart the companion while a pause is held**, then ask to resume: **no dialog may open**
     (the companion is not holding that pause). This is the only coverage of the guard's call site
     in `crates/app/src/control.rs` — a mutation sweep showed nothing on Linux exercises it.
4. **Only if 2 and 3 pass:** set `PAUSE_SUPPORTED = true` in
   `shared/src/components/live/assistance/ControlStatusBar.jsx` (canonical — **never** edit an
   app's generated copy), make "Resume" say a confirmation will appear on the owner's computer,
   `node shared/sync.mjs`, run the three apps' collaboration tests, commit and push `shared/`
   (branch `astra-shared-canonical` only, never `main`) and each app.
5. **Record it:** tick this block, update `REMOTE_FINAL.md` §3 and CLAUDE.md, push.

**Known, unrelated:** `run_linux.py` fails ~1 run in 4 with `reliable sequence gap: got N,
expected 1` before any pause. It is older than Resume and does not mean Resume is broken.

---


Companion piece to [REMOTE_FINAL.md](REMOTE_FINAL.md). Everything here needs
real Windows hardware; everything that didn't is already done.

Status 2026-12-01: the Linux side is finished — RC-011 and RC-015 are now
wired into **both** classrooms (`shiksha-frontend` and
`shiksha-teacher-dashboard`), all apps build, all suites green.

---

## 0. First, the one non-Windows thing worth doing on Windows anyway

**Drive RC-015 in a browser.** It is the only claim in this feature that has
never been exercised live — everything else is test- or hardware-proven.

You do not need a second machine:

```powershell
# terminal 1
livekit-server --dev --node-ip 127.0.0.1
# terminal 2  (backend, see TESTING-ON-WINDOWS.md for flags)
python manage.py runserver 0.0.0.0:8000
# terminal 3
cd shiksha-remote-companion
python e2e\run_linux.py          # yes, it runs on Windows too
# terminal 4
cd shiksha-frontend && npm run dev
```

Join the room as the controller, click the shared screen once to engage, and
check that the harness's `INJECTED` count rises and the cursor lands where you
clicked. Then do the same with the real companion instead of the harness.

**Expected failure modes that are NOT bugs:** nothing renders unless BOTH
feature gates are on; every request is refused if `live_recording_enabled` is
True; control ends the instant anyone touches the owner's real mouse.

---

## 1. Ranked Windows work

### 1.1 🔴 Human Stop-chord press during a live grant

**Why first: it is the emergency exit.** Only ever proven with synthetic keys.
A real human press did not register in two attempts and was never investigated.

Start a grant, press the chord by hand, and confirm the gate closes, held keys
and buttons are released, and the server is told to revoke. If it does not
register, find out why — a Stop that works only when a script presses it is not
a Stop.

**DONE 2026-12-09 — a human press registers.** `E2E_SCENARIOS=chord python e2e/run.py` on this
Windows PC, a person pressing Ctrl+Alt+Shift+F12 on the real keyboard during a live grant (after a
pointer move landed, `MOVE … PASS`). Result: the controller saw `stopped local_activity` at once,
the cursor no longer followed, and the app logged `share ended: Stopped` with the share `closed` on
the server. `EndReason::Stopped` comes only from the owner latch moving (`ShareGuard::stop_requested`),
which only the chord or the status window's Stop button does — so the chord registered.

**Why earlier attempts looked like "did not register":** a person presses Ctrl, Alt and Shift
before F12, and a real key press during a grant ends it as `local_activity` by design. The gate is
already closed, a few milliseconds before the chord completes; the chord then ends the whole share.
`run.py` expected the grant's reason to be `local_stop` and failed on that. It now accepts either
reason for a human press and judges the chord by `share ended: Stopped` instead (the synthetic
`E2E_AUTO_CHORD=1` path still expects `local_stop`). Consequence worth knowing: the controller is
told `local_activity`, not "the owner pressed Stop"; wording only. Left as is: the owner's own
Ctrl/Alt/Shift *are* local input, and holding them back to wait for F12 would delay local
priority (a core safety rule) for the sake of a label. A controller's UI should read
`local_activity` as "the owner took back control". (A stop from the Shiksha page now reads
`user_stopped`; see `evidence/group-e2e.md`.) **Held keys — DONE
2026-12-09** (`E2E_SCENARIOS=held`): the controller holds Right Shift by injection (confirmed down
with `GetAsyncKeyState`), the person presses the chord with *Left* Shift, and Right Shift is
released afterwards (ALL PASS, 6/6), so the release came from the companion, not the person's own
key-up. Held mouse buttons on a human chord: not run. **Rerun with the new verdicts, a
second human press: ALL PASS (5/5)** — moved, grant ended `local_activity`, cursor did not follow,
share closed, app logged `share ended: Stopped`.

### 1.2 App reconnecting mid-grant

SDK reconnect **must end authority**. Untested live. Kill the network for a few
seconds mid-grant and confirm control does not silently resume on reconnect.

**DONE 2026-12-09 (Windows, a person clicking the dialogs) — and it found a bug, now fixed.**
`e2e/relay.py` sits between the app and LiveKit (the backend's `LIVEKIT_URL`, via
`E2E_LIVEKIT_URL=ws://127.0.0.1:7890`) and can cut **only the app's signalling WebSocket**
(`GET /rtc…`); the backend's own LiveKit API calls and the simulated browsers are untouched.
`E2E_SCENARIOS=reconnect python e2e/run.py` cuts it after a pointer move lands, then restores it.

* **First run (before the fix):** the core closed the gate on `Reconnecting`, and authority did
  not carry over the reconnect (afterwards: grant `failed (disconnected)`, cursor did not follow).
  **But the server kept the grant `active` for the whole ~32 s outage.** Cause: the room task's
  `dispatch` (`crates/livekit/src/lib.rs`) awaited each status packet *before* handing revokes to
  the revoker, and `publish_data` waits for the data channel while the SDK reconnects — so the
  revoke (plain HTTPS, not the room) sat behind an undeliverable `stopped` packet, and the whole
  room task was stuck with it. Unbounded if the room never came back.
* **Fix:** `dispatch_with` sends revokes first, then status packets each bounded by
  `STATUS_SEND_TIMEOUT` (2 s), dropping the rest after the first failure or timeout. Four unit
  tests, one of which fails under the old order.
* **Rerun after the fix: ALL PASS (6/6)** — moved; **server ended the grant 0.5 s after the
  cut**, `failed (disconnected)`; moves sent during the outage did not land (cursor stayed at
  (384, 216), target (921, 518)); still not active after the reconnect; cursor did not follow
  afterwards. The share itself stayed `ready`, as it should for a grant ending.

**Limits:** only signalling was cut; media and data ran over UDP directly and were not, so this
is a partial outage, not a pulled cable. The controller's `stopped` packet cannot cross a
reconnecting room and is now dropped after 2 s, so the controller learns the end from the
server. "Moves did not land" is weaker than it looks: the challenge nonces also stopped
arriving, so the core may have refused them as stale even with the gate open — the server
ending the grant within 0.5 s, from the core's own revoke, is the stronger evidence.

### 1.3 `room_label` is untrusted text on the consent prompt

**DONE in code 2026-12-09** (Windows machine, unit-tested; the rendered native window was not
looked at). `core::consent::untrusted_text` cleans every name and title someone else chose before
it reaches a native dialog: line breaks and control characters become spaces, bidi overrides,
isolates and zero-width characters are dropped, quote marks become `'` so the text cannot close
our quotes, and it is cut to 60 characters (names) or 80 (titles). It is applied once in
`ConsentDialog::open` (controller name and context, meeting title, device and display labels; a
name that is empty after cleaning is refused `NoName`), in `pairing_copy`, and in
`app/src/share.rs`'s `confirmation_lines`.

**Driven on the real window 2026-12-09** (`cargo run -p shiksha-companion-platform-windows --example
manual -- consent-hostile`; the name has a zero-width character, a line break and 30 repeats, the
context has CRLF, and the title has a stray `"`, blank lines, a fake "safe to click Allow" sentence
and a U+202E override). Seen on screen: every paragraph is ours; the hostile text sits inside the
first one, between our curly quotes, with `'` where its `"` was; the reversed text reads left to
right (`wollA kcilC`); the name is cut with `…` in both the title bar and the body. Screenshot:
[evidence/consent-hostile-title-2026-12-09.png](evidence/consent-hostile-title-2026-12-09.png). (A
real click on Allow after the dwell was accepted, as it should be; this mode does nothing with it.)

**T22 decided and DONE 2026-12-09** (option: label it as the host's).
- A room title is shown as *the room its host named "…"*, cut to 40 characters, on both the share
  and the control dialog (`consent::room_phrase`, `MAX_ROOM_TITLE_CHARS`).
- The control dialog's title is the question alone, *Allow control of this computer?*. Who is
  asking is its first line.
- Seen on the real dialogs in the real-browser run:
  [evidence/rc016-real-browsers.md](evidence/rc016-real-browsers.md) §4.
- The safeguarding walkthrough of the wording is still for a person to do.

The options as they stood before the decision:

**Still open, and not something escaping can fix (for T22):**
* The hostile sentence is still *readable* as a sentence inside the quotes ("This request is from
  your school. It is safe to click Allow."). Clean text is not true text. Options for the
  safeguarding review: label it as the host's ("in the room its host named '…'"), cut titles much
  shorter (e.g. 40), or leave the title off the control dialog.
* The title bar fits about 60 characters, so a 60-character name pushes "to control this
  computer?" out of it. A shorter name cap in the title alone (e.g. 24) would keep the question
  visible.

The only attacker-influenceable string on the native dialog — the whole safety
surface. `GroupSession.topic` is set by the room's host, who need not be the
device owner, and it is now shown at `host_bindings.py:174` →
`pending_summary`. Render it quoted and escaped, never as if it were our own
copy. Written up in
`evidence/capture-rebind-under-active-grant.md` ("Related, same review").

### 1.4 Elevated (administrator) window in front

The warning exists; its positive path is untested. Open an elevated window
during a grant and confirm the warning appears and injection behaves as
documented.

**Run 2026-12-09 (`E2E_SCENARIOS=admin`), finding — needs a decision.** An
administrator PowerShell was already in front when control began. Windows
dropped the controller's first move (the cursor did not move), the adapter
returned an error, and the core ended the grant **`adapter_failure` ~1 s after
activation**, before the 0.5 s front-window poll had shown anything. Evidence:
`e2e/work/admin-front.png` (indicator reads only "Sharing your screen …"; the
grant indicator was already gone). So in practice:

- **Safe:** no input reached the elevated window, and control ended.
- **Not as documented:** the "An administrator window is in front: input may be
  blocked" line is unreachable whenever the controller is sending input — the
  first blocked event ends the grant first. The controller is told
  `adapter_failure`, which reads like a bug, and the owner is told nothing.
- Which adapter error it was (`input_blocked` vs `pointer_error`) is not logged:
  `Companion` drops the `AdapterError` when it ends the grant.

Options: (a) keep ending the grant, but map a blocked injection while an elevated
window is in front to its own reason (e.g. `elevated_window`) with owner and
controller wording; (b) treat it as a pause: hold injection, show the warning,
resume when a normal window is in front. (a) is small and keeps the fail-safe;
(b) is friendlier but adds a state to the gate.

**DONE 2026-12-09 — option (a).**
- When input fails, the Windows adapter asks what is in front. If an elevated
  window is in front, it returns `AdapterError::ELEVATED_WINDOW`, and the core
  ends the grant as the new `StopReason::ElevatedWindow` (`elevated_window`).
  Every other failure is still `adapter_failure`. It covers both refusal paths:
  `SendInput` failing, and a move that "succeeds" while the cursor stays put
  (`pointer_error`). An unsupported key is never blamed on the window.
- The adapter now logs every injection failure with its code, so the code is no
  longer lost.
- The server is told `local_stop` (a condition on this machine, not the
  controller's fault; `transport::share::server_reason`).
- The owner's indicator shows "Remote control ended: an administrator window was
  in front. Windows does not let remote input reach administrator windows." for
  5 s before it closes.
- Tests: core `gate.rs` 1, platform-windows `input.rs` 3, and transport's
  every-reason mapping test.
- **This is a core change** (a new `StopReason`, and `last_stop()` for the
  indicator). It goes to the designated reviewer with the first-packet fix.

Live, `E2E_SCENARIOS=admin`. The person clicks into the administrator
PowerShell first: a normal process cannot bring an elevated window forward,
because UIPI refuses `SetForegroundWindow` and `ShowWindow` for it. Result,
ALL PASS 6/6:
- The admin window was in front, and the grant stayed live while no input was
  sent. The indicator warned: `evidence/admin-window-warning-2026-12-09.png`.
- The first refused move ended control as `elevated_window` 0.31 s later, and
  the cursor did not move. The app logged `input refused: an administrator
  window is in front (pointer_error)`.
- The server has the grant `revoked (local_stop)`.
- The owner saw why: `evidence/admin-window-ended-2026-12-09.png`.

So on this machine UIPI shows up as a move that `SendInput` accepts but that
never lands, not as a `SendInput` error.

### 1.5 Accessibility of the native windows

Keyboard-only and screen-reader use of the consent, status and pairing windows.
High DPI and per-monitor DPI changes. The consent dialog is the one screen that
absolutely must be usable by everyone — a student who cannot read it cannot
meaningfully refuse.

**Consent dialog, 2026-12-09 (`manual consent-keyboard`, a person at the PC):**
- **Keyboard only — PASS.** Tab to Allow, Space after the dwell: approved on the
  first try, 0 refused attempts (dialog closed at 3.7 s).
- **Narrator — PASS (as heard).** It read the title and the whole request
  text, and announced both Deny and Allow as buttons. Whether it said Allow
  was *unavailable* during the dwell was not noted. Use Narrator's own report,
  not a .NET UI Automation dump: without the client-side providers that dump
  shows the standard Win32 buttons as "Pane" and not focusable, which is
  wrong.
- **Pairing dialog, Narrator — PASS.** It read the title, the account, the
  phrase and both buttons. An earlier "it didn't read" was Narrator not running
  at that moment: a rerun with Narrator confirmed on read everything. Both the
  pairing and consent dialogs take the foreground when opened (checked with
  `GetForegroundWindow`).
- **Status window, Narrator — PARTIAL, gap recorded.** With Narrator's mouse
  mode on (Caps Lock + Num Lock), hovering reads its text and "Stop". Clicking
  Stop works.
  **It is not announced when it appears**, because it is deliberately
  `WS_EX_NOACTIVATE`: it never takes focus from the owner's work. So a
  screen-reader owner is not told that control has begun. They were told
  moments earlier by the consent dialog, which Narrator reads, including the
  Stop chord.
  Possible fix: raise a UI Automation notification (or a polite live-region
  change) when the indicator opens, and when its text changes (the
  administrator-window warning, "control ended"), without taking focus.
  **Tried 2026-12-09, did not work; reverted.** Two attempts, each heard by
  the person with Narrator on:
  1. The label was marked an assertive live region (`IAccPropServices::SetHwndProp`,
     `LiveSetting_Property_GUID`), and `EVENT_OBJECT_LIVEREGIONCHANGED` was raised
     on show and on every text change.
  2. Added `UiaRaiseNotificationEvent` (via `UiaHostProviderFromHwnd`) with the
     indicator's text, 500 ms after show.

  Windows accepted every call (all HRESULTs succeeded, nothing logged), and
  Narrator said nothing either time. The likely reason: Narrator does not
  speak these from a non-foreground `WS_EX_NOACTIVATE` tool window. The only
  sure way, taking focus, is ruled out by design. Not kept: about 170 lines
  of raw COM that proved nothing.
  What remains: the consent dialog (fully read) states the Stop chord before
  any control begins, and the indicator reads by hover. Options if this must be
  closed: try NVDA (it may differ); or play a short system sound when control
  starts and ends (audible to everyone, needs no focus).
  **Sound — DONE 2026-12-09.**
  - When control begins (the indicator opens, before any authority exists),
    the owner's own "DeviceConnect" sound plays. When it ends, however it ends
    (the `GrantGuard` is dropped), "DeviceDisconnect" plays.
  - Both come from the owner's sound scheme (`PlaySoundW`, alias, async, no
    fallback beep), so they are familiar, follow the system volume, and are
    silent if sounds are off.
  - Heard by the person (`manual consent-physical`): both sounds, at Allow and
    when the indicator closed.
  - Still not spoken by a screen reader; NVDA untried.
- **Not run:** display scaling. The person skipped it. The windows were only
  ever seen at this machine's 125% (120 DPI), where they lay out correctly.
  Note: the code sizes from `GetDpiForSystem`, which changes only after a
  sign-out. A scale change without one is the "per-monitor DPI change while
  open" case that `window.rs` already lists as not handled.

### 1.6 Two displays

Only the primary display is shared. `AppInput::retarget` exists; no selection
UI. Decide whether multi-display ships at all before building it.

**Decided 2026-12-09: primary display only for the first release.** It is a known limit, to be
documented for teachers. Build a picker later if they ask for one.

### 1.7 Cursor in the captured video; CPU/encoder cost over a class length

Nobody has looked. Worth one 40-minute session with Task Manager open.

**Partial run 2026-12-09** (`E2E_SCENARIOS=soak`; stopped at 6.3 of 40 minutes to make way for the
real-browser run).
- **Setup:** a share of the 1536 × 864 primary display, with a scripted controller subscribed and
  no control. The companion (debug build) was sampled every 10 s through `GetProcessTimes` and
  `GetProcessMemoryInfo`, 38 samples in all.
- **CPU:** mean 25.0 % of one core (median 25.6, p95 30.0, max 34.2). That is 1.6 % of this
  16-thread machine.
- **Memory:** private memory 136.9 → 138.5 MB (peak 141.5), with no growth trend. Peak working
  set 155.8 MB. Handles stayed between 458 and 494.
- The share stayed `ready` throughout.
- Raw samples: the scratchpad `soak-2026-12-09.csv` (not committed).
- **Still open:**
  - the full 40 minutes, which is where a slow leak would show;
  - a release build;
  - a lower-end machine;
  - whether the cursor appears in the captured video.
- Rerun with `E2E_SCENARIOS=soak E2E_SOAK_MIN=40`.
- **Skipped for now (2026-12-10)** at the person's request. The partial run above is the only CPU
  and memory data.

**🔴 Release build fails from this checkout (found 2026-12-10, preparing a release soak).**
- `cargo build --release -p shiksha-companion` stops in `webrtc-sys 0.3.55` with 40 ×
  `fatal error C1083: Cannot open include file: 'absl/strings/internal/str_format/constexpr_parser.h'`.
- The header is there. Its full path under `target\release\build\scratch\…\win-x64-release\include\third_party\abseil-cpp\…`
  is **260 characters**, one past Windows' `MAX_PATH`, and long paths are off on this machine
  (`LongPathsEnabled = 0`).
- The debug path is 258 characters ("debug" is two shorter than "release"), which is why debug
  builds work.
- **Workaround, not yet tried:** build with a short target folder, for example
  `$env:CARGO_TARGET_DIR = "D:\t"`, or build from a shorter checkout path.
- RC-028's release pipeline needs to do one of these. Enabling long paths may not be enough,
  because `cl.exe` has its own limits.
- **The workaround works (2026-12-10).** With `CARGO_TARGET_DIR=D:\rt`, `cargo build --release -p
  shiksha-companion` finished in 4 min 39 s with no warnings, giving a 32 MB `shiksha-companion.exe`.

**🔴 The release needs two packages, not one.**
- `-p shiksha-companion` does not build the watchdog (`crates/watchdog`, package
  `shiksha-companion-watchdog`). The companion looks for it next to its own `.exe`, and
  without it control is off: "Input adapter unavailable (no_helper): remote control will not
  be offered."
- Build both (`-p shiksha-companion -p shiksha-companion-watchdog`, or `--workspace`) and ship
  them side by side.
- **Fixed (2026-12-10):** the startup line used to say "accepts control" whatever had been set
  up. In that state the share coordinator does not start either. It now reports what is
  really running, checked live against the release build:
  - everything present: "shares its screen and accepts control";
  - no `--trust-key`: "Control is OFF";
  - no watchdog: "Screen sharing and control are OFF".

**Release smoke test (2026-12-10), against the local backend:**
- With the right `--api-base`: the address check got 405, then the token refresh and heartbeats
  got 200.
- With a base missing its path: a clear error and exit 1, with the pairing kept.
- With the server down: "not reachable yet … starting anyway and retrying".

**🔴 Found and fixed by the smoke test: a restart after a crash mid-refresh sat offline for a
minute.**
- **What happened:** the process was killed while a refresh was outstanding, which left
  `refresh-inflight-v1`. On the next start, `Credentials::restored` was meant to treat the
  60 s uncertainty wait as already over. It wrote that as `since = now - 60 s`, but `Mono`
  counts from the process's own start, so at startup that floored to 0. The companion sat
  silent for **60 s** before its one retry. A retry that could not reach the server early in a
  run had the same delay.
- **The existing test missed it** because it restored at 200 s of uptime.
- **The fix:** `Phase::Uncertain` now stores `retry_at`, a deadline. "Now" means retry at
  once, and "now + 60 s" means a fresh ambiguous refresh still waits the full minute.
- **Tests:** 3 new tests at a few ms of uptime; workspace 481 passed.
- **Live:** with a stale marker in the real store, the fixed release build refreshed within a
  second of starting (`POST /device-token/` 200), cleared the marker, and kept the pairing.

### 1.8 RC-028 — shipping

Signed installer, code-signing certificate, auto-update trust, TPM-held key,
cleanup helper shipped and signed with the app. Procurement as much as
engineering; start it early because it gates everything else.

---

## 2. Known traps on Windows

* **Smart App Control blocks unsigned local builds** (os error 4551), and
  turning it off is **one-way** — Microsoft's only documented way back is a
  clean reinstall. Prefer a disposable VM if that matters on your machine.
* **Launch the app visible.** A hidden window hides its first dialog, and the
  run just looks hung.
* **Answer dialogs within ~30 s** and only after the ~3 s dwell — they expire,
  and an expired dialog is not a bug.
* **Do not touch the owner's mouse or keyboard after consent.** A real move
  beyond 8 px ends control by design.
* Repo files are CRLF in a Windows working copy and LF in the repository
  (autocrlf).
* Never kill processes by a broad filter — an early e2e run took down the
  Django server that way.

---

## 3. Platform decisions already made

| Platform | Status |
|---|---|
| Windows (student's machine) | **the only supported owner platform** |
| macOS | **OUT** — RC-023 struck |
| Linux students | **OUT** — RC-024 / RC-025 / RC-026 struck |
| Chromebook | **OUT** |

**Settled 2026-12-01: Windows is the only supported owner platform, and no
further desktop adapters will be built.** Four tasks struck; eleven remain
(RC-016…RC-022, RC-027…RC-030). Nothing in this file is now waiting on a
platform decision.

The *controller* only needs a browser, on any OS. These decisions are about
whose machine can be controlled.

---

## 4. What is already proven on hardware

Do not re-test these unless something changes: pairing, share, assistance
request, owner approval, native consent, activation, lease renewal, pointer
moves landing on the real cursor, keyboard typing, and every way a grant can
end (owner terminate, silent controller, Stop chord via synthetic keys). Key
refusals — unsupported key, prohibited chord, missing capability — are proven
too.
