# Resume on real Windows — evidence, 2026-12-07

Executes `WINDOWS-GUIDE-RESUME.md` Part 6 against the **real** companion (`shiksha-companion.exe`,
debug build) and the **real native consent dialog**, on one Windows PC. The controller was a
scripted LiveKit participant (no clicks, no keys, only heartbeats and pointer moves); the owner
side was the real student UI in a browser; every native dialog was answered by a person.

**Verdict (updated 2026-12-08): all 10 rows pass. Row 8 passed in its *lapsed-hold* form, not as a
literal companion restart (see "Row 8" below). `PAUSE_SUPPORTED` was then turned on (Part 8, 2026-12-08):
shared `879aa08`, frontend `efcfb60b`, student `3d11f8e`, teacher `0b869c0`.** On 2026-12-07 only 9 of 10 had passed.

## Environment

- Windows 11 Home Single Language 10.0.26300; one machine, one display (1536x864 in the harness)
- Backend: `daphne` + SQLite e2e settings, dev LiveKit, `--dev-http`, `--trust-key` given
- Repo: backend branch tip was `3f6be9d4` when the runs started; companion built from the working tree.
  The tree carried one **uncommitted, temporary** debug patch (`SHIKSHA_DEBUG_INPUT` logging in
  `crates/platform-windows/src/provenance.rs`); it is not part of any result and must be reverted before
  commit. `PAUSE_SUPPORTED = true` was set only in working trees of `shared/` and the three apps.
- Key-up fix (`95ff580e`, key release no longer counts as local activity) is included.

## Part 5 — review of the Resume safety path

Read, not rewritten: `core/src/companion.rs` (`ServerPaused`/`OwnerPaused` → `hold_pause()`,
`held` record with 55 s `PAUSE_HOLD_MS`, hold cleared on `end()`, participant change and lapse in
`tick()`, `PhysicalActivity` ignored while only a hold exists), `app/src/control.rs`
(`require_held_for_resume` before the same dialog, `terminate("local_stop")` on a refused ask),
`transport/src/runtime.rs` (`not_active` → `get_grant` → `paused` ⇒ `ServerPaused`, else
`ServerInactive`), `transport/src/share.rs` (`OwnerPaused` ⇒ `user_stop`, `resume_grants` parsing).
No defect found by reading; the rows below are the evidence.

## Part 6 — results

| # | Row | Result | Evidence |
|---|---|---|---|
| 1 | Pause | **PASS** | Server `paused / user_pause` (never `failed`); companion `STATUS stopped owner_paused`; lease renewal then `409 not_active` (the path that starts the hold); owner bar "Control paused — input stopped". Cursor obeyed before (`(967,443)→(384,216) AT TARGET`). |
| 2 | Moves while paused | **PASS** | Controller sent 5 moves toward (0.75,0.75) with the paused epoch: `before (954,451) after (954,451) … cursor did not move at all`. |
| 3 | Stop chord during pause | **PASS** | Log `share ended: Stopped`; grant `failed / capture_lost`; Resume button gone; page "Control stopped because the shared screen was lost." No resume possible. |
| 4 | Resume dialog | **PASS** | Log `The owner asked to resume control (…); checking it.`, then the same native dialog appeared (answered by mouse after the dwell). |
| 5 | Early / dismissed answer | **PASS** | Escape on the Resume dialog: `grant …: not approved (Declined { outcome: Denied(Escape), refused_approvals: 0 })`; grant `revoked / local_stop`; owner page explains why. |
| 6 | Resume gives a new epoch | **PASS** | Epoch `ab763199` → `928b68cf` and `e6e64707` on two runs; after Resume an injected move landed (`(898,446)→(384,216) AT TARGET`). |
| 7 | ~60 s without resuming | **PASS** | Server `expired / deadline`; Resume then shows "The permission expired." and **no dialog** opened (no `checking it` line). A Resume dialog answered *after* the hold also ended cleanly: `activation refused by the server: 410 expired`. |
| 8 | Restart, then Resume | **PASS (lapsed-hold form, 2026-12-08)** | Resume clicked 57.05 s after Pause (companion hold lapsed at ~55 s, server still paused until 60 s): companion stderr `grant 4ae5dfb6-…: not ready (NotHeld)`; no `ShikshaRemoteConsent` window existed afterwards. Same guard (`require_held_for_resume` with `held_grant() == None`) as a restart. A literal restart-then-Resume was not achieved. |
| 9 | Real input during pause | **PASS** | Real mouse moves and a key-down logged by the hook while paused (`[input …] mouse move beyond deadzone`, `key down`); the hold survived and the Resume dialog opened afterwards. |
| 10 | Real mouse >8 px while active | **PASS** | Resumed grant ended `STATUS stopped local_activity` → `revoked / local_stop`. |

