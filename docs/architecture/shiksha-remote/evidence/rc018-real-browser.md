# RC-018 driven in a real browser — 9 Dec 2026

The browser half of private file transfers, built in
[`rc018-private-transfer-ui.md`](rc018-private-transfer-ui.md), run against
the real stack from a real browser for the first time. Its §6 named this as
the one thing left and the place this kind of code has always broken; it did
again. **Five defects, three of them in shipped code that no test could see.**

## 1. The stack

| Piece | What ran |
| --- | --- |
| Backend | Django on `daphne 127.0.0.1:8100`, `settings_e2e`, the e2e sqlite DB, `collaboration_{bindings,control,transfers}_enabled` all True |
| LiveKit | `livekit-server --dev` v1.13.11 on 7880, real SFU, real byte streams |
| App | `shiksha-frontend` from the `rc018` worktree, Vite dev server on `http://localhost:5173`, `VITE_ASSISTANCE_ENABLED=true` |
| Browser | a real browser in the Claude desktop pane, signed in as the seeded owner |
| Peer | `e2e/run_browser_peer.py` — the proven RC-017 implementation, as the other person |

🔴 **Why a scripted peer and not two browsers.** Two tabs of one browser share
one cookie jar, so they cannot be two different signed-in people. The peer is
code already proven against the server in RC-017; the browser is the code
under test. Each round runs the browser on one side and the peer on the other.

🔴 **Both on `localhost`, deliberately.** With the app on `localhost:5173` and
the API on `127.0.0.1:8100` those are different *sites* for cookies, so
`SameSite=Lax` drops the session cookie on every XHR and everything 401s.
Ports are ignored for same-site, so one host name fixes it.

## 2. What the run proved

Both directions, end to end, over a real SFU:

**Browser as sender** (`E2E_PEER_MODE=receive`) — 9/9 checks:

- the browser asked for the peer's binding privately, over the ratified
  `shiksha.collab.bind.v1` handshake, directed at one identity;
- the offer reached the recipient carrying name, size, type and warning;
- **nothing was streamed before the offer was accepted** (`stream_id` null);
- the stream header matched the server's record in every field — id, topic,
  version, digest, size, sender identity, recipient;
- every byte arrived (400,000/400,000) and hashed to the digest the browser
  had computed locally before offering;
- the server recorded `received` from the recipient's receipt.

**Browser as recipient** (`E2E_PEER_MODE=send`) — 8/8 checks:

- the browser answered the handshake with its own binding id;
- the offer was created against that id, and the server aimed the stream at
  the browser's identity and nobody else;
- the browser verified the bytes and the server recorded `received`;
- the arrived file waited for an explicit **Save**, never auto-opened.

**A declined offer** — the server's warning for a `.exe` reached the person
verbatim ("Be careful. This is a program or script…"), it was **warned, not
blocked** as the owner decided, and declining sent nothing.

## 3. What it found

### 3.1 🔴 CORS blocked the entire browser plane in every deployed environment

`POST /bindings/` failed in the browser with:

> Request header field `idempotency-key` is not allowed by
> Access-Control-Allow-Headers in preflight response.

Every unsafe collaboration route demands an `Idempotency-Key`
(`collaboration/auth.py:35`), and the app is served from a different origin
than the API everywhere it is deployed. A cross-origin request carrying a
non-safelisted header is preflighted, and the browser **refuses to send it at
all** unless the header is named in `CORS_ALLOW_HEADERS`. Nothing reaches
Django, so nothing appears in any log.

This is not an RC-018 bug — it has been true of **every Astra browser route
since RC-010**, dormant only because the feature ships flag-off. Nothing could
have caught it: the Python e2e harness uses `requests`, which does not
preflight, and a same-origin dev setup does not either.

Fixed in `config/settings_base.py` (one line plus the reasoning), with
`sessions_app/tests_collaboration_cors.py` — 3 tests, including a real
preflight through the middleware and a check that the header the server
demands is the header CORS allows.

### 3.2 🔴 A finished transfer disappeared, telling the sender nothing

The snapshot carries only `offered` / `accepted` / `sending`. The moment the
recipient's receipt landed, the record went terminal and the row dropped out
of `transfers` entirely — so **a send that worked and a send that failed
looked identical: an empty form.** For a private file send, "did it arrive?"
is the one thing the sender needs.

