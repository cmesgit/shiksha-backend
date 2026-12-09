# RC-018 — the browser half of private file transfers (2026-12-09)

**Verdict: built, unit-tested and building green in all three web apps; NOT
yet driven in a real browser against a real stack.** RC-017 proved the server
and LiveKit halves with a Python receiver standing in for this code; what is
here is that receiver's real counterpart, plus the sender, plus the UI.

Branches: `rc018/private-transfers` in `shared`, `feat/rc018-private-transfers`
in `shiksha-frontend`, `shiksha-teacher-dashboard` and
`shiksha-student-dashboard` (each cut from that repo's `Dev`).

Ships **OFF**: the client gate is `VITE_ASSISTANCE_ENABLED`, the real gates
are `collaboration_bindings_enabled` + `collaboration_transfers_enabled`, both
default False, and every route answers 404 until they are on.

## 1. Binding discovery — DECIDED 2026-12-09

`POST transfers/` requires `recipient_binding_id`. **No route on the
collaboration plane returns anybody else's binding id.** `GET snapshot/`
returns host bindings, this principal's grants and this principal's transfers
(`collaboration/views.py::snapshot`) — nothing about who else is bound.
`api-contracts.md` never says how a sender is supposed to learn it, and
RC-017's own e2e sidesteps the question by reading the other simulated
browser's id out of its own process.

So a sender cannot address an offer with anything that exists today. Two ways
out were put to the owner, who **chose A on 2026-12-09**:

| | How | Cost |
|---|---|---|
| **A — CHOSEN** | The two tabs ask each other over the LiveKit data channel they already share: `{v:1,t:"bind-who"}` to **one** identity, answered `{v:1,t:"bind-is",binding_id}` to the asker only. | No server change. Adds a browser event vocabulary — which is now **in the contract**, not a local invention. |
| **B — not taken** | A new route, `GET collaboration/v1/participants/`, returning the room's bindings to anyone bound to the room. | A server contract change, and a route that hands every member a roster of identifiers on every poll whether or not anyone is sending anything. |

A was chosen because it needs no server change and can be made *directed* — it
is sent only when a person has picked that one participant to send a file to,
which matches "offers/requests privately target involved users, no full-room
toast". A binding id is an identifier, not a bearer credential: every route
re-checks ownership against the authenticated principal (`_require_binding`,
`bindings.owned_by`), so learning someone's id lets you do exactly one thing
the owner has already allowed anyone in the room to do — offer them a file,
which they then have to accept.

**Ratified into the pack**, so the next agent does not read it as a fork:
`realtime-event-contracts.md` §"Browser↔browser binding discovery (ratified 9
Dec 2026)" is now the source of truth for the topic and both frames, and the
topic was renamed from the working `astra.v1` to **`shiksha.collab.bind.v1`**
to match the pack's naming. Two ceilings in that section are enforced in code
and tested, not merely documented: **one answer per peer per second**, and a
`binding_id` over 64 characters is refused rather than cached.

B remains the fallback if a sender ever has to address someone whose tab is
not answering; swapping to it touches one function, `askForBinding` in
`shared/src/collaboration/useFileTransfers.js`.

## 2. What was built

Canonical in `shared/src/**`, propagated by `shared/sync.mjs` (entries added
for each).

| File | What |
|---|---|
| `api/collaborationService.js` | the six transfer routes, `TRANSFER_TOPIC`, `MAX_REALTIME_BYTES` |
| `collaboration/fileStreams.js` (new) | `streamRefusal` (the header↔record gate), the bounded send loop, the bounded verified read, `downloadBlob` |
| `collaboration/fileHash.worker.js` (new) | SHA-256 of a Blob off the main thread |
| `collaboration/useFileTransfers.js` (new) | the engine: one byte-stream handler, the send reaction, binding discovery, held Blobs |
| `components/live/assistance/PrivateTransferPanel.jsx` (new) | the UI |
| `components/live/assistance/AssistanceProvider.jsx` | `transfers` + transfer actions + `room` prop + `useAssistanceOptional` |
| `components/live/assistance/assistance.css` | the `pt-` block |
| `collaboration/fileStreams.test.js`, `collaboration/useFileTransfers.test.jsx` (new) | 38 tests |

