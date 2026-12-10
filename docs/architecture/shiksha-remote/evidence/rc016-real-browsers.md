# RC-016 in two real browsers on Windows — 9 Dec 2026

This is the first run where both people were real browsers running the real dashboards, and the
owner's computer was really controlled:
- the owner (student) used `shiksha-student-dashboard`;
- the controller (teacher, the session's host) used `shiksha-teacher-dashboard`;
- the owner's computer was this Windows PC, running the real companion.

The person at the PC answered only the native dialogs.

The run found two real defects, one fixed here and verified live. It also proved the whole path
works end to end.

## 1. The stack

| Piece | What ran |
| --- | --- |
| Backend | daphne on `127.0.0.1:8100`, `settings_e2e`, the e2e sqlite DB, reseeded; `E2E_BASE=http://localhost:8100` |
| LiveKit | `livekit-server --dev` on 7880 |
| Owner app | `shiksha-student-dashboard` @ `8680a9d` (Dev), Vite on `localhost:5173` |
| Controller app | `shiksha-teacher-dashboard` @ `094806e` (`feat/counsellor-console-v2`, as checked out), Vite on `localhost:5174` |
| Vite env | `VITE_API_URL=http://localhost:8100/api`, `VITE_WS_HOST=localhost:8100`, `VITE_ASSISTANCE_ENABLED=true` |
| Owner browser | the person's Chrome (new tab, driven by Claude in Chrome), signed in as `e2e_owner` |
| Controller browser | the Claude desktop app's built-in browser, signed in as `e2e_controller` |
| Companion | `target/debug/shiksha-companion.exe --api-base http://localhost:8100/api/sessions/collaboration/v1 --dev-http --trust-key …` |

🔴 **Two browsers, not two tabs.** Both apps sit on `localhost`, and cookies ignore the port. So
one browser holds one signed-in person; each person needs a browser of their own.

🔴 **Synthetic input for the controller.** The controller's pointer cannot be the person's real
mouse, because a real move on the owner's machine ends control by design. The controller's
browser was therefore driven by dispatched page events, which never move the real cursor.

The e2e settings now allow both dashboard origins (`settings_e2e._ORIGINS`: 5173 and 5174).

Both browsers signed in by POSTing `/api/accounts/login/` from a page on `localhost:8100`. The
dashboards' own sign-in lives on the landing site, which was not running.

## 2. What it proved

All in real browsers, against the real server, with this PC really controlled:

1. **Pairing from the browser.**
   - The companion's code went into the student's "Remote assistance setup" dialog.
   - The browser showed the verification phrase, and the native pairing dialog showed the same
     phrase. The person allowed it.
   - The device then showed **Online** in the student's browser.
2. **Share from the browser.**
   - "Allow remote assistance" brought up the native share dialog, and the person allowed it.
   - Both browsers then showed the real screen live.
   - The student's page said "Display shared; people can ask to control it" once requests were
     allowed.
3. **T22 wording on the real dialogs** (see §4): the share dialog read *…into the room its host
   named "E2E session"?*, and the control dialog's title read *Allow control of this computer?*.
4. **Request → browser approval → native approval → control.**
   - The teacher's "Request control" reached the student's browser as "Allow e2e_controller to
     control your computer?", with the capabilities listed.
   - The student allowed it there, and the native dialog followed.
   - Once the person allowed it, the grant went `active` and the teacher got the input surface.
5. **The pointer followed the teacher.**
   - Pointer moves on the teacher's video moved the real cursor: aimed at (131, 416), landed at
     (131, 418); in the verification run, aimed at (285, 374), landed at (285, 377). The
     screen is 1536 × 864.
6. **Stop from the meeting.**
   - The teacher's "Stop control" ended the grant `revoked / user_stop`.
   - The companion's next lease renewal got `409 not_active` and closed the gate.
   - The student's page said "Control was stopped from the meeting", and the share carried on.
7. **A person's own input ends control.**
   - The first grant ended `local_stop` with no Stop pressed: the person typed a reply in chat
     right after Allow.
   - The teacher's page explained it correctly: "…or uses their own mouse or keyboard."

## 3. What it found

### 3.1 🔴 Fixed — a slow Allow could be refused with `device_token_stale`

`control::handle_grant` read the device's access token **before** opening the consent dialog,
and activated with that same token **after** the person answered.

Every refresh (one every 4 minutes: 5-minute tokens, refreshed 60 s early) bumps the device's
`credential_version`, which instantly kills every older token. So whenever a refresh fell inside
the dialog, the person's Allow was refused and the grant died. In this run, the second grant
failed this way:

```
activation refused by the server: 401 device_token_stale: Re-authenticate this device.
grant 1b70e61f…: activation failed (Failed { why: ServerRefused, … })
```

The chance is roughly the time from opening the dialog to answering, divided by 240 s: about 8 %
for a 20-second answer. The scripted e2e rounds never hit it, because they answer within seconds
of a fresh start.

**Fix:** `handle_grant` now takes `fresh_access` and reads the token again once the dialog has
closed. That token is used both for activation and for the "not approved" terminate. The
coordinator passes `|| current_access(&creds, &clock)`.

**Verified live:**
- The device's refresh time was read from the DB (`credential_expires_at`), giving the next
  refresh at 22:46:45.
- The control dialog was opened at about 22:46:33.
- The refresh landed at 22:46:45 (`credential_version` 5 → 6) with the dialog still open.
- The person then clicked Allow. The grant went `active`, the pointer followed, and Stop ended it
  `user_stop`.

Workspace tests: 475 passed, 0 failed.

### 3.2 Recorded — notices can cover the controlled video

In the first control attempt, the teacher's notices covered most of the shared-screen video at a
450-px-wide viewport:
- the "Microphone access is blocked" notice and the previous grant's "Control stopped" alert sat
  over it;
- only a band about 30 px tall, across the middle, reached the input surface (checked with
  `elementFromPoint`: 28 hits on a 30-px grid).

A controller in that state sees the screen but can't point at most of it. After the notices were
dismissed, nearly the whole video was reachable (276 hits on a 20 × 10 grid).

Not changed here. A teacher on a narrow window, or with a stale notice up, would meet it. The
notices should not stack over the controlled screen, or should be dismissed when control starts.

**Corrected 2026-12-10: the notices were not the cause; the input surface was.**
- The elements `elementFromPoint` hit were a `tgs-tile-placeholder` and the stage below the
  pane, which is the classroom layout, not a notice.
- The classroom sizes the shared screen with `width/height: 100%; object-fit: contain` inside
  `.tgs-spotlight-main`, which has `overflow: hidden`.
- When control starts, `ControlledScreen` wraps that video in `.sa-input-surface`, a block with
  no height. The video's `height: 100%` then has nothing to fill, so it takes its natural 16:9
  height and the pane clips it.
- In a short window the controller sees, and can point at, only a strip of the screen. Notices
  made it worse only by taking vertical space from the pane.
- Both the teacher dashboard and `shiksha-frontend` wrap the video this way; the student
  dashboard does not wrap it.

**Fixed in the canonical shared code** (`shared/src/components/live/assistance/assistance.css`,
branch `astra-shared-canonical`): `.sa-input-surface` now fills its pane (`width: 100%;
height: 100%`).
- The picture is letterboxed whole again.
- `coordinates.contentBox` already maps the pointer through the bars, so no code changes.

**Checked** with a page that copies the teacher's spotlight CSS, a 130 px pane and a live
1536 × 864 canvas stream:
- before: the video was 225 px tall, so 58 % of the screen showed and the bottom was cut off;
- after: the video was 130 px tall and the whole screen showed, top and bottom.

**Not yet in the apps.** `shared/sync.mjs` copies the canonical files into each app, and that
sync has not been run. Each app is on its own branch (the teacher dashboard on
`feat/counsellor-console-v2`).

### 3.3 Recorded — the student saw the request after a delay

The student's approval dialog appeared after about 7.5 s on one request and 1.8 s on another. The
browser's 15-second snapshot poll is the fallback. The notification socket is meant to carry the
request at once, so the 7.5 s suggests the socket push did not arrive and the poll caught it.

Not investigated further. Worth checking before a teacher concludes the request did not send.

**Cause found and fixed 2026-12-10 (server).** The push never reached the owner's browser for a
new request:
- `grants._notify_after_commit` addressed the owner as `principal_group(target_id,
  target_context.context)`. But `target_context` is only set when the owner answers, so for a
  request it went to `collab.u.<owner>.none`, a group no browser joins.
- Its other owner-side recipient was the **host** binding's group, which is the companion's
  share, never a browser's binding.
- So the owner's dialog appeared only on the next 15 s snapshot poll, which fits both 7.5 s and
  1.8 s.

**The fix:** while a grant has no target context, `_owner_recipients` reads the share it is aimed
at. If that share's `owner_user_id` is the grant's target, the event is also addressed to the
browser that offered it (`browser_binding_id`) and to the owner's real principal group
(`owner_context`). Once the owner has answered, their own context is used as before.

**Tests:** `tests_collaboration_grants.OwnerNotificationTests` (3). 290 related collaboration
tests pass.

**Not yet seen live in a browser**: the next real-browser run should show the owner's dialog
within a second of the teacher's request.

### 3.4 Recorded — a wrong `--api-base` cost the pairing

This one was the operator's mistake, not a defect in the code, but its effect is worth knowing:
- The companion was first started with `--api-base http://localhost:8100`, without the
  `/api/sessions/collaboration/v1` path.
- Its refresh therefore hit `POST /device-token/`, which returned 404.
- This came right after the previous companion had been hard-killed, so a refresh may have been
  in flight. The 404 counted as the second ambiguous refresh, and the companion discarded its
  credentials: "credentials are no longer usable (Uncertain); run with --pair".

That is the documented one-retry rule working as designed. But a misconfigured base URL is
indistinguishable from a lost reply, and the cost is a re-pair:
- the old device had to be unlinked from the owner's browser (`device_already_paired`, since
  the same key was still registered);
