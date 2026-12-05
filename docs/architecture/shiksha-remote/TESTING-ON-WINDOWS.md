# Testing Shiksha Remote on your own Windows PC

Everything needed is pushed. This is the shortest path from a fresh clone to
clicking on a student's screen from a browser.

Written 2026-12-01, after RC-015's browser input engine landed and was mounted
in `shiksha-frontend`.

> ⚠ **2026-12-05: for finishing Pause/Resume use [WINDOWS-GUIDE-RESUME.md](WINDOWS-GUIDE-RESUME.md).**
> Two items below are stale: `shared/` now HAS a remote (`cmesgit/shared`, branch
> `astra-shared-canonical`), and the teacher dashboard CAN now request control (RC-011 is wired).

## 🔴 Before anything: four things that are not obvious

1. **Nothing is on `main` or `dev`.** The entire backend lives on
   `docs/shiksha-remote-plan-on-dev`; `sessions_app/collaboration/` does not
   exist on either integration branch. The frontend work is on `Dev`.
2. **Two independent feature gates, both default OFF.** The client flag alone
   cannot conjure the feature and the server flags alone show no UI. Both.
3. **`shared/` has NO git remote.** It exists only on the original laptop. You
   do not need it to run or test — every app already contains its synced copy —
   but **do not edit `src/api/collaborationService.js`,
   `src/hooks/useCollaboration.js`, `src/components/live/assistance/*` or
   `src/collaboration/*` on your PC**. Those are generated copies; edits there
   are silently reverted by the next sync on the laptop. See "If you need to
   change a shared file" at the bottom.
4. **The teacher dashboard cannot request control yet.** RC-011 was never
   integrated there (no `AssistanceProvider` is mounted). Test from
   `shiksha-frontend`'s `/live/room/:id`, which is wired.

## 1. Branches

```
shiksha-backend    docs/shiksha-remote-plan-on-dev
shiksha-frontend   Dev
```

## 2. Backend

```powershell
# Python 3.12 and the pinned requirements.
python manage.py migrate
python manage.py print_control_public_key     # note the trust-key value
python manage.py runserver 0.0.0.0:8000
```

Turn the server-side gates on (Django shell or admin → Global settings):

```python
from global_settings.models import GlobalSettings
c = GlobalSettings.load()
c.collaboration_bindings_enabled = True   # lets a browser bind to a room
c.collaboration_control_enabled  = True   # lets a grant exist at all
c.live_recording_enabled = False          # 🔴 see note below
c.save()
```

🔴 **`live_recording_enabled` must be False.** OD-03 refuses assistance whenever
recording cannot be ruled out, and it keys on this single global switch. With it
on, every request is refused with "recording cannot be ruled out" — which looks
like a bug and is not one.

## 3. LiveKit

```powershell
livekit-server --dev --node-ip 127.0.0.1
```

`--dev` uses key `devkey` / secret `secret`, which is what the backend settings
expect locally. v1.13.11 is the version the harnesses are verified against.

## 4. Frontend

The client half of the release gate is an env var. In `shiksha-frontend/.env.local`:

```
VITE_ASSISTANCE_ENABLED=true
```

Then `npm install && npm run dev`.

Without it, `AssistanceProvider` is disabled and **every assistance surface
renders null** — no menu, no dialogs, no input surface. That is by design: the
client flag is deliberately not enough on its own, and neither are the server
flags.

## 5. The companion

```powershell
cd shiksha-remote-companion
cargo build -p shiksha-companion
.\target\debug\shiksha-companion.exe --api-base http://127.0.0.1:8000/api/sessions/collaboration/v1 --dev-http --trust-key <from step 2> --pair
```

Then run it without `--pair` for normal operation. Smart App Control can block
unsigned local builds (os error 4551); turning it off is one-way, so prefer a
disposable VM if that matters on your machine.

## 6. What a working run looks like

1. Student (owner) opens `/live/room/:id`, companion running and paired.
2. Owner shares their computer and enables assistance from the assistance menu.
3. Teacher (controller) opens the same room, requests control.
4. Owner approves in the browser, then **confirms on the native dialog** — the
   two-step consent is the whole safety property; approving in the browser
   alone injects nothing.
5. The companion's screen appears as the spotlight. Because it publishes as
   `rcdev_<host_binding_id>`, `ControlledScreen` recognises it and wraps it.
6. The controller **clicks the video once to engage**, then the cursor and
   keyboard drive the remote machine. Esc, clicking away, or switching tabs
   disengages and releases everything held.

🔴 **After engaging, do not touch the owner's real mouse or keyboard.** A real
mouse move beyond 8px or any real key press on the owner's machine ends control
by design (`local_activity`). That is the safety feature, not a crash.

## 7. If something looks broken, check these first

| Symptom | Cause |
|---|---|
| No assistance UI at all | one of the two gates is off (step 2 / step 4) |
| "recording cannot be ruled out" | `live_recording_enabled` is True (OD-03) |
| Request refused instantly | the owner has not enabled assistance on their share |
| Approved but nothing injects | the native confirm has not been answered — approved is not active |
| Control ends the moment it starts | someone touched the owner's real mouse/keyboard |
| Clicking the video does nothing | engage first; the surface is focus-only and opt-in |
| Cursor lands in the wrong place | report it — the letterbox transform has tests, so this would be a real bug |

## 8. Verifying without a second machine

`shiksha-remote-companion/e2e/run_linux.py` plays a full companion in software
(real `transport`, real core, `FakeInputAdapter`). It is how the protocol was
verified without Windows, and it is the fastest way to tell "my browser code is
wrong" from "my stack is down". `e2e/probe_browsers.py` checks only the browser
half. See LINUX-NEXT §4; both run on Windows too.

## If you need to change a shared file

The canonical copies live in `shared/src/**` on the original laptop and are
propagated by `node shared/sync.mjs`. Since `shared/` has no remote, the safest
options are, in order:

1. Make the change on the laptop, sync, push the apps.
2. Give `shared/` a remote and push it — it is a normal git repo with no
   remote configured, not a special case.
3. As a last resort, edit the app copy and say so loudly in the commit, so the
   next sync does not silently revert it. This is how
   `SettingsModal.jsx` ended up diverging, and the divergence hid a real bug
   for a while.
