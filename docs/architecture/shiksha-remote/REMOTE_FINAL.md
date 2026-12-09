# REMOTE_FINAL — Shiksha Remote: everything, and how to finish it

Written 2026-12-01. Self-contained: a machine with a fresh clone and this file
can finish the feature. Read this first; the other docs are detail.

✅ **Resume is done: all 10 Windows rows pass as of 2026-12-08 (row 8 in its lapsed-hold form) and `PAUSE_SUPPORTED = true` is committed and pushed in `shared` and the three apps.** (Earlier: one Windows row left, row 8, restart-then-Resume.) 9 of 10 rows passed on
real Windows on 2026-12-07 ([evidence](evidence/resume-windows-2026-12-07.md)); the UI flag stays off
until row 8 is shown. Everything else is done; the checklist is the
step-by-step [WINDOWS-GUIDE-RESUME.md](WINDOWS-GUIDE-RESUME.md) (summary: first block of
[WINDOWS_TODO.md](WINDOWS_TODO.md); design: [RESUME-DESIGN.md](RESUME-DESIGN.md)).

🔴 **When this page and `git log` disagree, trust `git log`.** Five claims in
these docs were found stale in a single day, two of them written hours earlier.

---

# 1. Where everything is

| Repo | Branch | Notes |
|---|---|---|
| `shiksha-backend` | `docs/shiksha-remote-plan-on-dev` | 🔴 **ALL** backend + companion. `sessions_app/collaboration/` does **not** exist on `main` or `dev`. No PR. |
| `shiksha-frontend` | `Dev` | RC-010/011/015. The classroom that works. |
| `shiksha-student-dashboard` | `Dev` | RC-010/011 present. |
| `shiksha-teacher-dashboard` | `feat/counsellor-console-v2` | RC-011 + RC-015 mounted (`363f392`). Branch also carries unrelated WIP — stage narrowly. |
| `shared` | `feat/account-model-simplification` | 🔴 Canonical for the collaboration files. **No usable remote** (see §6). |

`docs/shiksha-remote-plan-on-main` exists but is a **different base** —
`git merge-base` shows neither plan branch contains `origin/main` or
`origin/dev`. Syncing them is an ~84-commit cross-base port, not a catch-up.
Nothing reads it. Leave it unless someone schedules that work.

---

# 2. What is done

* **Backend control plane (RC-001…014)** — pairing (DPoP), bindings, host
  bindings, grants, consent nonces, activation tickets, leases, OD-03 policy.
  Reviewed; 1 HIGH + 1 MEDIUM + 2 LOW found and fixed.
* **Windows companion** — end to end on real hardware. Mouse, keyboard and
  cursor confirmed by the repo owner.
* **Linux** — whole workspace builds and passes (`cargo test --workspace`,
  **404/0**); room harness **23/23**; full-stack run `e2e/run_linux.py`
  **22/22** (pairing → share → grant → input → all three endings), no Windows
  code involved.
* **RC-015 browser input engine** — wire protocol, coordinate transform, 18
  golden tests, focus-only capture surface, mounted in **both** classrooms,
  bound to the companion's `rcdev_*` track. ⚠ **Never driven in a browser.**
* **RC-011 in all three apps** — the teacher dashboard was wired on
  2026-12-01; before that the controller's own app could not request control.
* **Collaboration files are canonical in `shared/`** and synced to all three
  apps, including the teacher dashboard which previously had none.

---

# 3. What is left, in order

## 3.1 ~~RC-011 in `shiksha-teacher-dashboard`~~ ✅ DONE 2026-12-01

Wired (`363f392`): `AssistanceProvider` around the room with the two-gate
`enabled`, plus `ControlStatusBar` / `ControlRequestDialog` / `AssistanceMenu`,
and `ControlledScreen` on the spotlight. Build green, provider tests 21/21.
**Not driven in a browser** — see §3.2, now the only open item before RC-016.

<details><summary>Original instructions, kept for reference</summary>


**Why this first:** RC-011 is the *consent* layer — menu, request dialog,
status bar, and the provider holding grant state. RC-015 is only the *input*
layer and cannot engage until a grant exists. The teacher dashboard has the
files (synced) but **nothing mounts `AssistanceProvider`**, so a teacher cannot
*ask* for control. No request → no grant → nothing to drive. **This blocks
RC-016.**

Copy the working pattern from
`shiksha-frontend/src/components/live/GroupSessionClassroomUI.jsx`:

| What | Frontend reference |
|---|---|
| `AssistanceProvider` wrapping the room | ~line 609-623 (`session`, `participantSid`, `currentUserId`, `enabled`) |
| `AssistanceMenu` in the control bar | imported ~line 38 |
| `ControlRequestDialog`, `ControlStatusBar` | imported ~lines 39-40 |
| 🔴 **OD-01 disclosure at admit** | ~line 155 — a **hard requirement**, not a nicety |
| Spotlight wrap (RC-015) | `<ControlledScreen trackRef={screenShareTrack}>` around `<VideoTrack/>` |