- the companion needed a fresh key (the old secrets file was renamed to
  `secrets.bak-2026-12-09c`).

A startup check that the base URL answers the collaboration API (for example a GET that must
return JSON) before the first refresh would turn this into a clear error.

**Fixed 2026-12-10** with `DeviceApi::check_base`, called in `main.rs` before the refresh token
can be spent.
- **The probe:** a `GET` on `device-token/`, a POST-only route, with no body and no credential.
  The real API answers 405 with JSON whatever its feature flags say, and nothing changes on the
  server.
- **A page that is not ours** (an HTML 404 or 2xx) stops the app with a clear message: *"… is
  not the Shiksha collaboration API (it answered HTTP 404). Check --api-base: it should end in
  /api/sessions/collaboration/v1. Nothing was sent and this computer is still paired."*
- **An outage** (no reply, a 5xx, a proxy page) is not a verdict on the URL. The app starts and
  retries as before.
- **Tests:** 3 in `transport/tests/device_api.rs`; workspace 478 passed.
- **Live, against the e2e backend:**
  - With the base missing its path, the app exited with that message after one
    `GET /device-token/` (404), and the saved pairing was untouched.
  - With the right base, it went `GET …/device-token/` 405 → `POST …/device-token/` 200 →
    heartbeats 200, so the same pairing still worked.

