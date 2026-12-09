# Windows guide — finish Pause/Resume, start to end

Written 2026-12-05. **Self-contained: a Windows PC, this file, and a person at the keyboard can
finish the job.** Do the parts in order. 🔴 When this page and `git log` disagree, trust `git log`.

**The job:** Pause is held and Resume works end to end on *Linux* with scripted consent
(`RESUME-DESIGN.md`). Nothing has driven the **real native consent dialog** through
pause → resume, and the core change touches the local-input safety path. So the browser's
Pause/Resume buttons are hidden (`PAUSE_SUPPORTED = false`). You will: review, drive the real
dialog, and — only if it all passes — turn the buttons on and push.

**Do not rebuild anything. Do not flip the flag unless Part 6 passes completely.**

---

## Part 0 — What you need, and what is NOT done

* A Windows 10/11 PC you may run unsigned binaries on. Smart App Control can block a local build
  (`os error 4551`); turning it off is one-way, so a disposable VM is better if that matters.
* Git, Rust (MSVC toolchain), Python 3.12, Node 20+, `livekit-server` v1.13.11.
* **A second browser profile** (or a second browser) so the owner and the controller are two
  different logins.
* Out of scope here (see `REMOTE_FINAL.md` §3.4–3.6): deploying to prod, the signed installer
  (RC-028), the safeguarding walkthrough (T22). Resume working on this PC does **not** put it in
  front of students.

---

## Part 1 — Get the code (exact branches)

```powershell
mkdir D:\shiksha; cd D:\shiksha
git clone https://github.com/cmesgit/shiksha-backend.git
git -C shiksha-backend checkout docs/shiksha-remote-plan-on-dev
git clone https://github.com/cmesgit/shiksha-frontend.git          ; git -C shiksha-frontend checkout Dev
git clone https://github.com/cmesgit/shiksha-teacher-dashboard.git ; git -C shiksha-teacher-dashboard checkout feat/counsellor-console-v2
git clone https://github.com/cmesgit/shiksha-student-dashboard.git ; git -C shiksha-student-dashboard checkout Dev
# 🔴 The canonical shared tree. Clone it AS "shared", NEXT TO the apps, and name the branch —
# a plain clone gets `main`, an unrelated older tree.
git clone --branch astra-shared-canonical https://github.com/cmesgit/shared.git shared
node shared/sync.mjs --check          # must print: all apps match the canonical shared files
```

Confirm you are current (these or later; **`git log` beats this page**):

| Repo | Branch | At least |
|---|---|---|
| `shiksha-backend` | `docs/shiksha-remote-plan-on-dev` | `48069116` |
| `shared` | `astra-shared-canonical` | `eb5bab4` |

If `--check` reports drift, `git pull` each app first; do **not** run an overwrite sync before
that. Never edit an app's generated copies of `collaborationService.js`, `useCollaboration.js`,
`components/live/assistance/*` or `collaboration/*` — edit `shared/src/**` and sync.

---

## Part 2 — Stack up (backend, LiveKit, apps)

**LiveKit** (terminal 1): `livekit-server --dev --node-ip 127.0.0.1` (key `devkey`, secret `secret`).

**Backend** (terminal 2):

```powershell
cd D:\shiksha\shiksha-backend
python -m venv .venv ; .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt          # if a pinned wheel is missing for your Python, use 3.12
python manage.py migrate
python manage.py print_control_public_key   # NOTE the `trust-key:` value (43 chars)
python manage.py runserver 0.0.0.0:8000
```

Turn on the **server** gates (Django shell):

```python
from global_settings.models import GlobalSettings
c = GlobalSettings.load()
c.collaboration_bindings_enabled = True
c.collaboration_control_enabled  = True
c.live_recording_enabled = False     # 🔴 must be False or every request is refused (OD-03)
c.save()
```

**Apps** — the **client** gate, in each app you will use, `.env.local`:
`VITE_ASSISTANCE_ENABLED=true`. Two independent gates, both default OFF; either alone shows nothing.

* Owner = a **student** account in `shiksha-frontend` → `/live/room/:id` (or the student dashboard).
* Controller = a **teacher** account in the teacher dashboard → `/teacher/group-session/live/:id`
  (RC-011 *is* wired there now, contrary to older notes) or `shiksha-frontend`.
* You need a teacher, a student, and an **instant** group session both can join. Either create them
  through the apps or seed with `e2e/seed.py` (see Part 3) and use its API-driven users.

---

## Part 3 — Pre-flight: prove the stack before the real dialog

This runs the whole protocol with a software companion and tells you "my stack is down" from "my
code is wrong". On Windows set the companion path:

