# Proposal: how the device learns it has been asked to share, and what to show the owner

**Status:** DRAFT for a named decision owner. Option A (heartbeat field) and H3 (`room_label`) are implemented as a backend patch on this branch (12 tests, mutation-checked) and are **unreviewed**; H1/H2/H4 are implemented as the recommendations in section 5 pending the owner's decision.
**Written:** 30 November 2026, from the companion side, while building the share flow.
**Companion to:** `grant-session-policy-proposal.md` (the recording/broadcast signal). This
is the second and third contract gap found; both block a first real share.

## 1. Gap 2: the device cannot discover a host binding

The flow in `companion-architecture.md` § Detection, host binding and local authority is:
the **owner's browser** creates a host binding for a paired device
(`POST host-bindings/` → `awaiting_local_share`), then "native UI independently verifies
room … and chooses display. Native confirms, then obtains a screen-only token".

But **nothing tells the device the binding exists.** Verified in this checkout:

- `device-heartbeat/` returns only `{server_time, minimum_version, disabled}`
  (`sessions_app/collaboration/device_views.py`).
- The host-binding routes are `POST host-bindings/`, `GET|DELETE host-bindings/{id}/`,
  `…/share/`, `…/ready/`, `…/heartbeat/`, `…/preferences/` (`sessions_app/urls.py`). Every
  device-side one needs the binding id; none lists bindings.
- `POST ws-ticket/` for a device requires a `host_binding_id` too, so the notification
  socket cannot be used to learn it either.

So a device that is online and paired has no way to learn that its owner pressed "Share
this computer". The companion works only if someone hands it the id out of band.

## 2. Gap 3: nothing tells the owner *what* they are sharing into

The native confirmation should show the room or meeting. The device-readable
`GET host-bindings/{id}/` returns `{id, state, owner, device, capture, allow_requests,
session:{kind,id}, reason, identity}` and the `share` reply returns
`{livekit_url, token, identity, join_expires_in}`. **Neither carries a room name or a
meeting title**, although the server record has `room_name`
(`host_bindings.py:171`). The companion can read the room out of the join token's own
`video.room` claim, but that is the server's claim presented back to us, not an independent
check, and it is a machine id, not something an owner can recognise.

## 3. Options for gap 2

| Option | How | Cost | Notes |
|---|---|---|---|
| **A. Heartbeat carries it** | `device-heartbeat/` reply gains `pending_host_binding: {id, session:{kind,id}, expires_at} \| null` | One field on an existing route | Latency ≤ the 10 s idle heartbeat. No new route, no new auth surface. The device is already authenticated and the reply is only its own bindings. |
| B. A list route | `GET host-bindings/?state=awaiting_local_share` as a device | One new device route | Cleaner semantics, extra poll or a trigger to call it. |
| C. Out of band | Browser shows a code or a `shiksha-companion://share?id=…` deep link | Browser and OS-handler work | Works offline from the server's view, but a link is a way for a web page to start a native action, which the design avoids. |

**Recommendation: A.** The device already heartbeats; reuse it. It must not widen what a
browser can do: it only *informs* the device. The device still needs the owner's physical
confirmation before anything is shared (`share` requires `local_confirm`).

## 4. Fix for gap 3 (small)

Add `room_label` (the meeting title, as the owner would recognise it) and the owner's
display name to the device-readable binding (`serialize(for_device=True)`) and to the
heartbeat's `pending_host_binding`. The companion then puts it in the confirmation dialog:
"Share your screen into **Maths, Year 9**?". Whether to show a *title* at all is a
safeguarding and privacy question (a title can itself be sensitive); the owner already sees
it in their own browser, so showing it on their own machine adds no disclosure.

## 5. Decisions needed

| # | Decision | Recommendation |
|---|---|---|
| H1 | Discovery mechanism: A, B or C | **A** |
| H2 | Expiry: how long may a pending binding wait for local confirmation? (The contract's readiness deadline is 30 s *after* sharing starts; this is the time before.) | Same order as the grant approval window, e.g. ≤ 60 s, shown to the owner |
| H3 | Add `room_label` + owner name to the device view | **Yes** |
| H4 | If two bindings are pending for one device | Newest only; the older is closed (the contract already says max 1 per device) |

## 6. Work if accepted

**Backend:** the heartbeat field (A) and the two device-view fields; tests that a device sees
only its own pending binding and nothing after it expires or closes.

**Companion (small, mostly built):** read `pending_host_binding` in the heartbeat reply,
start `app::share::start` on it, show `room_label` in the dialog. The share sequence
(`transport::share`, `app/src/share.rs`, capture) already exists.

## 7. Not verified

- Whether the browser side already shows the owner some "waiting for your computer" state
  that expects a specific device behaviour. I did not read the frontend.
- Whether a heartbeat latency of up to 10 s is acceptable for the "Share this computer"
  click. If not, B plus the notification socket, or a shorter heartbeat while a binding is
  pending, are the alternatives.