## 4. Decisions taken in this session

- **T22: label the room title as the host's.**
  - A room title is now shown as *the room its host named "…"* on both native dialogs, cut to
    40 characters (`consent::room_phrase`, `MAX_ROOM_TITLE_CHARS`). A title that is only
    invisible characters reads as *your Shiksha session*.
  - The control dialog's title is the question alone, *Allow control of this computer?*, so a
    long name can no longer push it out of the title bar. Who is asking is the dialog's first
    line.
  - Seen on the real dialogs in this run.
- **Two displays: primary only for the first release.**
- **Deploy: not yet.** The backend stays on `docs/shiksha-remote-plan-on-dev` until the Windows
  checks and the review are done.

## 5. Not covered

- **Audio** (the microphone is blocked in the built-in browser).
- **The start/stop sounds** during this run. The person did not notice whether the disconnect
  sound played; the sounds were confirmed separately with `manual consent-physical`.

## 6. Second run — 10 Dec 2026: the three fixes, live

**Same stack as §1**, with these differences:
- **Both people in the built-in browser.** Claude in Chrome was not connected, so both people
  ran in one browser, kept apart by host: the teacher on `localhost:5174`, and a second student
  app on `127.0.0.1:5175` (`VITE_API_URL=http://127.0.0.1:8100/api`). Cookies belong to a host,
  so the two never shared a sign-in. `settings_e2e._ORIGINS` gained `http://127.0.0.1:5175`.