Fixed in `useFileTransfers.js`: a transfer this tab was tracking that leaves
the live window is read once from the server, and that verdict stays on screen
until dismissed. The verdict comes from `readTransfer`, never from this tab's
own hopes about the bytes it wrote.

Now reads **"Delivered to e2e_controller. They have the file."**

### 3.3 🔴 Declining showed the recipient nothing at all

The new verdict table was keyed `declined`. The server's word is **`rejected`**
(`transfers.py:90`). A key that is not one of the eight states in `TRANSITIONS`
renders nothing — silently, with no error anywhere.

Fixed, and pinned: `PrivateTransferPanel.test.jsx` asserts the table's keys
are exactly the server's terminal states, and that each one says something to
each side. A table keyed by a server vocabulary has to be checked against that
vocabulary.

Now reads **"You declined it. Nothing was sent."**

### 3.4 🔴 The first binding ask is routinely lost

A data packet addressed to one identity is dropped outright while the data
channel to that peer warms up. Measured here: the first ask went unanswered
and the **identical second ask was answered at once**. The browser asked once,
with a 4-second timeout — so picking someone who had just joined would report
that they cannot receive files, which is simply untrue.

Fixed: `askForBinding` now re-sends every 1.2s inside its 4s window, stops the
moment it is answered, and clears both timers on unmount. Re-asking is safe —
the asker keeps the first answer and a peer answers at most once a second.
Neither side can prevent the warm-up; both now retry.

### 3.5 `sync.mjs --only=` reported success while syncing nothing

`--only=src/collaboration/x.js` (the path as it looks from the repo root, not
the registry's path under `src/`) matched no entry, printed "already up to
date" and exited 0 — while every app kept the old file. It now refuses, names
the near match and says what to pass.

Not a product bug, but it is how a canonical edit silently fails to ship, and
this run hit it.

## 4. Smaller things, deliberately left

- **The recipient is told nothing when a file they received ends `received`.**
  Their own card already says it arrived and offers Save / Discard — and once
  they have chosen, this tab does not know which, so any verdict would be a
  guess.
- **A reload loses a verdict.** Nothing about a transfer is persisted, by
  design; a refresh is a clean slate.
- **The recipient picker shows `participant.name || identity`.** A participant
  with no name would render a 70-character UUID. The real server always sets a
  name (`services/group_session_token.py` → `with_name`), so this only showed
  up because the scripted peer named itself after its own identity; the peer
  now mints its token the way the server does.

## 5. Results

| Check | Before | After |
| --- | --- | --- |
| teacher `vitest run` | 142 passing, 1 pre-existing file failing | **153 passing**, same 1 file |
| `vite build` × 3 apps | green | **green** |
| `eslint` on the changed files | clean | **clean** |
| `sync.mjs --check` | 3 pre-existing drifts | **same 3**, none new |
| browser-as-sender round | — | **9/9** |
| browser-as-recipient round | — | **8/8** |

The one failing test file, `inputTransport.test.js`, fails the same way on a
clean `origin/Dev`: it is a `node --test` file that `vitest run` cannot read.

## 6. How to run it again

```
# stack: livekit-server --dev; daphne on 127.0.0.1:8100 with settings_e2e;
# vite on http://localhost:5173 with VITE_ASSISTANCE_ENABLED=true
E2E_BASE=http://localhost:8100 PYTHONPATH=$E2E \
E2E_PEER_MODE=receive python e2e/run_browser_peer.py   # browser sends
E2E_PEER_MODE=send    python e2e/run_browser_peer.py   # browser receives
```

Then drive the browser: open the room, the Files tab, and the **Send
privately** panel beneath the room's own files.

## 7. What is still not done

- **Never run between two real people in two real browsers.** The scripted
  peer speaks the same wire protocol and the server cannot tell the
  difference, but a second human browser would also exercise the second
  browser's own `AssistanceProvider`, worker and picker.
- **Nothing here touched the control-conflict rule in a browser.** The panel
  mirrors the server's refusal before the click; the refusal itself is covered
  by `tests_private_transfers.py`, not by this run.
- **Still OFF.** Both flags default False and `VITE_ASSISTANCE_ENABLED` is not
  set in any deployed build.