```powershell
cd D:\shiksha\shiksha-backend\shiksha-remote-companion
cargo build -p shiksha-companion-livekit --features testkit --example live_companion
$env:E2E_COMPANION = "$PWD\target\debug\examples\live_companion.exe"
$env:E2E_TRUST_KEY = "<trust-key from Part 2>"
$env:E2E_BASE = "http://127.0.0.1:8100"      # daphne's port; the SAME value the server was started with
$env:E2E = "$PWD\e2e"; $env:PYTHONPATH = $env:E2E; $env:DJANGO_SETTINGS_MODULE = "settings_e2e"
$env:E2E_DB = "$env:E2E\work\e2e.sqlite3"; $env:SEED_OUT = "$env:E2E\work\seed.json"
python manage.py migrate ; python $env:E2E\seed.py
# daphne config.asgi:application -p 8100   (in its own terminal, same env), then:
$env:E2E_SCENARIO = "resume"; python $env:E2E\run_linux.py
```

Expect `ALL CHECKS PASSED (40)`. **~1 run in 4 fails early** with `reliable sequence gap: got N,
expected 1` — an old harness race unrelated to Resume; just re-run. If *Resume* checks fail, stop
and read `RESUME-DESIGN.md` before going further.

---

## Part 4 — Build and run the REAL companion

```powershell
cd D:\shiksha\shiksha-backend\shiksha-remote-companion
cargo build -p shiksha-companion
# first time only: pair (the owner's browser confirms the code; 5 paired devices max per account)
.\target\debug\shiksha-companion.exe --api-base http://127.0.0.1:8000/api/sessions/collaboration/v1 --dev-http --trust-key <trust-key> --pair
# every time after:
.\target\debug\shiksha-companion.exe --api-base http://127.0.0.1:8000/api/sessions/collaboration/v1 --dev-http --trust-key <trust-key>
```

🔴 **Run it from a console window you keep visible.** The companion prints decisions to stderr
(`grant …: not approved (…)`, `activation refused by the server: …`). Seeing those lines is part of
the evidence below.

---

## Part 5 — Review the change (before you trust the run)

A person must read this; do not skip it. Files:
`shiksha-remote-companion/crates/core/src/companion.rs` — `hold_pause`, `teardown`, `held_grant`, the
`PhysicalActivity` arm of `on_transport`, `tick`, `activate`;
`crates/app/src/control.rs`, `crates/app/src/coordinator.rs`; `crates/transport/src/request.rs`
(`ready_from`, `require_held_for_resume`).

Answer **yes/no** and write the answers in your evidence file (Part 7):

1. Can a **held** pause ever inject input? (Expected: no — injection is torn down first.)
2. Can a resume skip the native dialog, or use a shorter dwell or a pre-ticked answer? (No.)
3. Does a hold survive anything that should end it — Stop, session lock, display/account change,
   disconnect, emergency-stop loss, the controller or companion leaving, the 55 s lapse? (No.)
4. Does physical input during a hold end it? (Expected **no** — the owner answers the dialog with
   it. It still ends a *running* grant.)
5. Can a resume be prompted for a grant this companion is **not** holding (after a restart)? (No.)

A Linux mutation sweep already exists (24 of 31 mutants killed; every survivor explained — see
`RESUME-DESIGN.md`). Do not redo it; review the **code**. If you want one anyway, run it with
`run_in_background` and then `git diff` to confirm the tree is restored — a sweep killed in the
foreground once left a live mutation on disk.

---

## Part 6 — Drive the real dialog (every row must pass)

First **temporarily** show the buttons, in your clone only (do not commit yet):

```powershell
cd D:\shiksha\shared
# in src\components\live\assistance\ControlStatusBar.jsx set:  export const PAUSE_SUPPORTED = true;
node sync.mjs ; # then restart the dev servers
```

Set up: companion running and paired → owner shares the screen and enables assistance → controller
requests control → owner approves in the browser → **answer the native dialog with the keyboard,
after the 3-second dwell** (moving the physical mouse can end control as `local_activity`) →
controller clicks the video once to engage. Confirm the cursor obeys. Then, in order:

| # | Do | Expected |
|---|---|---|
| 1 | Owner clicks **Pause** | Cursor stops obeying. Owner bar says paused. Controller sees "owner paused" (not a break). Server grant state is **`paused`**, never `failed`. |
| 2 | Controller keeps wiggling the mouse while paused | **Nothing moves.** |
| 3 | Owner presses the **Stop chord** (Ctrl+Alt+Shift+F12) during the pause | Ends for good (the Stop chord ends the whole screen share too); no resume possible. Re-share and re-do 1 afterwards. |
| 4 | Owner clicks **Resume** (within ~30 s) | The **native dialog appears again**, identical to the first one. |
| 5 | Answer **too early** (before 3 s) or **dismiss** it | Grant ends as `local_stop`; owner page says why; the console may print `grant …: not approved (…)` (🔴 note whether it does — see "log-line mystery"). |
| 6 | Re-do 1, **Resume**, wait the dwell, answer by keyboard | Control resumes under a **new epoch**; the controller must re-engage and then the cursor obeys again. |
| 7 | Re-do 1, then **wait ~60 s** without resuming | Companion drops the hold (~55 s); server ends the grant `expired`. Resume is no longer possible. |
| 8 | Re-do 1, **close and restart the companion**, then click **Resume** | 🔴 **No dialog may open** (this companion is not holding that pause). This is the only test that covers `control.rs`'s guard. |
| 9 | While paused, press a **real key / move the real mouse** | The hold must **survive** (it is how the owner answers the dialog). Then Resume works. |
| 10 | While *active* (not paused), move the real mouse >8 px | Control ends as `local_activity` — unchanged behaviour. |