- **The session was restarted by rerunning `seed.py`.** The first join hit the session's time
  limit (`duration_hit_on_join`). `seed.py` only gets or creates rows, so rerunning it restarts
  the session and leaves the paired device alone. It needs `REPO` and `SEED_OUT` set.
- **The companion kept its pairing across the restart.** Its new startup check got `GET
  …/device-token/` 405, then the token refresh got 200.

**What it showed:**
1. **The request reaches the owner at once (fix in §3.3, `bf2f18fe`).**
   - The student's "Allow e2e_controller to control your computer?" dialog appeared **208 ms**
     after the teacher's click. A `MutationObserver` in the student's tab and the click time in
     the teacher's tab were measured on the same clock.
   - The server log shows that the push caused it, not a poll. The teacher's `POST /grants/`
     came at 11:22:09, and the student's tab fetched its snapshot at 11:22:10. That tab's
     regular polls ran about 7–8 s apart, the last at :06.
   - The run on 9 Dec took 7.5 s.
2. **The controller sees the whole screen (fix in §3.2, `shared` `a23c0aa`).** The fix was
   tried in the real teacher app by adding the same CSS rule to the running page. The app's own
   copy of the shared code has not been synced yet. In a 787 × 622 pane, the spotlight pane was
   only 27 px tall:
   - without the rule, the video was 414 px tall and **6.5 %** of it showed;
   - with the rule, the video filled the 27 px pane and **99 %** showed, letterboxed.
3. **The pointer follows the teacher, exactly.** The teacher aimed at (568, 384) on the
   1536 × 864 desktop through that 48 × 27 px picture, and the real cursor ended at
   **(568, 384)**.
4. **Keyboard reaches the computer.** The teacher's keys `s h i k s h a Space 1 2 3`, sent as
   page key events on the input surface, came out as real typing: **"shiksha 123"** appeared
   in the foreground window. That was the wrong window (see below), but it proves the whole
   keyboard path from the browser to the companion to Windows.
5. **A person's own input ends control, again.** The first grant ended `local_stop` 25 s after
   it started. The person was answering a question in the Claude app at that moment: the same
   safeguard as §2.7.
6. **Stop from the meeting** worked again: "Control was stopped from the meeting."

🔴 **What went wrong in the test, not the product.** The keys and the click were meant for a
small topmost test window that logs clicks and typing, and they missed it:
- The window had been moved before control started. The script aimed at the window's starting
  position instead of reading its position just before the click.
- The window's own `focus_force` did not hold keyboard focus against Windows' foreground rules.
- So the click landed on the Claude app, and the keys typed into its message box. The person
  cleared them. Nothing else was affected.

**Next time:**
- read the target's position from its own log right before aiming;
- have the click itself give the target focus, and check the focus before typing;
- send the click first and type only once the click has been recorded.

