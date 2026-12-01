# Shiksha Remote companion: hand-off guide (2026-12-01)

Start here if you are picking this up. It says what is true now, how to prove it, what is left,
and the traps. When this page and `git log` disagree, trust `git log`. Older detail lives in
[HANDOFF.md](HANDOFF.md) (history), [WINDOWS-REMAINING.md](WINDOWS-REMAINING.md) and
[LINUX-NEXT.md](LINUX-NEXT.md).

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

## 2. Prove it still works (15 minutes, a person at a Windows machine)

1. Unit and integration: `cd shiksha-remote-companion; cargo test --workspace` (expect all green).
2. Room harness against a real LiveKit server (no person needed):
   `.\room-test\run.ps1 -Server C:\path\to\livekit-server.exe` -> `ALL CHECKS PASSED` (23).
3. Backend: `python manage.py test sessions_app.tests_collaboration_grants
   sessions_app.tests_collaboration_leases sessions_app.tests_collaboration_approved_grants
   sessions_app.tests_host_binding_routes` (settings `config.settings_test`). One pairing test
   (`DPoPProofTest`) fails only in an unpinned-dependency environment (PyJWT version), not on code.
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
  synthetic keys (a human press during a live grant did not register in two attempts and has not
  been investigated).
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
| 🔴 Capture swap under an ACTIVE grant | `mark_ready` absorbs a capture change that `heartbeat` refuses, and no lease-time check catches it. Reproduced; needs a reject-vs-invalidate decision. [evidence/capture-rebind-under-active-grant.md](evidence/capture-rebind-under-active-grant.md) |
| App reconnecting mid-grant | SDK reconnect must end authority; untested live. |
| Two displays | Only the primary display is shared; selection UI not written (`AppInput::retarget` exists). |
| Human Stop-chord press during a live grant | Proven with synthetic keys only. Worth one manual check. |
| Accessibility passes | Keyboard-only and screen-reader use of consent/status/pairing windows; high DPI and per-monitor DPI changes. |
| Elevated (administrator) window in front | Positive side of the warning untested. |
| Cursor in the captured video; CPU/encoder cost over a class length | Nobody has looked. |
| T22 walkthrough with the safeguarding owner; dwell length (3 s is a placeholder) | Needs a person and a decision. |
| Shipping | Signed installer, code signing, auto-update trust, TPM-held key, cleanup helper shipped and signed with the app. |
| Browser input engine (controller side) | Not started; the e2e driver stands in for it. |
| Dead-code warnings | `Coordinator.api_base`, `allow_insecure`, `Sharing::host_binding_id` are now unused. |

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