### Row 8 — what was and was not shown

Paused a live grant, killed and restarted the companion, clicked Resume about 13 s later: **no dialog
opened**, but the new companion also printed **no** `grant …: not ready (NotHeld)` line (that line is
what `control.rs` prints when the guard refuses). The restarted companion was not sharing, so it most
likely never evaluated the resume intent; the guard was probably not exercised. A proper run needs the
restarted companion to be sharing again (a second share dialog answered within ~15 s) and Resume clicked
inside the server's 60 s hold. The retry's share dialog expired unanswered. The guard is covered by unit
tests (`transport/src/request.rs`: `require_held_for_resume` → `NotHeld` for no hold or another grant).

**2026-12-08 follow-up — the guard seen end to end, in a different form.** A restart cannot be done
through the UI (while a pause is open the owner page offers no "Allow remote assistance", so a restarted
companion cannot re-share). The same guard is reached when the companion's hold has lapsed (55 s after it
heard the pause) while the server still has the grant paused (60 s): Resume must then be clicked at
~56–59 s.
* Resume at **53.5 s**: too early — the companion was still holding, the dialog opened, and answering it
  gave `activation refused by the server: 410 expired` (the late-answer path, harmless; not the guard).
* Resume at **57.05 s**: `grant 4ae5dfb6-05ca-435c-a739-f2a0a3554758: not ready (NotHeld)` in the
  companion's stderr (it was `eprintln!`ed by `coordinator.rs` from `Outcome::NotReady`), and **no
  `ShikshaRemoteConsent` window** existed afterwards (a window watcher and a direct enumeration). The
  guard returns before `kit.ask`, so the dialog code is never reached.
What this does not show: a *new process* with an empty core. That path calls the same function with the
same `None`; it is the unit-tested case.

Harness notes from this run: the device flaps Online/Offline about every 4 s (the server's online TTL is
6 s), so sync the menu open to an Online reading; the controller script needed the share to be answered
within 30 s; a window watcher showed the dialogs as `ShikshaRemoteConsent` ("Share your screen?",
"Allow e2e_controller to control this computer?") and the status bar as `ShikshaRemoteStatus`.

## Log-line mystery — settled

`grant …: not approved (…)` **does** print (seen for `Denied(Escape)` and `Denied(Expired)`). The earlier
runs that ended `local_stop` with no line had simply lost stderr (how the companion was launched). With
stderr redirected to a file every refused ask is logged. No gap in `control.rs`/`coordinator.rs`.

## Other findings

- **`local_activity` right after activation (open since 2026-12-05) explained.** The key-release fix
  stands; the later recurrences were the tester's own keypresses (typing in the chat window counts as
  local input — correct companion behaviour). Test discipline: no typing or mouse during an active grant.
- Owner approval reaches the companion after ~5–19 s (poll), so the 30 s dialog deadline is easy to lose.
- Device shows Offline in the owner page after a PC sleep or a `401 device_token_stale`; restarting the
  companion and reloading the page recovers it. Unchanged known flapping, not caused by Pause/Resume.
- Harness defects (not product): controller script heartbeat race (`sequence_gap`), session expiry after
  sleep (re-seed `E2E001`).

## What is left

1. Decide whether the lapsed-hold form of row 8 is accepted (same guard, `held_grant() == None`; a literal
   restart is unit-tested only). If yes: Part 8 (flip `PAUSE_SUPPORTED`, change the Resume label, sync,
   tests, push `shared/` to `astra-shared-canonical` only, then the apps) and Part 9.
2. The temporary debug patch and the working-tree `PAUSE_SUPPORTED = true` copies were reverted
   (2026-12-07/08); nothing from the test is left uncommitted.