**Not proven by this run:** that a click registers as a click on a chosen target, as opposed
to the cursor simply reaching the right place.

### 6.1 Retry, same day: a click on a chosen target, then typing into it

The target was rebuilt so that the teacher's page could check it before sending anything:
- a topmost window with a yellow click pad and a text box;
- it serves its own state on `127.0.0.1:8765`: the pad center in the 1536 × 864 desktop,
  whether nothing covers that point, whether it has the foreground, its focus, the clicks it
  saw, and its text;
- a click on the pad gives the text box focus.

The teacher's script read that state just before aiming and would have stopped control if
the target was covered. It typed only after the click had registered and the text box had
focus.

**Result** (grant `513cbca2`: requested 11:32:31, approved :34, activated :57, ended
`user_stop` 11:33:11):
- **The click registered on the target**, at exactly **(568, 389)**, the point the teacher
  aimed at through a 240 × 135 px picture.
- **The target then had the foreground**, with focus on its text box.
- **The teacher's keys typed "shiksha 456"** into it.
- The input surface stayed engaged until the teacher pressed Stop control.

**A note for test scripts, not a defect:**
- The owner's "Allow" in the browser is disabled for about 3 s while the dialog loads.
- A script that clicks it at once clicks a disabled button, nothing is sent, and the request
  expires after its minute. That is what happened on the first attempt here.
- Wait for the button to be enabled, and confirm the page moved on to "Confirm on your
  computer".

With this, the controller's pointer moves, clicks and keyboard have all reached this computer
from a real browser.

### 6.2 Student → student: 🔴 found and fixed in the student dashboard

**The setup:**
- The controller was `e2e_student2` in `shiksha-student-dashboard` on `localhost:5173`.
- The owner was `e2e_owner` on `127.0.0.1:5175`, as before.
- The e2e session is an **instant** session, where OD-01 lets anyone admitted request control,
  peers included. In a scheduled session only the teacher may request
  (`grants.assert_may_request_control`).

**The defect.** The request, both approvals and the activation all succeeded (grant
`f527c157`, active at 11:36:09). Then the companion ended it **1.4 s later**, `disconnected`.
- The student dashboard's `GroupSessionClassroomUI` showed the shared screen as a plain
  `<VideoTrack>`, never wrapped in `ControlledScreen`. The teacher dashboard and
  `shiksha-frontend` both wrap it.
- So a student controller saw the screen but got no input surface. Their browser never sent
  the input heartbeat, and the companion's 1 s heartbeat limit (`HEARTBEAT_TIMEOUT_MS`) ended
  control.
- Meanwhile the menu offered the student "Request control" as usual.

**The fix**, in `shiksha-student-dashboard` (`Dev`), `src/components/live/GroupSessionClassroomUI.jsx`:
import `ControlledScreen` and wrap the spotlight's `VideoTrack` in it, as the teacher app
does. The file's 4 existing lint errors are unchanged.

**Verified live** (grant `135184ca`: requested 11:40:39, approved :42.4, the companion knew at
:45.2, active at :47.8, ended `user_stop` at 11:41:01):
- The peer's click registered on the target at exactly **(1147, 374)**, where the person had
  moved it. The target had the foreground and focus on its text box.
- The peer's keys typed **"peer 789"** into it.

**A miss in between, most likely the test window.** One attempt (grant `b5bde0cc`) expired
before the native Allow arrived. The browser approval was at 11:39:17, the activation POST at
11:39:48, and it was refused `410 expired`, because an approval must be confirmed within about
30 s.
- The companion had fetched the grant at **11:39:19**, so its dialog was most likely up from
  then.
- The person reported the dialog as "late", and moved the always-on-top yellow test window
  before the next attempt. A topmost test window covering the consent dialog fits.
- Checked and fixed in §6.3.

**Latency for reference:** the companion learns of an approval from its share heartbeat
(`HEARTBEAT_EVERY_MS = 2000`), not a push. That costs 0–2 s, and 2.7 s here.

