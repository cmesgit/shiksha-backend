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

## Done and proven end to end (2026-12-01)

The first full run of the real app against the real backend and LiveKit passed: pairing (native
dialog clicked), share, request, approval, consent, activation, three pointer moves landing on
the real cursor, owner terminate. It found seven bugs (HANDOFF has the list). Re-run with
`shiksha-remote-companion/e2e/README.md`.

## Done and compiled, never run on real hardware

* **Native pairing** is now proven by the end-to-end run (a person clicked it).
* **Lost-Stop-chord detection** (`EmergencyStop::is_alive`, watchdog raises
  `EmergencyStopLost` once): one test proves a live registration reports alive; the dead-thread
  path is not provoked on hardware.
* **Administrator-window warning** (`elevation::front_window`, indicator text): the pure
  decision is tested (5 tests); a real reading of an ordinary window is `Reachable`; the
  `ElevatedAbove` side needs an administrator window in front. Check: `manual -- front`.

## Still needs a Windows machine (in priority order)

### 1. Remaining end-to-end gaps

Also proven on real hardware (2026-12-01, `e2e/run.py`): a **controller going silent** (`heartbeat_timeout`
after 1.00 s, share survives) and the **Stop chord during a live grant** (`local_stop` in ~0.2 s, the
share ends too, cursor stops following; the chord was pressed with synthetic key events,
`E2E_AUTO_CHORD=1`; two attempts with a person pressing it did not register and were not
investigated further, so a *human* press during a live grant is still worth one more look).

**Keyboard** input is proven too: with `keyboard.physical` approved, `key` down/up for H and I typed "hi" into a focused window the run opens itself (`e2e/keytarget.py`, so a keystroke can never land in a person's own window).

**Key refusals** are proven too (`refusals`, `nocap` rounds): a key outside the allowlist (`unsupported_key`), Ctrl+Alt+Shift+F12 injected as a chord (`prohibited_chord`, never reached the OS), and a key without `keyboard.physical` (`capability_denied`) are each refused, nothing is typed, and the grant survives to type a normal key afterwards. This found a real bug: a refused reliable packet never recorded its sequence number, so the controller's NEXT packet looked like a gap and ended the grant with `sequence_gap` (fixed in the core and in how the transport hands over a decoder-refused packet's `seq`).

Not covered: the app **reconnecting**
mid-grant; **two displays**. Extend `e2e/run.py` for each.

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
