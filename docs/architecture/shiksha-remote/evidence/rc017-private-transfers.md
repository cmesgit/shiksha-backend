# RC-017 — private transfer consent service (2026-12-09)

**Verdict: done on Linux, and nothing in RC-017 needs Windows.** The service is
browser-to-browser by design; the companion is not involved. What the owner
asked for — "make sure it can interact with Windows too" — is covered as
*Windows browsers*: names are made safe for Windows before anyone approves
them (§4). The browser UI that drives these routes is RC-018.

Branch `docs/shiksha-remote-plan-on-dev`. Ships **OFF** behind the new
`GlobalSettings.collaboration_transfers_enabled` (needs
`collaboration_bindings_enabled` too).

## 1. Owner decisions taken during this task (2026-12-09)

These change the design pack and override it where they disagree:

| Design said | Owner decided | Where |
|---|---|---|
| "Broadcast audience cannot spam offers"; an eligibility rule per room | **Anyone bound to the room may send to anyone else bound to it.** No role rule, no course gate, no teacher-only rule (scheduled classes included), broadcast and possibly-recorded rooms not excluded. The recipient's Accept is the gate. | `transfers.offer` |
| Initial realtime **denylist** (exe/msi/bat/cmd/ps1/sh/app/dmg/apk, macro Office) | **No type is refused; risky types carry a `warning`** the recipient reads before accepting ("no file limit but warning"). | `transfers.warning_for` |
| — | Instant collaboration: **anyone admitted can request control**, "like Google Meet". Already the rule (OD-01) and already tested; scheduled classes keep teacher-initiated **control**. No code had an age limit. | unchanged |

**Kept, and why:** the **10 MiB** realtime cap. It is not policy: a realtime
file is held whole in the recipient's tab until it is verified and saved, so
no cap means an unbounded allocation in someone else's browser. Bigger files
are RC-019's durable path, refused 422 here until it exists. If "no file
limit" was meant as size, that is the answer to give.

## 2. What was built

| File | What |
|---|---|
| `sessions_app/collaboration/transfers.py` (new) | the state machine — every `FileTransfer` write |
| `sessions_app/collaboration/transfer_views.py` (new) | the six routes; parse, delegate, serialise |
| `sessions_app/urls.py` | `collaboration/v1/transfers/…` |
| `global_settings` + migration `0023` | `collaboration_transfers_enabled`, default **False** |
| `sessions_app/collaboration/views.py` | binding close/SID change also fails that binding's transfers; snapshot lists transfers in the full `Transfer` shape |
| `sessions_app/collaboration/grants.py` | approving **and** activating control cancels a running file stream between the same two people (after commit) |
| `sessions_app/tests_private_transfers.py` (new) | 60 tests over the real routes |
| `sessions_app/tests_collaboration_races.py` | +3 PostgreSQL 16 race tests |
| `shiksha-remote-companion/e2e/run_transfers.py` (new), `seed.py` | the real-stack round |

`FileTransfer` already existed (RC-002); **no model change**.

Routes (`api-contracts.md` §File transfer APIs), browser plane only, cookie +
CSRF + exact Origin + `Idempotency-Key` on every mutation:

```
POST transfers/                 sender   offer one file to one person   201 offered, 60 s to answer
GET  transfers/{id}/            either   read                           404 to everyone else
POST transfers/{id}/decision/   recipient accept|reject + version       accepted: 60 s to start
POST transfers/{id}/start/      sender   reserve slots; one use         {transfer,stream_id,topic,destination_identity,attributes}
POST transfers/{id}/receipt/    recipient verified|failed + size + sha  received only if both match
POST transfers/{id}/cancel/     either   idempotent; no version         stop wins
```

State machine: `offered → accepted → sending → received`, `offered →
rejected`, any non-terminal → `cancelled | expired | failed`. Terminal is
terminal. Deadlines (offer 60 s, start 60 s, send 5 min) are applied lazily
under the row lock and **committed before** the caller is told 410.

## 3. The rules, and the test that proves each