Teacher-side anchor: `GroupSessionClassroomUI.jsx:603`,
`<div className="tgs-spotlight-main"><VideoTrack trackRef={screenShareTrack} />`.

🔴 The two classroom files are **NOT synced** — despite the header comment
saying "Generated from shared/", `GroupSessionClassroomUI.jsx` has no
`sync.mjs` entry. Edit the teacher file directly. Everything it *imports* is
synced, so edit those in `shared/src/**` only.

</details>

## 3.2 ~~Drive RC-015 in a browser~~ ✅ DONE 2026-12-04 — see `BROWSER-DRIVE-2026-12-04.md`

_(Original text below is kept; its "never run" claim is no longer true.)_

Everything is build- and test-verified, never browser-verified. This is the one
open claim in the whole feature.

Use `shiksha-remote-companion/e2e/run_linux.py` — a full companion in software
(real `transport`, real core, `FakeInputAdapter`). Engage the surface and
confirm its `INJECTED` count rises and the cursor lands where you clicked.
Works on Windows too. `e2e/probe_browsers.py` checks only the browser half —
run it first to tell "my stack is down" from "my code is wrong".

## 3.3 ~~OD-01 admit disclosure~~ ✅ DONE 2026-12-01

`AdmitControlDisclosure` is now canonical in
`shared/src/components/live/assistance/` and rendered in **both** classrooms —
the frontend imports the shared copy, the teacher dashboard shows it at the top
of the join-requests list, before any request row.

Gated on `available` **and** `instant`; both conditions fail in opposite
directions (absent in a collab = the silent widening OD-01 forbids; present in
a scheduled classroom = the opposite lie), so both are covered by tests.
25/25 in the teacher app.

## 3.4 RC-016 — validate end-to-end group assistance

> **2026-12-09: Linux half done** — see [evidence/group-e2e.md](evidence/group-e2e.md) (14-round
> sweep green, two server fixes, the first-packet flake explained). Left: the Windows half, §7 there.

## 3.5 Deploy

🔴 Not a merge button. `sessions_app/collaboration/` is on neither `main` nor
`dev`, and **no repo auto-deploys** — not even dev. Plan it as its own task.

## 3.6 Shipping (not code, start in parallel)

* **RC-028** — signed installer, code signing cert, auto-update trust. Every
  student installs a native app. Procurement as much as engineering.
* **RC-029** safety/load/compat review · **RC-030** staged rollout.
* **T22 safeguarding walkthrough.** A teacher takes control of a minor's
  computer. The 3 s consent dwell is still a placeholder. Needs a policy
  owner's signature.

---

# 4. Decisions already taken

| Decision | Outcome |
|---|---|
| macOS support | **OUT** — RC-023 struck |
| Linux students | **OUT** — RC-024 / RC-025 / RC-026 struck |
| Chromebook support | **OUT** |
| Supported owner platform | **Windows only. Final.** |
| Capture-swap security gap | **Fixed** — invalidate-and-pause scoped to ACTIVE grants, plus a lease-time capture check |
| Collaboration file placement | **`shared/`, canonical + synced** |
| Authoritative `shared/` tree | **The local one** (§6) |

**Platform consequence, now settled:** the companion is Windows-only and will
stay that way. A student on macOS, Linux or a Chromebook cannot participate —
by decision, not by omission. Say so in any onboarding copy rather than letting
a family discover it at the point of use.

🔴 **Four tasks are struck from the plan:** RC-023 (macOS), RC-024 (Linux X11),
RC-025 (Wayland portal), RC-026 (COSMIC portal). Phase 6 drops from eight tasks
to four — RC-020, RC-021, RC-022 and RC-027 (Flutter/mobile receive, which is
not a desktop adapter and is unaffected).

> **2026-12-09: RC-017 done** — [evidence/rc017-private-transfers.md](evidence/rc017-private-transfers.md).

**Eleven tasks remain in total:** RC-016 · RC-017 · RC-018 · RC-019 · RC-020 ·
RC-021 · RC-022 · RC-027 · RC-028 · RC-029 · RC-030. The *controller* still
only needs a browser on any OS; this is solely about whose machine can be
controlled.

---

# 5. Running it

Full runbook: **[TESTING-ON-WINDOWS.md](TESTING-ON-WINDOWS.md)**. The four
things that each cost an hour if missed:

1. **Nothing is on `main`/`dev`** — check out the branches in §1.
2. **TWO independent gates, both default OFF** —
   `VITE_ASSISTANCE_ENABLED=true` in the frontend's `.env.local`, **and**
   `collaboration_bindings_enabled` + `collaboration_control_enabled` in
   `GlobalSettings`. Either alone renders nothing. Deliberate.
