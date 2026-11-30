# Proposal: a server-verified recording/broadcast policy on `Grant`

**Status:** DRAFT for a named decision owner. A backend patch implementing sections 3.1, 3.3 (audit) and 3.4 (via lease re-check) exists on this branch (commit f224cb04, 18 tests, mutation-checked) and is **unreviewed**; the webhook-verified `off` of 3.2 is not implemented, and D1/D3/D5 are implemented as the recommendations in section 5 pending the owner's decision.
**Written:** 30 November 2026, from the companion side, by reading the spec pack and the
backend. It asks for decisions; it does not make them.
**Relates to:** OD-03 (resolved 11 Nov 2026), `api-contracts.md` § Control grants,
`frontend-ux-specification.md` (native prompt), `security-test-plan.md` T22.

## 1. The problem in one paragraph

OD-03 decided that remote assistance stays **disabled when a room is publicly broadcast or
when recording status cannot be determined**. The companion implements that: its consent
dialog refuses to open unless it is told recording is known. But the `Grant` object the
companion reads (`GET grants/{id}/`) carries **no recording or broadcast field**, so the
companion can only ever say "unknown". **Under the contract as written, every control request
is refused.** That is OD-03 working as decided, not a bug. It is also a product that cannot
be used. To make it usable *without* weakening OD-03, the server has to supply a signal that
is both present and trustworthy. OD-03 itself says the signal "has not been verified".

## 1a. Update, 30 Nov 2026: "no recording"

The product owner's input is that Shiksha does **not record** these sessions. If that holds,
decision D2 becomes much cheaper: `recording: "off"` can be a **server-side constant** for the
room kinds in scope (`group`, `instant`, `private`), gated on two conditions the server can
check without any webhook work:

1. `live_recording_enabled` is **False** (it is today by default), and
2. no egress is configured outside this codebase (an operations fact; see section 7).

The egress-webhook verification in 3.2 then becomes optional hardening, not a prerequisite.
Section 4's wording matters more, not less: "off" still cannot speak for other participants'
own screens. The companion side is built to this shape (`policy` is read when present;
absent or unrecognised stays *unknown* and the dialog still refuses), so the only blocker is
the server emitting the field.

## 2. What exists today (verified in this checkout)

| Fact | Where |
|---|---|
| A platform-wide admin flag `live_recording_enabled`, default **False**, help text "Master switch for session recording" | `global_settings/models.py:141`; exposed by `sessions_app/live_rules.py:46` as `features()["recording"]` |
| It says recording is *allowed on the platform*. It does **not** say a given room is being recorded now. | (the flag is global; no room is named) |
| No code in `livestream/` or `sessions_app/` starts, stops or tracks a recording (no egress calls found by grep) | `livestream/services`, `tasks.py`, `views.py`, `consumers.py`; `sessions_app/` |
| Recordings appear *after* a class as `SessionRecording` rows when a Bunny video lands | `courses/models_recordings.py` |
| A LiveKit webhook path exists (`livestream/tests_webhook_races.py`), but I did **not** read its handler and found no egress event handling | to verify |
| No field marks a room "publicly broadcast". The spec treats spectators as a separate case ("audience confers no rights") | `architecture-decisions.md` |

**Consequence:** the only honest per-room statement the backend can make today is "unknown".
A platform flag being off is evidence the *platform* is not recording; it is not proof,
because LiveKit Cloud egress can be started outside this codebase (a dashboard, a project-level
auto-egress setting).

## 3. Proposal

Add a small, server-derived, fail-closed object to `Grant`:

```json
"policy": {
  "recording": "off" | "on" | "unknown",
  "broadcast": true | false,
  "as_of": "2026-11-30T10:00:00Z"
}
```

### 3.1 Derivation (all rules fail closed)

| Field | Value | When |
|---|---|---|
| `recording` | `"on"` | an egress is known to be running for the room, **or** `live_recording_enabled` is true and the room kind records |
| | `"off"` | the master switch is off **and** the room's recording state was verified within the last N seconds (see 3.2) |
| | `"unknown"` | anything else: no verification, stale verification, webhook gap, unknown room kind |
| `broadcast` | `true` | the session kind is `live`, or any context with an audience beyond participants (decision D3) |
| | `false` | `group`, `instant`, `private` contexts with no spectators |