| Rule | Proven by |
|---|---|
| Sender and recipient come from **live bindings**, never the body | `someone_elses_binding_cannot_be_the_sender`, `same_account_in_another_context…`, mutation "sender binding not owned" killed |
| Recipient must be in **the same room** | `a_recipient_in_another_room_is_404` (404, indistinguishable from made-up), mutation killed |
| **No start before accept**; start is one-use | `start_before_acceptance_is_refused`, `a_rejected_offer_can_never_start`, `start_is_one_use`; PG race `same_transfer_started_twice…` |
| **Only the recipient** makes it `received`, and only with the exact size **and** SHA-256 | `the_sender_can_never_declare_success`, `a_wrong_size…`, `a_wrong_hash…`; e2e: altered bytes reported "verified" end `failed (hash_mismatch)` |
| **Cancelled stays cancelled**; a late receipt changes nothing | `a_cancelled_transfer_ignores_a_late_receipt`; PG race `cancel_racing_a_verified_receipt…`; e2e cancel at 2 MiB of 10 |
| **Stale SID / leaving** fails the attempt | `a_recipient_whose_connection_changed…`, `leaving_the_page_fails…`, `a_sid_change_heartbeat_fails…`; e2e §8 |
| **Caps**: 2 active per person (sending + receiving), 5 per room | `two_slots…`, `five_slots…`, `a_finished_transfer_frees…`; **PG race** `two_starts_against_ones_last_slot…` |
| **No file stream while control is live** between the two | `start_is_refused_while_control_is_approved`, `approving_control_cancels_a_running_stream`, `…other_people_is_left_alone`, `after_control_ends…` |
| **Zero file bytes** at the backend | no route accepts content (`unknown_fields`), model has no blob field; e2e: 3.5 KB of API traffic for 5.7 MB moved, file bytes absent from the database |
| 10 MiB cap, durable refused, malformed fields, rate limit 5/min, idempotent replay, flag off | `LimitsAndInputTests`; e2e 413, 429 |
| Audit never holds the file name | `the_audit_trail_never_holds_the_file_name` |
| Anyone may send to anyone | `NoRoleLimitsTests` (student→teacher and back, students in a scheduled class, a possibly-recorded broadcast room) |
| Warn, don't block | `WarningNotBlockTests`; e2e: `setup.exe` offered, warning `executable` |

## 4. Windows-safe names

The name is sanitised **before** the recipient sees it, so what they approve is
what their browser saves — a Windows browser would otherwise silently rewrite a
reserved or illegal name at save time:

* only the basename, splitting on **both** `/` and `\` (`..\..\Windows\System32\evil.dll` → `evil.dll`);
* reserved device names with any extension are prefixed (`CON` → `_CON`, `nul.tar.gz` → `_nul.tar.gz`, `LPT1.pdf` → `_LPT1.pdf`; `console.txt` untouched);
* `< > : " | ? *` → `_`; trailing dots and spaces removed;
* NUL, control, bidi and format characters removed (`invoice‮txt.exe` → `invoicetxt.exe` — the classic right-to-left override disguise);
* capped at 255 UTF-8 bytes **keeping the extension**, so the extension warned about is the real one;
* the warning is computed on the sanitised name, so `report.pdf.exe` warns as an executable.

## 5. Results

**Unit / route tests** (`config.settings_test`):

```
python manage.py test sessions_app.tests_private_transfers      Ran 60 tests  OK
```

**Mutation sweep** (22 mutants, run in the background, files checksum-verified
restored): **17 killed.** The 5 survivors are each still refused by a second,
independent guard, so the behaviour holds and the tests pin the behaviour:

