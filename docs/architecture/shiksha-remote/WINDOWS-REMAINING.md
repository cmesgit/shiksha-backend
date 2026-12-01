# Windows: what is finished, what is proven, and what still needs a Windows machine

**As of 2026-12-01.** Written so the rest of the work can move to Linux. Everything below
that is not in the "still needs Windows" section is done as far as it can be without more
hardware or people. Trust `git log` over this page.

## Done and proven on real Windows hardware

| What | Evidence |
|---|---|
| Stop chord and the status window's Stop button close the gate | hardware, `manual -- status` |
| Native consent dialog: real mouse click and real keyboard approve first try | hardware |
| **T13**: injected mouse (12/12) and injected keyboard (18/18, plus 60/60 earlier) are refused; approval evidence is kind-matched and 250 ms | hardware, `manual -- consent-injected[-kbd]` |
| **T09**: killing the process while Shift or a mouse button is held releases it within ~25 ms (5/5, 3/3); chord mid-hold releases; **helper-death gap found and fixed** (`grant::supervise`) | hardware, `manual -- t09*` |
| Screen capture of the real display via the SDK's capturer: ~14 fps, picture present, a region off by one pixel publishes zero frames | hardware, `capture_probe` |
| The whole Rust workspace builds and passes on Windows (core 193, transport 98, platform-windows 98 = 91 unit + 7 through-the-gate, livekit 5 (11 with `--features testkit`), app 14) | `cargo test --workspace` |

## Done and compiled, never run on real hardware

* The share sequence (`app/src/share.rs`), the coordinator thread, the control/lease threads,
  the room event pump wiring. Their *pieces* are tested (fake server, loopback socket, real
  LiveKit server via the room harness, real server-signed tokens); the **composition has never
  run**.
* **Native pairing confirmation** (`app --pair` on Windows): replaces a console stand-in that
  counted a typed answer as physical. Compiled; the dialog itself is the same as the verified
  consent dialog, but *this instance* has not been clicked. Check: `manual -- pairing`.
* **Lost-Stop-chord detection** (`EmergencyStop::is_alive`, watchdog raises
  `EmergencyStopLost` once): one test proves a live registration reports alive; the dead-thread
  path is not provoked on hardware.
* **Administrator-window warning** (`elevation::front_window`, indicator text): the pure
  decision is tested (5 tests); a real reading of an ordinary window is `Reachable`; the
  `ElevatedAbove` side needs an administrator window in front. Check: `manual -- front`.

## Still needs a Windows machine (in priority order)

### 1. First full end-to-end run of the real app (the most important)

Everything above composes only here. Needs a person at the machine for two clicks.

1. Backend on Python 3.12 (see `LINUX-NEXT.md`), `COLLABORATION_CANONICAL_URL` set to the exact
   base the companion will use, LiveKit URL/key/secret set to a local dev server
   (`room-test/`), `collaboration_bindings_enabled` and `collaboration_control_enabled` on.
2. `python manage.py print_control_public_key`, then run the companion with
   `--api-base <that exact base> --dev-http --trust-key <key>`.
3. Pair (`--pair`): the native dialog appears; click Allow after the dwell.
4. Owner's browser registers a binding, creates a host binding for the device; the companion's
   next heartbeat shows the share dialog (room label in it); click Allow; the screen publishes.
5. Owner enables assistance, controller requests, owner allows in the browser; the companion's
   control dialog appears; click Allow; `ready` reaches the controller.
6. Controller sends a pointer move; **verify the real cursor moved** (GetCursorPos) to within
   the 2 px budget. Use only `pointer.move` so a mistake cannot type into a window.
7. End by the owner's Stop chord, then by the controller going silent.

Expect to find bugs: every previous seam test found one (real tokens found two). Treat the first
run as exploratory.

### 2. Hardware and accessibility passes not yet done

* **Keyboard-only** and **screen-reader** (Narrator, NVDA) use of the consent, status and pairing
  windows. The controls are native, so it is *likely* to work; it is untested.
* **High DPI** and **per-monitor DPI changes** while a dialog is open (layout uses the system
  DPI at open time).
* **Elevated window in front** (positive side of `elevation`).
* **Cursor in the captured video**: the capturer is asked to include it; nobody has looked.
* **CPU / encoder cost** of capture plus publish over a real class length.
* **Multi-monitor**: only the primary display is shared. Choosing among several displays is
  **not written** (needs a selection window and `AppInput::retarget`, which exists).
* **T22 walkthrough** with the safeguarding owner, and the dwell-length decision (3 s is a
  placeholder).
* **Reconnect**: the SDK's transparent reconnect must end authority; untested live.

### 3. Shipping

* Signed installer (RC-028), code signing, auto-update trust (`deployment-rollout.md`).
* Hardware-held (TPM) device key: the DPAPI store does **not** stop same-user code.
* The cleanup helper must ship next to the app and be signed with it.

## Known limits and traps (Windows)

* **Application Control / Smart App Control** blocked unsigned builds on this machine at times
  (os error 4551) and cleared after Smart App Control was turned off. If it returns, that is the
  cause, not the code. Turning it off is one-way.
* Launching a window-creating program with `-WindowStyle Hidden` hides its first window.
* `SetCursorPos` does not register as physical input; `SendInput` does carry the injected flag.
* An injected press of the same kind within 250 ms after a real one still passes (residual).
* If the app and its cleanup helper die together, a held key stays held.
* `ScreenShare::start` must run inside a Tokio runtime.
* Repo files are CRLF in the Windows working copy and LF in the repository (autocrlf).

## How to re-run what exists

```powershell
cd shiksha-remote-companion
cargo test --workspace
cargo run -p shiksha-companion-platform-windows --example manual -- <status|consent-physical|consent-keyboard|consent-injected|consent-injected-kbd|t09|t09-chord|t09-button|pairing|front>
cargo run -p shiksha-companion-livekit --example capture_probe
.\room-test\run.ps1 -Server C:\path\to\livekit-server.exe     # room harness, 23 checks
```
