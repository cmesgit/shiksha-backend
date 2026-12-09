# End-to-end run (Windows, a person at the machine)

Runs the **real** companion app against the **real** Django backend and a **real** LiveKit
server. The owner's and controller's browsers are simulated: real login, cookies, CSRF,
`Origin`, idempotency keys, and real LiveKit participants (the server checks them). The app's
native dialogs are real: **a person must click Allow** on pairing (first run only), share and
control, and must keep their hands off the mouse afterwards (a physical mouse move ends control
by design).

What it proves, in order: pairing -> share (screen published, host binding `ready`) -> owner
enables assistance -> controller requests -> owner approves -> the app learns of it from the
heartbeat -> control dialog -> activation -> three `pointer.move` packets, each checked against
`GetCursorPos` (2 px budget) -> owner terminates -> the app stops and the cursor no longer
follows. `E2E_SCENARIOS=keys,refusals,nocap,owner,silent,chord` picks rounds (all six by default; `refusals`: a key outside the allowlist, then Ctrl+Alt+Shift+F12 as a chord, then a normal key; `nocap`: a key with only the pointer approved; and: `keys` types "hi" into
a window the run opens itself, then the three endings: owner terminate, controller silent, Stop chord); `E2E_AUTO_CHORD=1` presses the chord with synthetic keys.

## Setup (once)

Needs Python with the backend's requirements plus `requests livekit livekit-api daphne`, a
`livekit-server` binary, and the app built (`cargo build -p shiksha-companion`).

```powershell
$e2e = "D:\path\to\shiksha-remote-companion\e2e"; $work = "$e2e\work"; New-Item -ItemType Directory -Force $work
$env:PYTHONPATH = $e2e; $env:DJANGO_SETTINGS_MODULE = "settings_e2e"; $env:E2E_DB = "$work\e2e.sqlite3"
$env:REPO = "D:\path\to\repo-root"; $env:SEED_OUT = "$work\seed.json"
cd $env:REPO
python manage.py migrate
python seed.py            # run as: python $e2e\seed.py   (writes seed.json)
python manage.py print_control_public_key    # note the trust-key value
livekit-server --dev --node-ip 127.0.0.1     # separate window
python -m daphne -b 127.0.0.1 -p 8000 config.asgi:application   # separate window, same env vars
```

## Run

```powershell
$env:E2E_TRUST_KEY = "<trust-key from above>"
python -u $e2e\run.py
```

**`reconnect` round (not in the default set):** start `python e2e\relay.py --listen 7890 --target
7880 --cut e2e\work\relay.cut` and run daphne with `E2E_LIVEKIT_URL=ws://127.0.0.1:7890`, then
`E2E_SCENARIOS=reconnect`. It cuts only the app's LiveKit signalling mid-grant and restores it.

**`api_outage` round:** start `python e2e\relay.py --listen 8101 --target 8100 --cut
e2e\work\api.cut --all`, run daphne with `E2E_BASE=http://127.0.0.1:8101` (the canonical URL is
the DPoP `htu`, so it must name the relay), and run.py with `E2E_BASE=http://127.0.0.1:8100
E2E_APP_BASE=http://127.0.0.1:8101 E2E_SCENARIOS=api_outage`. It cuts the app's API mid-grant
and checks the revoke lands by retrying. The cut lasts about 13 s, past the share's 6 s TTL, and
the share must survive it: the companion revives it (`HOST_RECONNECT_GRACE_SECONDS`). Run it alone:
the app's API goes through the relay.

**`held` round:** the controller holds Right Shift; the person presses the Stop chord with LEFT
Shift; Right Shift must be released.

The script prints `>>>>>> PROMPT:` before each dialog. Pairing is skipped when the account
already has a paired device. Restart daphne after any backend change (it holds old code).

## Traps found while building it

* Auth cookies are `Secure`; over plain HTTP they are copied into the jar by hand (`lib.py`).
* `bindings/` makes the server ask LiveKit who is in the room, so the simulated browsers must
  really join with identity `{user.id}_{session.id}`.
* Launching the app with a hidden window hides its first dialog.
* The cache is process-local (locmem), so the simulated browsers must go through HTTP, never
  call Django in-process.