* sender declares success / sender accepts / recipient starts — the
  binding-ownership check that follows refuses each (only the recipient owns
  the recipient's binding, and vice versa);
* "bidi kept" — U+202E is also category `Cf`, removed by the category rule;
* "late receipt revives" — mutated a transition the code never takes; the real
  version of that bug ("terminal check skipped in receipt") was killed.

**PostgreSQL 16 race harness** (`config.settings_test_pg`, PostgreSQL 16 local):

```
python manage.py test sessions_app.tests_collaboration_races     Ran 11 tests  OK   (8 existing + 3 new)
```

**The locks are what makes it pass, not timing:** with `start`'s room and user
row locks deleted (and a 0.3 s pause where they were), the slot-cap race test
fails — `AssertionError: 2 != 1`: both racing starts won and the sender had
three streams. Restored and re-verified afterwards.

**Real stack** (`run_transfers.py`: daphne + real LiveKit 1.13.11 with
webhooks + three simulated browsers in one room):

```
run_transfers.py   run 1: ALL CHECKS PASSED (27)   3 MiB received in 0.82 s
                   run 2: ALL CHECKS PASSED (27)   3 MiB received in 1.25 s
                   run 3: ALL CHECKS PASSED (27)   3 MiB received in 0.83 s
                   run 4: ALL CHECKS PASSED (27)
```

What the 27 checks cover, all against the real server and a real LiveKit room:
offer → snapshot shows it to the recipient with no warning; the sender cannot
start before acceptance (409 `not_accepted`); the bystander cannot read (404)
or accept (404); `start` names exactly the recipient's identity, the stream id
and topic; the sender cannot post a receipt (404); a 3 MiB file arrives, is
hashed by the recipient and recorded `received`; **the bystander's participant
receives no stream at all** (LiveKit's `destination_identities` honoured); the
sender sees `received` only after the receipt; altered bytes reported
"verified" end `failed (hash_mismatch)`; an unsolicited stream reusing a
finished transfer's id is discarded and the record is unchanged; a 10 MiB send
cancelled by the recipient at 2 MiB — the sender stops producing at 2 MiB, and
a later full, correct receipt is refused 409 with the row still `cancelled`;
10 MiB + 1 is 413; `setup.exe` is allowed with warning `executable`; the three
browsers' request bodies to Django total **3.5 KB for 5.7 MB of file**, and the
first file's random opening bytes appear nowhere in the database; a burst of
offers is cut off 429 and the next minute takes them again; the recipient
leaving fails their pending offer (`failed (disconnected)`). The name
`..\..\Desktop\CON.pdf. ` arrives as `_CON.pdf`.

The first run found a harness bug, not a product one: the Python SDK calls the
header field `size`, not `total_size`. The two transfers it left `sending`
then held both of the sender's slots, and the next `start` was refused `busy` —
the cap working on the real stack.

**Regressions** — `sessions_app livestream global_settings`: 872 tests, `FAILED (failures=5, errors=1, skipped=5)` — the same
5 + 1 legacy `sessions_app.tests` failures as before RC-017 (they fail
identically without these changes; see `evidence/group-e2e.md` §3); nothing new.

**RC-016 rounds re-run** (grants.py and the binding cascade changed):
`owner` 37/37, `ctrl_drop` 43/43, `crash` 34/34, `flag_off` 40/40.

## 6. Not done here / limits

* **The browser half is RC-018**: file picking and hashing in a worker, the
  bounded receive, Save, Blob URL revocation, the 15 s idle timeout (the
  server cannot see bytes, so idle is a client rule), and showing `warning`.
  `run_transfers.py`'s receiver is a stand-in that does what the design
  requires of one, to prove the server and LiveKit halves.
* **LiveKit cannot be told "only accepted streams".** A modified client with a
  publish-capable token can still push raw bytes at a participant; the
  receiver must discard anything not matching an accepted transfer (the e2e
  shows that discard) and the SFU still spends the bandwidth. The offer gate
  is consent, not a network firewall — as the design says.
* **No server-side malware scan** for realtime files, by design. The warning
  says so; a SHA-256 proves integrity, not safety.
* `transfer.changed` events are published after commit to both bindings and
  both principals; the e2e polls instead of opening the WebSocket (the socket
  itself is RC-006's, tested there).
* The 50 MiB pending-receive budget per browser is implied by the caps (2 ×
  10 MiB) and not separately enforced.
* Durable transfer (upload-parts, upload-complete, download) is RC-019.

**Rollback:** turn `collaboration_transfers_enabled` off (offers, accepts and
starts 404 at once; cancels and receipts still work so nothing is stranded).
Code rollback is these commits; migration `0023` only adds a defaulted boolean
and reverses cleanly.

**Next integration task:** RC-018 — the browser streams and the private-file
UI in `shiksha-frontend` (`Dev`), consuming exactly the `start` response above.
