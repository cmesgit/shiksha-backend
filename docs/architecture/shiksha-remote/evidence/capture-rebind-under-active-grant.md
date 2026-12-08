# The live capture can be swapped under an ACTIVE grant via `ready/`

Date: 1 December 2026. Found while reviewing `d0955a55` (activation ticket
bound to the live capture) on `docs/shiksha-remote-plan-on-dev`.

> ## ✅ FIXED — option 2, invalidate-and-pause, plus the lease-time check
>
> `mark_ready` now invalidates the share when the descriptor moves **and a
> grant on that binding is ACTIVE**, exactly as `heartbeat` already did, which
> terminates the dependent grants and sends the owner back to the consent they
> gave. `leases._assert_bindings_fresh` additionally compares the grant's
> `capture_generation`/`track_sid` against the live binding, so a lease cannot
> outlive the capture it was authorised against whichever route moved it.
>
> 🔴 **Scoped to ACTIVE, not "activated".** Including PAUSED broke
> `test_resuming_keeps_the_original_hard_expiry` — "a resume may follow a
> restarted capture" is the documented restart path, and resuming already
> requires a fresh activation against the current generation plus a
> `resume_intent` from the target's own browser. APPROVED is excluded for the
> same reason its `capture_generation` is null: the server learns it at
> activation. The dangerous case is a capture moving while input is actually
> flowing.
>
> Six tests added (`CaptureMovedUnderALiveGrantTests`,
> `CaptureMovedMidGrantTests`), including the two negative controls that make
> the rest mean something: re-declaring the SAME capture still works, and
> re-declaring before activation still works. `sessions_app`: 621 tests, 5
> failures, all the pre-existing legacy ones.
>
> The analysis below is kept as written, because the reasoning is what makes
> the scoping defensible.

## The claim

`d0955a55`'s binding is airtight **at activation**. A ticket cannot be replayed
against a different or later capture: generation mismatch → `capture_mismatch`
409, dead or lapsed share → `capture_lost` 409, store outage → 503, and every
activation mints a fresh epoch.

**It is not maintained afterwards.** Two routes can report a capture, and they
disagree about what a changed one means:

| Route | Capture change while a grant is ACTIVE |
|---|---|
| `host-bindings/{id}/heartbeat/` | refused `capture_changed`, grant → `failed` / `capture_lost` |
| `host-bindings/{id}/ready/` | **absorbed silently; leases keep minting** |

`host_bindings.py:340-346` lets `mark_ready` accept `STATE_READY` as an *input*
state and overwrite `track_sid` / `participant_sid` / `capture_generation` in
place, with none of the invalidation `heartbeat` does at `:398-407`.

Nothing re-checks it later. There are exactly two `capture_generation`
comparisons in the whole collaboration package:

```
grants.py:865          inside _capture_binding — activation only
host_bindings.py:401   inside heartbeat
```

`leases._assert_bindings_fresh` (`:459`) checks only `state == ready` plus
heartbeat freshness. It never compares the binding's capture against the
grant's.

This contradicts `host_bindings.py`'s own docstring at `:380-384`: *"track
replacement invalidates capture_generation and pauses then requires new locally
approved binding/grant."* That rule is enforced on one of the two routes.

## Reproduction

`sessions_app/tests_zz_capture_probe.py`, a throwaway subclass of `LeaseBase`
(whose `setUp` already leaves an ACTIVE grant on a READY binding at
generation 3). Run under `config.settings_test`. Deleted after capture; recreate
from this listing:

```python
class CaptureSwapProbe(LeaseBase):
    def test_probe(self):
        # The SAME capture change, reported through ready/ instead of heartbeat/.
        host_bindings.mark_ready(
            self.host_binding, device=self.device,
            participant_sid="PA_companion",
            track_sid="TR_OTHER_SCREEN", capture_generation=4,
            verify_sid=lambda *a: True)
        self._lease()          # does this still mint?

    def test_probe_control_via_heartbeat(self):
        host_bindings.heartbeat(
            self.host_binding, device=self.device,
            participant_sid="PA_companion",
            track_sid="TR_OTHER_SCREEN", capture_generation=4)
```

Output, both tests, one run:

```
BEFORE  grant: active gen 3 track TR_screen
AFTER   binding: ready gen 4 track TR_OTHER_SCREEN
LEASE MINTED: True | grant still: active gen 3 track TR_screen

HEARTBEAT REFUSED: capture_changed
GRANT AFTER HEARTBEAT: failed capture_lost
```

The grant goes on minting leases while its recorded `track_sid` and
`capture_generation` describe a capture that is no longer the one being shared.

## How bad it is, stated honestly

**This is an invariant failure and a loss of defence in depth, not a remote
controller bypass.** Only the paired device can call `ready/` — it is
device-authenticated, and the controller's browser cannot reach it. A correct
companion compares the ticket's track, display and identity against its own
capture and refuses on its own account; the Windows companion does.

What it does mean: the server will not stop a buggy, re-declaring or hostile
companion from keeping an ACTIVE grant alive across a capture change **the
owner never re-consented to**. The owner approved control of one display; the
screen that is actually being driven can become another one, and every
server-side gate still says yes. Given that local physical consent is the entire
safety property of this design, the server should not be the component that
forgets what was consented to.

## The tests do not cover this, and one of them endorses it

`tests_collaboration_capture_binding.py:43`
(`test_a_capture_that_restarted_since_the_request_is_the_one_in_the_ticket`) and
the `_restart_capture` helper at `tests_collaboration_grants.py:95` both
exercise `mark_ready` re-entry on a READY binding — correctly, because both do
it in the **pre-activation / paused** window, where re-declaring a capture is
the intended flow.

No test calls `mark_ready` while a grant is ACTIVE. So the suite proves the
benign case and is silent on the dangerous one, which is why this survived.

## The decision

Re-entry into `mark_ready` is legitimate before activation and while paused —
that is how a companion re-declares a capture after a restart. The question is
only what it should mean once a grant is ACTIVE on that binding.

1. **Reject.** `mark_ready` 409s with `invalid_state` when the binding has an
   active grant and the descriptor differs. Simplest, and matches `heartbeat`'s
   "a generation change is not something to absorb quietly". Risk: a companion
   that legitimately re-declares mid-grant (display topology change) now gets an
   error where it used to get silent success, so the companion must handle it.

2. **Invalidate and pause,** mirroring `heartbeat`: call `fail(...,
   reason="capture_changed")`, which terminates grants on the binding and makes
   the owner re-consent. Consistent with the documented rule, and the owner is
   returned to the gate they actually passed. Costs the share, not just the
   grant.

Either way, `_assert_bindings_fresh` should also compare `grant.capture_generation`
and `grant.track_sid` against the binding record, so a lease cannot outlive the
capture it was authorised against regardless of which route changed it. That is
the belt-and-braces half and is independent of the choice above.

Recommendation: **(2) plus the lease-time check** — it is the behaviour the
docstring already promises, and it fails in the direction of asking the owner
again.

## Related, same review

* `grants.py:556` passed a hardcoded `{"kind": "group"}` to the OD-03 gate while
  every other call site passes `grant.session_ref()`. **Fixed** in this branch:
  `policy.session_ref_for(session)` derives the ref from the instance and fails
  closed on an unrecognised type.
* `host_bindings.py:349` bounds-checked neither `track_sid` nor
  `participant_sid`, which land in `max_length=128` columns at activation. A
  200-character value was `200 OK` at `ready/` and an unhandled `DataError` 500
  at `activate/` on Postgres. **Fixed:** both are bounded by `MAX_SID` at
  `ready/`, with a regression test in
  `tests_host_binding_routes.py`.
* `device_views.py`'s heartbeat docstring claimed it "does not read, extend or
  refresh any grant". Since `76e7e78e` it can terminate grants via
  `pending_for_device` → `get()` → `fail()`. The direction is safe (terminate
  only, never extend). **Fixed:** docstring corrected to say so, and to say why
  that direction is the thing to preserve. No code change.
* `host_bindings.py:174` copies `GroupSession.topic` — set by the room's **host**,
  who need not be the device owner — into `room_label`, which `76e7e78e` now
  shows on the native consent prompt. Bounded to 120 chars and no cross-user
  exposure, but it is the only attacker-influenceable string on the one surface
  the whole design trusts. The companion should render it as quoted untrusted
  text.