**Log-line mystery (open question, settle it here):** earlier failed runs ended `local_stop` with no
"not approved" line in the log. In row 5, with the console visible, record **whether the line
printed**. Print → the earlier runs just lost stderr (how the companion was launched). No print →
a real gap in `control.rs`/`coordinator.rs`; write a file log and report it.

**If any row fails:** do **not** flip the flag. Revert your temporary change
(`git -C D:\shiksha\shared checkout -- .` then `node shared/sync.mjs`), write the failure and the
console output into the evidence file, and fix the cause (core/transport/app changes need the
test + mutation discipline in `ONBOARDING.md` §6).

---

## Part 7 — Record evidence

Create `docs/architecture/shiksha-remote/evidence/resume-windows-<date>.md` with: the Part 5 answers
(1–5); the table above with PASS/FAIL per row; the companion console output for rows 5 and 8; the
Windows version; the commits you ran against. Commit it to the backend branch.

---

## Part 8 — Only if every row of Part 6 passed: turn it on

In the **clone of `shared`** (never an app's copy):

1. `src/components/live/assistance/ControlStatusBar.jsx`: keep `PAUSE_SUPPORTED = true`, and make
   the Resume button's text say a confirmation will appear on the owner's computer
   (e.g. "Resume — confirm on your computer").
2. Sync and verify:
   ```powershell
   node shared/sync.mjs ; node shared/sync.mjs --check
   cd shiksha-teacher-dashboard ; npx vitest run src/components/live/assistance ; node --test src/collaboration/inputTransport.test.js ; npm run build
   cd ..\shiksha-student-dashboard ; (same three)
   cd ..\shiksha-frontend ; (same three)
   ```
3. Commit **in each of the four repos** (message: why, with the evidence-file name), then push —
   🔴 `shared` to **`astra-shared-canonical` only, never `main`**:
   ```powershell
   git -C shared push origin HEAD:astra-shared-canonical
   git -C shiksha-frontend push                      # Dev
   git -C shiksha-teacher-dashboard push             # feat/counsellor-console-v2 (carries unrelated WIP: stage narrowly)
   git -C shiksha-student-dashboard push             # Dev
   git -C shiksha-backend push                       # evidence + docs
   ```
4. Nothing deploys itself — no repo auto-deploys, dev included.

---

## Part 9 — Close the loop (so nobody redoes this)

* Tick the checklist at the top of `WINDOWS_TODO.md`; mark `RESUME-DESIGN.md`'s "Left" items done.
* Update `REMOTE_FINAL.md` §3 and the root `CLAUDE.md` Astra paragraph: the Resume open-job line
  becomes "done on <date>, evidence in `evidence/resume-windows-<date>.md`".
* Add one line to your memory index if you keep one.

---

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| No assistance UI at all | one of the two gates is off (Part 2) |
| "recording cannot be ruled out" | `live_recording_enabled` is True |
| `device_limit_reached` at pairing | 5 devices max per account; unlink old ones (`run_linux.py` does it) |
| `device_proof_invalid` at pairing | daphne/server started without the same `E2E_BASE` as the harness; kill the stale process **by PID** |
| Control ends the moment it starts | physical mouse/keyboard touched; or the Enter *release* (fixed in `95ff580e`); answer dialogs by keyboard |
| `binding_stale` on a long run | a browser binding lives 6 s and must be renewed every 2 s; real browsers do, scripts must |
| Approved but nothing injects | native dialog not answered — approved is not active |
| Controller sees nothing after resume | the epoch changed: click the video again to re-engage |
| Share request vanishes | its TTL is ~30 s; the owner must answer promptly |
| `reliable sequence gap: got N, expected 1` in the harness | the old 1-in-4 harness race; re-run |
| Resume dialog never appears | the heartbeat only lists it for 30 s after the owner clicks Resume, and only if the companion is *holding* that pause (row 8 is the same thing on purpose) |

## Timings to keep in mind

Consent dwell **3 s** · resume intent window **30 s** · companion hold **55 s** · server hold
**60 s** · controller's first heartbeat within **~1 s** of activation · lease renewed every **1 s**
· share request TTL **~30 s** · binding TTL **6 s** (renew every 2 s).