### 6.3 🔴 Fixed: another topmost window could hide the consent dialog and the status indicator

**How it was checked.** `manual consent-physical` and `manual status` (from
`platform-windows/examples`) show the real windows with no server. A probe then read the
z-order and, every 50 ms, asked `WindowFromPoint` who owned points inside the dialog: its
center and both buttons. The other window was a Tk test window, always on top, covering the
dialog.

| Case | Owner of the dialog's points |
| --- | --- |
| A. topmost window opened **before** the dialog, not re-raising itself | the dialog (it was on top and in the foreground) |
| B. topmost window that **re-raises itself every 200 ms** (like the first e2e target) | **the other window, at every sample.** The dialog still had the foreground (Enter would deny) but could not be seen |
| B, after the fix | the dialog at **263 of 300** samples (the rest are the instants after each re-raise) |
| status indicator under the same re-raising window, after the fix | the indicator at **244 of 300** |

**Why `WS_EX_TOPMOST` was not enough.** Among topmost windows, the one raised most recently is
on top. So a sticky note, an always-on-top video player or a recording overlay could keep the
dialog out of sight.
- For the consent dialog that fails safe (it expires as a denial), but the person never sees
  the request.
- For the status indicator it is worse: it is how the owner knows someone controls the
  computer.
- §6.2's expired attempt fits this exactly.

**The fix** (`platform-windows/src/window.rs`, `stay_on_top`):
- On each timer tick, walk the windows stacked above. If any visible one overlaps, raise back
  to the top of the topmost band, with `SetWindowPos(HWND_TOPMOST, …, SWP_NOACTIVATE)`.
- This never takes focus and does nothing while nothing covers the window.
- The consent dialog checks on its existing 25 ms tick. The status indicator gained a 250 ms
  timer for it.
- Workspace tests: 478 passed.

**Not handled:**
- A window built to fight back (re-raising faster than 25 ms) can still make the dialog
  flicker.
- A click-through (`WS_EX_TRANSPARENT`) overlay drawn above the dialog is not detected.
- Both need hostile software already running on the computer, which is outside this check.

### 6.4 Teacher → teacher: works as is

**The setup:**
- The owner was `e2e_teacher2`, in the teacher dashboard on `127.0.0.1:5176`
  (`settings_e2e._ORIGINS` gained that origin).
- The controller was the host `e2e_controller`, on `localhost:5174`.
- The session is the same instant session.

**Pairing a teacher without losing the student pairing.** The secret store lives under
`%LOCALAPPDATA%\ShikshaRemote`, and the device key is created in that same store. So the
companion was started with `LOCALAPPDATA` pointed at a scratch folder.
- That gave a brand-new device, `3654ddd6`, paired by code (phrase "humble-cedar", matched on
  both sides).
- The real store was left untouched.
- Afterwards the test device was unlinked on the server (DELETE 204) and the scratch folder
  deleted.

**A seed gap found on the way:**
- `seed.py` gave `e2e_teacher2` the TEACHER role but no `TeacherProfile`. So the account could
  sign in only as a learner, and the teacher dashboard's group-session route (`RequireTrack
  "academy"`) would refuse it.
- The host only had one left over from an earlier run.
- `seed.py` now gives every teacher account an approved academy profile.
- The account also has a learner profile, so sign-in still picks learner. A `POST
  /api/accounts/context/teacher/` (no PIN set) switches it.

**Result** (grant `f391f1a0`: requested 11:52:07.8, approved :11.0, active :17.3, ended
`user_stop` 11:52:30.9):
- The owner's dialog read "Allow e2e_controller to control your computer?".
- The host's click registered on the target at exactly **(568, 389)**, through a
  442 × 248 px picture.
- The target took the foreground and focus, and the host's keys typed **"teach 24"**.

With §6.2 and §6.4, every pairing has now been controlled end to end in real browsers:
teacher → student, student → student, and teacher → teacher.