The companion treats `"unknown"`, `"on"` (D1) and `broadcast: true` as **refuse**.

### 3.2 Where "verified" comes from (the part that makes it trustworthy)

The master switch alone is not enough (section 2). Proposal: handle LiveKit
`egress_started` / `egress_ended` webhooks and keep a per-room `recording_active` flag plus
`recording_verified_at`. `"off"` is only reported while the flag is false **and**
`recording_verified_at` is recent (suggest ≤ 60 s, refreshed by the same webhook channel or a
periodic `ListEgress` check against the LiveKit API). If the check is stale or the webhook
channel is unhealthy, the answer is `"unknown"`. This is the verification OD-03 says nobody has
done; it is the main implementation cost of the proposal.

### 3.3 Make it tamper-evident and auditable

- Include the policy that was true **at approval** in the signed activation ticket
  (`pol` claim: `{recording, broadcast, as_of}`) and in the consent audit row, so there is a
  record of exactly what the owner was told.
- The companion reads `policy` from the authenticated, TLS `GET grants/{id}/` for the
  dialog. It does not trust the browser's copy.

### 3.4 If recording starts *during* a grant

A grant that started under `recording: "off"` must not silently continue once a recording
begins. Proposal: the server revokes the grant (reason `policy_changed`) when it learns an
egress started. The lease is re-read from the database every second, so the companion would see
authority end within the existing 3 s bound without a new channel. Needs a new revoke reason.

## 4. What the owner is told (needs the safeguarding owner, T22)

"`off`" can only mean **Shiksha is not recording this room**. It cannot mean nobody is
recording: any participant can capture their own screen. The dialog should not imply otherwise.
Suggested line, for review not approval:

> Shiksha is not recording this session. Other people on the call may still be able to
> record their own screens.

## 5. Decisions needed (each with a recommendation)

| # | Decision | Recommendation |
|---|---|---|
| D1 | If `recording` is `"on"`: refuse, or allow and disclose? OD-03 resolved only the *unknown* case; its reasoning (a recording outlives the grant) applies at least as strongly to "on". | **Refuse** for MVP. (The companion today would *allow and disclose* for a known `on`; I would tighten it to refuse.) |
| D2 | Source of truth for `off`: master switch only, or webhook-verified per-room state? | **Webhook-verified** (3.2). Master switch alone cannot back the word "off". |
| D3 | What counts as `broadcast`? | `kind == live` for MVP, consistent with "unknown contexts are disabled". |
| D4 | Recording starts mid-grant: revoke, or ignore? | **Revoke** (`policy_changed`). |
| D5 | Placement: `Grant.policy`, or on `SessionRef`? | `Grant.policy`: it is read at the moment of consent and needs the verification timestamp. |
| D6 | Wording of the owner-facing line in section 4. | Safeguarding owner decides. |

## 6. Work if accepted

**Backend:** egress webhook handling and per-room state; `policy` on the `Grant` serializer and
OpenAPI (`contracts/build_openapi.py`); `pol` claim in the activation ticket; revoke on
`egress_started`; tests for each fail-closed row of 3.1 including "webhook gap → unknown".

**Companion (small):** parse `policy` in `GrantView`; map it to `Context` (`recording`,
`broadcast`); refuse on `"on"` (D1); add `pol` to the ticket-claims check; copy per D6. The
refusal logic is already built and tested (`transport::request`, `core::consent`), so this is
wiring.

**Test plan additions (T22):** the dialog refuses for each of `unknown`, `on`, `broadcast`; a
grant approved under `off` ends when a recording starts.

## 7. Not verified / limits of this document

- I did not read the LiveKit webhook handler, so "no egress handling" is from grep, not from
  reading the code. Someone who knows it should confirm before D2 is decided.
- I do not know how recordings are produced in production (the `SessionRecording` rows imply
  an egress or upload pipeline outside this repository). Whoever runs that pipeline must say
  whether a room-level "recording now" fact is obtainable.
- Whether LiveKit Cloud project-level auto-egress is configured is an operations fact I could
  not see.
- The 60 s freshness window is a guess to be tuned against how often the check can run.