Per-app, not shared: each `src/components/live/FilesPanel.jsx` renders
`<PrivateTransferPanel />` **below** the room's own file list (an addition,
never a replacement), and each `GroupSessionClassroomUI.jsx` passes
`room={room}` to the provider.

### Why the engine is in the provider, not the panel

`FilesPanel` mounts only while the files tab is open. An engine that
unmounted mid-stream would drop the file, leave the sender producing into
nothing, and strand the transfer in `sending` until the server's 5-minute
timeout. Receiving a file someone offered you cannot depend on which tab you
have open, so the engine sits at `AssistanceProvider` — mounted for the whole
room — and the panel is only a view of it. `room` is an optional prop:
without one (the 1:1 classroom, tests) the engine is inert and the rest of
assistance is unaffected.

## 3. The rules, and the test that proves each

`shiksha-teacher-dashboard`, `npx vitest run` — **38 new tests, all passing.**

| Rule | Proven by |
|---|---|
| A stream the server does not vouch for is **never read** | `never reads a stream the server does not vouch for` / `…whose transfer id names nothing` — the fake reader records whether anything ever iterated it; it did not |
| Every field of the header is checked against the server's record | `streamRefusal` table: unknown transfer, not sending, stream-id mismatch, addressed to someone else, wrong sender identity, digest mismatch, size mismatch, wrong topic, unknown version, over the cap |
| The sender identity is the one the server mints | `derives the sender identity the way the server mints it` — pinned to `group_session_token.py`'s `{user.id}_{session.id}` |
| **Zero file bytes before consent** | `sends a digest, never bytes…` asserts `room.state.streams` is empty after the offer; `opens the byte stream only after the server's start…` asserts it stays empty until the transfer is `accepted` and `startTransfer` has returned |
| Routing comes only from `start` | `takes every routing value from the server's start response` — stream id, topic, attributes and a **one-element** destination list |
| Writes are bounded, with backpressure | `writes in bounded chunks and closes the stream` — no write exceeds `CHUNK_BYTES`, each awaited |
| **Cancel at 99% stops production** | `stops producing once the transfer is no longer sending` — it gives up at the first poll (1 MiB), not at the end of the file |
| A digest mismatch never reaches Save | `refuses bytes that are not the bytes that were offered` → `failed: hash_mismatch`, no Blob |
| A sender who writes past the agreed size is cut off **mid-stream** | `stops a sender who writes past the agreed size` → refused on the chunk that crossed it |
| A short file is refused, not saved truncated | `refuses a short file rather than saving a truncated one` |
| Only the recipient's own verdict is posted, with its own digest | `verifies, posts the recipient's own receipt and holds the file for Save` |
| The memory cap is real | `refuses a file over the realtime cap before touching the network`; `refuses a third concurrent file and never reads it` (`RECEIVE_BUDGET_BYTES`, 2 × 10 MiB) and `frees the budget again once a receive finishes` |
| Binding discovery answers **one** asker, never the room | `answers one asker, privately…` (one-element `destinationIdentities`), `never answers data with no attributable sender`, `ignores an unsolicited binding id` |
| Discovery cannot be used as an amplifier, or to cache a bogus id | `answers a peer at most once a second…`, `refuses a binding id that is not the shape of one` |
| No readable handle outlives a Save | `revokes the object URL rather than leaving a readable handle open` |

Not simulated in unit tests, by construction: the 15 s idle timeout (a real
clock between real chunks) and LiveKit's own `destinationIdentities` routing —
RC-017's e2e already proves the bystander's participant receives nothing.

## 4. The UI's promises

* The recipient sees name, size, sender and any **warning** (the server's
  `{kind, detail}`) before Accept, and the words "not checked for viruses"
  next to it. No type is blocked — the owner's 2026-12-09 decision.
* **No inline preview, ever.** A verified file waits for an explicit **Save**
  or **Discard**; an HTML or SVG rendered inline would be script execution
  handed to whoever sent it. The name saved is the server's sanitised one, so
  what the recipient approved is what lands on their disk.
* **Not while control is on.** The panel says so against a transfer whose
  other party is in a live grant, rather than letting the user meet the
  server's 409 `control_active`. The server still cancels a running stream
  when control is approved between the two; the sender's `shouldContinue`
  poll stops production within ~1 MiB of that.
* A failure is named in words (`REASON_TEXT`), never shown as a machine code.
* A stream that fails `streamRefusal` is discarded **silently** — telling the
  user would hand an attacker a dialog to spam.

## 5. Results

```
shiksha-teacher-dashboard   npx vitest run
  baseline (origin/Dev):  Test Files 1 failed | 8 passed (9)   Tests 104 passed
  after RC-018:           Test Files 1 failed | 10 passed (11) Tests 142 passed
