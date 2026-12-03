# Windows TODO — what only a Windows machine can finish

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

### 1.2 App reconnecting mid-grant

SDK reconnect **must end authority**. Untested live. Kill the network for a few
seconds mid-grant and confirm control does not silently resume on reconnect.

### 1.3 `room_label` is untrusted text on the consent prompt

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

### 1.5 Accessibility of the native windows

Keyboard-only and screen-reader use of the consent, status and pairing windows.
High DPI and per-monitor DPI changes. The consent dialog is the one screen that
absolutely must be usable by everyone — a student who cannot read it cannot
meaningfully refuse.

### 1.6 Two displays

Only the primary display is shared. `AppInput::retarget` exists; no selection
UI. Decide whether multi-display ships at all before building it.

### 1.7 Cursor in the captured video; CPU/encoder cost over a class length

Nobody has looked. Worth one 40-minute session with Task Manager open.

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