3. **`live_recording_enabled` must be `False`** — OD-03 refuses assistance
   whenever recording cannot be ruled out, keyed on that one global switch.
   Leave it on and every request is refused with "recording cannot be ruled
   out", which reads exactly like a broken feature.
4. **Either classroom now works** — `shiksha-frontend`'s `/live/room/:id` or
   the teacher dashboard's `/teacher/group-session/live/:id`. For a realistic
   test use both: teacher in the dashboard, student on the public site.

Linux build needs clang 21 **pinned to gcc-13**, plus GLib link flags (already
in `.cargo/config.toml`). See LINUX-NEXT §0.

---

# 6. 🔴 The two `shared/` trees

`cmesgit/shared` exists on GitHub **but has no common ancestor** with the local
`~/workspace/projects/work/shared/` (`git merge-base` → nothing).

| | local (**authoritative**) | `cmesgit/shared` |
|---|---|---|
| files | 78 | 47 |
| sync | `sync.mjs` / `SHARED_FILES` | `manifest.json` |
| RC-015 | yes | no |
| RC-011 tests | salvaged — see below | yes |

🔴 **Never `git push` or `pull` between them.** It needs a force or
`--allow-unrelated-histories`, and either direction clobbers real work.

**How far it is resolved:** the valuable thing the remote had was RC-011's
tests.

* `AssistanceProvider.test.jsx` — **salvaged, passes 21/21** against the local
  components under the teacher app's vitest. Proves the two trees' provider is
  genuinely compatible.
* `ControlRequestDialog.test.jsx` — **salvaged, fails 18/43, dropped.** The
  exports match exactly (`canApprove`, `ConsentDialog`, `CONSENT_DWELL_MS`), so
  this is a **behavioural** divergence inside that one component.

That localises the fork to **a single component**. Deciding which
`ControlRequestDialog` is correct is the whole remaining reconciliation; after
that the remote tree holds nothing the local one lacks and can be archived.
`@testing-library/react` is installed in the teacher app for whoever does it.

**If you need to edit a shared file from another machine:** make the change on
the machine with `shared/`, sync, push the apps — or give `shared/` a remote of
its own (NOT `cmesgit/shared`). Editing an app's generated copy is silently
reverted by the next sync; that is exactly how `SettingsModal.jsx` diverged and
hid a live bug.

---

# 7. Traps — each of these cost real time

* **`cargo check` is not evidence on Linux.** The GLib/GIO gap is link-time
  only: `check` was clean while nothing touching libwebrtc could link. Finish
  with `cargo test --workspace`.
* **Read cargo's real exit code.** `cargo … ; echo done` reports the *echo's*
  status. A 101 looked like a 0 twice in one session.
* **One clock.** `Mono` values are only comparable within a single
  `SystemClock`; a second one makes the first lease `Late`, which reads as a
  slow server rather than a mismatched clock.
* **`capture_published()`** must follow publishing, or activation is refused
  `NoCapture`.
* **`DeviceIdentity.key_thumbprint`** must be the real `dpop::thumbprint`; a
  placeholder is `Ticket(WrongKey)`, empty is `WrongDevice`.
* **`transaction_mode: IMMEDIATE`** is required for the sqlite e2e stack. WAL
  and a busy timeout are not enough — SQLite returns `SQLITE_BUSY` immediately
  on a read→write upgrade, and it surfaces as a 500 on whichever request lost.
* **The API is not uniformly named.** Grants serialise `id`, bindings
  `binding_id`/`host_binding_id`; approval is `grants/<id>/decision/` not
  `/decide/`; devices list returns `id`; the browser sees `ready: true` where
  the device sees a `state` string.
* **Five paired devices per account.** Each harness run pairs a new one; the
  fourth fails `device_limit_reached` and looks like a pairing bug.
* **`approve_share` needs the LiveKit room NAME**, and the server never sends
  one — it comes from the share token's own claim. So `join`'s `WrongRoom`
  check catches a swapped token, not a server minting one for the wrong room.
* 🔴 **Grep for the callee's real name, and check call sites.** Two wrong
  "not wired yet" conclusions in one day came from trusting stale comments
  (`control.rs:11`, `GroupSessionClassroomUI`'s "Generated from shared/").
  One command would have caught both.

---

# 8. Verification status — be precise about this

| Layer | Status |
|---|---|
| Backend | 621 tests, 5 pre-existing legacy failures |
| Companion (Rust) | 404/0 on Linux; real hardware on Windows |
| Room harness | 23/23 |
| Full-stack (Linux) | 22/22, repeatable |
| RC-015 protocol | 18/18 golden tests |
| RC-011 provider | 21/21 |
| **RC-015 in a browser** | ✅ driven 2026-12-04; five fixes landed |