```

The one failing file is **pre-existing and not a failing test**:
`src/collaboration/inputTransport.test.js` is a `node --test` file (RC-015,
by design — "no test framework is added to this app for three files"), and
`vitest run` collects it and reports "No test suite found". Byte-identical to
`origin/Dev`; it fails the same way on the baseline checkout above.

```
npx vite build   shiksha-frontend            ✓ built in 9.42s   exit 0
                 shiksha-teacher-dashboard   ✓ built            exit 0
                 shiksha-student-dashboard   ✓ built            exit 0
```

`dist/assets/fileHash.worker-*.js` is emitted as its own chunk — Vite resolves
`new URL("./fileHash.worker.js", import.meta.url)` at build time, which is why
the worker is a sync entry in its own right.

**ESLint**, new files: clean (0 errors). `AssistanceProvider.jsx` gains exactly
one error against its baseline of four — a fourth
`react-refresh/only-export-components` for the new `useAssistanceOptional`
export, joining the three the file already had. Dev-only fast-refresh advice,
same category as what is already there.

**`node shared/sync.mjs --check`**: three files drift, all **pre-existing and
unrelated** — `shiksha-teacher-dashboard/src/contexts/AuthContext.jsx`,
`shiksha-frontend/src/components/BlogCard.css`,
`shiksha-teacher-dashboard/src/api/privateSessionService.js`. They were
drifting before this work and were deliberately not synced; every RC-018 file
was propagated with `--only=` so that drift is neither fixed nor widened here.

## 6. Not done here / limits

* **Not driven in a real browser.** Needs two signed-in people, a LiveKit
  room, both flags on, and `VITE_ASSISTANCE_ENABLED=true`. That is the next
  thing to do and it is where this kind of code has always found its bugs —
  RC-017's first real run found nine.
* **The 15 s idle timeout is untested against a real stall**, only wired.
* **Durable transfers (RC-019) are absent**: the picker refuses anything over
  10 MiB with the size in words rather than offering the durable path.
* **No resume.** A failed transfer is re-offered from scratch; `attempt` is
  carried in the stream attributes but nothing increments it client-side.
* **A second tab cannot finish the first tab's send.** The File lives in the
  tab that picked it; the panel says so instead of silently stalling.
* `FilesPanel` in the student app's **1:1 classroom** renders the panel too,
  and it returns null there — no provider, no transfers. Deliberate.

**Rollback:** revert these commits, or leave
`collaboration_transfers_enabled` off — with the flag off the panel renders
nothing at all, because `available` only becomes true on a successful snapshot
and every transfer route answers 404.

**Next integration task:** a real two-browser run of this code against the
real stack, then RC-019 (durable transfers).
