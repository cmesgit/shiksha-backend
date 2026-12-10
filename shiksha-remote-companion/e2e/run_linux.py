"""The Linux full-stack run: real backend, real LiveKit, no Windows code.

`LINUX-NEXT.md` §4. The companion is the `live_companion` example — the real
`transport` crate talking to the real Django server. The two browsers are
simulated here, exactly as in `run.py`: real login, cookies, CSRF, Origin and
idempotency keys, and real LiveKit participants whose SIDs the server verifies.

What it does NOT cover, deliberately: native consent dialogs, SendInput, and
anything else that only exists on Windows. Those are `run.py`'s job and need a
person. This run exists to exercise the *seam* between the live server and the
companion's protocol code, which is where real-token bugs have hidden before.

    PYTHONPATH=$E2E E2E_BASE=http://127.0.0.1:8100 python run_linux.py

RC-016 adds, all opt-in so the existing rounds are unchanged:

* `E2E_PAIR` — who owns the device and who asks: `teacher_student` (default:
  the host teacher controls a student), `student_teacher` (the reverse),
  `students` and `teachers`.
* Fault rounds, `E2E_SCENARIO=`: `flag_off` (the kill switch mid-grant),
  `ctrl_drop` (the controller's tab/network goes, then comes back with a new
  LiveKit SID), `api_outage` (the Django process frozen with SIGSTOP; needs
  `E2E_DAPHNE_PID`), `room_end` (the room's own deadline arrives mid-grant) and
  `crash` (the companion is SIGKILLed). Each needs `REPO` and the Django env from
  the README, because the harness flips state the way an admin or the clock would.
* `E2E_CPU_LOAD=N` — N busy processes for the whole run.
* `E2E_WEBHOOKS=1` — assert that LiveKit's webhooks reached the backend and that
  the companion changed nobody's attendance (needs livekit-server started with
  `e2e/livekit-webhook.yaml`, see `evidence/group-e2e.md`).
"""
import asyncio
import json
import os
import signal
import subprocess
import sys
import time

from livekit import api as lkapi, rtc

from lib import Browser, show

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.environ.get("E2E_WORK", os.path.join(HERE, "work"))
BIN = os.environ.get(
    "E2E_COMPANION",
    os.path.join(HERE, "..", "target", "debug", "examples", "live_companion"),
)
LK_URL = os.environ.get("E2E_LK_URL", "ws://127.0.0.1:7880")
LK_KEY, LK_SECRET = "devkey", "secret"
T_STATUS, T_INPUT, T_MOTION = ("shiksha.rc.status.v1",
                               "shiksha.rc.input.v1", "shiksha.rc.motion.v1")
SCENARIO = os.environ.get("E2E_SCENARIO", "owner")
FAULTS = ("flag_off", "ctrl_drop", "api_outage", "room_end", "crash")
# Every round renews both bindings every 2 s, as the real pages do. It used to be
# only `resume` and the fault rounds; the rest then depended on the first lease
# renewal landing within 3 s of the controller's binding being created, and failed
# with `binding_stale` when it did not (1 in 10 runs, 2026-12-09). Without it a
# fault round would also pass whether or not its fault did anything.
KEEPALIVE = True
PAIR = os.environ.get("E2E_PAIR", "teacher_student")
CPU_LOAD = int(os.environ.get("E2E_CPU_LOAD", "0") or 0)
WEBHOOKS = os.environ.get("E2E_WEBHOOKS") == "1"
DATA_TRACE = os.environ.get("E2E_DATA_TRACE") == "1"
# The lease is three seconds and renews every 0.8 s; the trace samples every 0.25 s.
# Authority must be gone within one lease plus one renewal interval plus a sample.
LEASE_BOUND_S = 3.0 + 0.8 + 0.5

seed = json.load(open(os.path.join(WORK, "seed.json")))
_PAIRS = {
    "teacher_student": ("owner", "controller"),   # host teacher controls a student
    "student_teacher": ("controller", "owner"),   # a student controls the host teacher
    "students": ("owner", "student2"),
    "teachers": ("controller", "teacher2"),
}
if PAIR not in _PAIRS:
    sys.exit(f"E2E_PAIR must be one of {sorted(_PAIRS)}")
OWNER, CTRL = (seed[k] for k in _PAIRS[PAIR])
t0 = time.time()
checks = []


def log(*a):
    print(f"[{time.time()-t0:6.1f}s]", *a, flush=True)


def check(ok, desc, extra=""):
    checks.append((bool(ok), desc))
    print(f"{'PASS' if ok else 'FAIL'}  {desc}{('  ' + str(extra)) if extra else ''}", flush=True)


async def th(f, *a):
    return await asyncio.to_thread(f, *a)


def django(code):
    """Run Django code against the run's database, as an admin or the clock would.

    🔴 Blocking (several seconds of `django.setup()`): always `await th(django, ...)`.
    Called directly it froze the event loop, the keepalive stopped, and the bindings
    went stale — which made `room_end` fail as `binding_stale` before its fault began.

    A subprocess on purpose: the server's cache is process-local, so only DB state
    can be changed from outside it — and the code under test must then discover the
    change itself, which is the point.
    """
    script = ("import os, sys\nsys.path.insert(0, os.environ['REPO'])\n"
              "import django\ndjango.setup()\n" + code)
    r = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                       env=dict(os.environ), timeout=120)
    if r.returncode:
        raise RuntimeError(f"django snippet failed: {r.stderr[-800:]}")
    return r.stdout.strip()


def set_control_flag(on):
    django("from global_settings.models import GlobalSettings as G\n"
           f"g = G.load(); g.collaboration_control_enabled = {bool(on)}; g.save()")


def token(identity, room):
    # `can_publish=True`, as the real classroom grants everyone
    # (`services/group_session_token.py`). It was `False`; changing it was tested as the
    # cause of the first-packet flake and RULED OUT (3 of 10 runs still failed), but it
    # is kept because the harness should hold the grant a real browser holds.
    g = lkapi.VideoGrants(room_join=True, room=room, can_publish=True,
                          can_subscribe=True, can_publish_data=True)
    return (lkapi.AccessToken(LK_KEY, LK_SECRET)
            .with_identity(identity).with_name(identity)
            .with_grants(g).to_jwt())


class Companion:
    """The Rust example, and the events it emits on stdout."""

    def __init__(self):
        self.p = None
        self.events = asyncio.Queue()
        self.lines = []
        self.state = None          # (injected, "open"|"closed"), from E2E_TRACE
        self.revokes = []          # "grant_id wire_reason" the companion sent the server
        self.refusals = []         # lease refusal codes, in order

    async def start(self):
        env = dict(os.environ)
        if SCENARIO in FAULTS:
            env["E2E_TRACE"] = "1"
        self.p = subprocess.Popen(
            [BIN], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1, env=env,
        )
        asyncio.create_task(self._pump())

    async def _pump(self):
        loop = asyncio.get_running_loop()
        while True:
            line = await loop.run_in_executor(None, self.p.stdout.readline)
            if not line:
                await self.events.put(("EOF", ""))
                return
            line = line.rstrip("\n")
            if line.startswith(">> STATE "):
                n, gate = line[9:].split()
                self.state = (int(n), gate)
                continue           # four a second: kept, not printed or queued
            self.lines.append(line)
            print(f"    companion | {line}", flush=True)
            if line.startswith(">> REVOKE_SENT "):
                self.revokes.append(line[15:])
                continue
            if line.startswith(">> REVOKE_FAILED "):
                self.revokes.append("FAILED " + line[17:])
                continue
            if line.startswith(">> LEASE_REFUSED "):
                self.refusals.append(line[17:])
                continue
            if line.startswith(">> "):
                parts = line[3:].split(" ", 1)
                await self.events.put((parts[0], parts[1] if len(parts) > 1 else ""))

    async def expect(self, kind, secs=90):
        """Wait for one named event, failing loudly on FATAL or EOF."""
        end = time.time() + secs
        while time.time() < end:
            try:
                k, v = await asyncio.wait_for(self.events.get(), timeout=end - time.time())
            except asyncio.TimeoutError:
                break
            if k == kind:
                return v
            if k in ("FATAL", "EOF"):
                raise RuntimeError(f"companion {k}: {v}")
        raise RuntimeError(f"timed out ({secs}s) waiting for companion event {kind}")

    def stop(self):
        if self.p and self.p.poll() is None:
            self.p.terminate()

    async def wait_gate(self, gate, secs):
        """Seconds until the traced gate reads `gate`, or None."""
        start = time.time()
        while time.time() - start < secs:
            if self.state and self.state[1] == gate:
                return time.time() - start
            await asyncio.sleep(0.05)
        return None


async def main():
    log(f"pair={PAIR}: owner={OWNER['email']} controller={CTRL['email']}  scenario={SCENARIO}")
    run_started = time.time()
    sess = seed["session"]
    room_name, ref = sess["room_name"], {"kind": sess["kind"], "id": sess["id"]}

    owner = Browser(OWNER["email"], seed["password"], "owner")
    ctrl = Browser(CTRL["email"], seed["password"], "controller")
    await th(owner.login)
    await th(ctrl.login)
    await th(owner.csrf)
    await th(ctrl.csrf)
    log("both browsers logged in")

    # Note: Every run pairs a NEW device, and an account may hold at most five
    # (device_limit_reached). Without this the harness works four times and
    # then fails with an error that looks like a pairing bug. Unlinking first
    # also makes the run idempotent, which matters more than tidiness: a
    # harness you cannot re-run is a harness nobody runs.
    existing = await th(owner.get, "/devices/")
    if existing.status_code == 200:
        for d in existing.json().get("devices", []):
            await th(owner.post, f"/devices/{d['id']}/", None, "DELETE")
        log(f"unlinked {len(existing.json().get('devices', []))} previously paired device(s)")

    comp = Companion()
    await comp.start()

    # ── Pairing: the device asks, the browser confirms ───────────────────
    code = await comp.expect("PAIRING_CODE")
    check(bool(code), "companion produced a pairing code", code)

    # Note: T02: a stolen code is worthless without the device half, and a stolen
    # browser session is worthless without the code. Confirming is the browser's
    # ONLY role in pairing — it cannot complete one.
    r = await th(owner.post, "/pairings/confirm/", {"user_code": code})
    check(r.status_code in (200, 204), "owner's browser confirmed the code", show(r))

    device_id = await comp.expect("PAIRED")
    check(bool(device_id), "device finalised pairing and holds a token", device_id)

    hb = await comp.expect("HEARTBEAT_OK")
    check(hb == "enabled", "device heartbeat accepted and the feature is enabled", hb)

    # ── The owner's browser asks that device to share ────────────────────
    o_room = rtc.Room()
    meeting = []          # ordinary, non-Astra data the owner received

    @o_room.on("data_received")
    def _owner_data(pkt):
        if not (pkt.topic or "").startswith("shiksha.rc."):
            try:
                meeting.append(json.loads(bytes(pkt.data)))
            except Exception:
                pass

    await o_room.connect(LK_URL, token(f"{OWNER['id']}_{sess['id']}", room_name))
    o_sid = o_room.local_participant.sid

    # The controller is in the class from the start, as in a real room — not joining
    # seconds before it asks for control. LiveKit forwards a newly joined participant's
    # data before it announces the participant, so a controller that joined ~3 s
    # before its first packet had them delivered to the companion with NO sender
    # (traced with E2E_DATA_TRACE=1): the core rightly ignored them and the next
    # packet looked like a sequence gap. That was RESUME-DESIGN.md's "first-packet
    # flake". See evidence/group-e2e.md.
    c_room = rtc.Room()
    status = {"ready": False, "nonces": [], "stopped": None, "errors": []}

    @c_room.on("data_received")
    def _on_data(pkt):
        if pkt.topic != T_STATUS:
            return
        try:
            v = json.loads(bytes(pkt.data))
        except Exception:
            return
        k = v.get("kind")
        if k == "ready":
            status["ready"] = True
        elif k == "challenge":
            status["nonces"] = (status["nonces"] + [v["body"]["nonce"]])[-4:]
        elif k == "stopped":
            status["stopped"] = v["body"].get("reason")
        elif k == "error":
            status["errors"].append(v["body"].get("code"))

    await c_room.connect(LK_URL, token(f"{CTRL['id']}_{sess['id']}", room_name))
    c_sid = c_room.local_participant.sid

    rb = await th(owner.post, "/bindings/", {"session": ref, "participant_sid": o_sid})
    check(rb.status_code == 201, "owner participant binding created", show(rb))
    o_bid = rb.json()["binding_id"]

    # The session is NOT passed: the server reads it off the browser binding,
    # so a browser cannot ask a device to share into a room it is not in.
    hb_req = await th(owner.post, "/host-bindings/", {
        "binding_id": o_bid, "device_id": device_id,
    })
    check(hb_req.status_code in (200, 201), "owner asked the device to share", show(hb_req))

    # The whole point of 76e7e78: there is no device socket, so this must
    # arrive on the 2s heartbeat reply or the device never learns of it.
    pending = await comp.expect("PENDING_SHARE")
    expected = hb_req.json().get("host_binding_id") if hb_req.status_code < 300 else None
    check(bool(pending), "device learned of the pending share from its heartbeat", pending)
    if expected:
        check(pending == expected,
              "the binding the device saw is the one the browser created",
              f"{pending} == {expected}")

    # ── Share: the device publishes, the server verifies against LiveKit ──
    ident = await comp.expect("SHARE_TOKEN")
    check(ident == f"rcdev_{pending}",
          "share token carries the identity derived from the binding", ident)

    track = await comp.expect("PUBLISHED")
    check(track.startswith("TR_"), "device published a real screen track", track)

    ready = await comp.expect("READY")
    check(ready == track,
          "server accepted ready after checking the SID against LiveKit", ready)

    # The owner's own view should now show the share as live, which is what the
    # browser UI renders. Reading it proves the state reached the browser plane.
    snap = await th(owner.get, f"/snapshot/?binding_id={o_bid}")
    # The browser plane reports `ready: true`, not the device plane's `state`
    # string — the two views of a host binding are deliberately not the same
    # shape, and `allow_requests` is still false until the owner enables it.
    hbs = snap.json().get("host_bindings", []) if snap.status_code == 200 else []
    mine = [h for h in hbs if h.get("host_binding_id") == pending]
    check(len(mine) == 1 and mine[0].get("ready") is True,
          "the owner's snapshot shows the share ready", show(snap))
    check(len(mine) == 1 and mine[0].get("allow_requests") is False,
          "assistance is still off until the owner enables it")

    # ── The grant: enable assistance, request, approve ───────────────────
    pref = await th(owner.post, f"/host-bindings/{pending}/preferences/",
                    {"allow_requests": True}, "PATCH")
    check(pref.status_code in (200, 204), "owner enabled assistance", show(pref))

    rcb = await th(ctrl.post, "/bindings/", {"session": ref, "participant_sid": c_sid})
    check(rcb.status_code == 201, "controller participant binding created", show(rcb))
    c_bid = rcb.json()["binding_id"]

    # Real browsers renew their bindings every 2 s (a binding lives 6 s). Without this the run
    # only works while it is short, and a longer one — a pause held for a resume — ends with
    # `binding_stale`, which looks like a product bug and is the harness going quiet.
    alive = {"ctrl": True}
    keepalive_said = {}

    async def keep_bindings_alive():
        while True:
            for b, bid, sid in ((owner, o_bid, o_sid), (ctrl, c_bid, c_sid)):
                if b is ctrl and not alive["ctrl"]:
                    continue           # the controller's tab is gone (ctrl_drop)
                try:
                    r = await th(b.post, f"/bindings/{bid}/heartbeat/", {"participant_sid": sid})
                    # Status and code only: the body carries a fresh request_id every time.
                    said = None
                    if r.status_code != 200:
                        try:
                            said = f"{r.status_code} {r.json().get('code')}"
                        except Exception:
                            said = str(r.status_code)
                except Exception as e:
                    said = f"transport: {e.__class__.__name__}"
                # Reported once per distinct answer. A keepalive that swallows its own
                # failures is how a fault round ends up measuring the wrong fault.
                if said and keepalive_said.get(b.name) != said:
                    keepalive_said[b.name] = said
                    log(f"keepalive: {b.name} binding heartbeat -> {said}")
            await asyncio.sleep(2)

    keepalive_task = asyncio.create_task(
        keep_bindings_alive() if KEEPALIVE else asyncio.sleep(0))

    req = await th(ctrl.post, "/grants/", {
        "controller_binding_id": c_bid, "host_binding_id": pending,
        "capabilities": ["pointer.move", "keyboard.text"],
    })
    check(req.status_code in (200, 201), "controller requested control", show(req))
    if req.status_code >= 300:
        return
    # The grant serializer uses `id`, not `grant_id` — unlike bindings, which
    # use `binding_id`/`host_binding_id`. The plane is not uniform here.
    gid = req.json()["id"]
    gver = req.json()["version"]

    if SCENARIO == "room_end":
        # The room's deadline, not the grant's own 10 minutes, must win: a grant may not
        # outlive its meeting (`grants._hard_expiry`). Pull the deadline to ~25 s from now,
        # which leaves time to activate and prove input first.
        await th(django, "from datetime import timedelta\nfrom django.utils import timezone\n"
               "from sessions_app.models import GroupSession as S\n"
               f"s = S.objects.get(id='{sess['id']}')\n"
               "s.room_started_at = timezone.now() + timedelta(seconds=25)"
               " - timedelta(minutes=s.duration_minutes)\n"
               "s.cap_ends_at = None\ns.save(update_fields=['room_started_at', 'cap_ends_at'])")
        room_deadline = time.time() + 25
        log("room deadline pulled in to ~25 s from now")

    # Note: Approving is the owner's, and only the owner's. The controller asking
    # does not reserve the device; approval is what does.
    dec = await th(owner.post, f"/grants/{gid}/decision/", {
        "allow": True, "capabilities": ["pointer.move"], "expected_version": gver,
    })
    check(dec.status_code in (200, 204), "owner approved the grant", show(dec))

    approved = await comp.expect("APPROVED_GRANT")
    check(approved == gid,
          "approval reached the device on its host-binding heartbeat", approved)

    consent = await comp.expect("CONSENT_READY")
    check(consent == gid, "ready_from accepted the grant (state, nonce, policy)", consent)

    activated = await comp.expect("ACTIVATED")
    check(activated == gid,
          "device activated with a real signed ticket and first lease", activated)

    # The owner's view should now show a live grant. This is what the real UI
    # renders as "someone is controlling this computer".
    snap2 = await th(owner.get, f"/snapshot/?binding_id={o_bid}")
    grants = snap2.json().get("grants", []) if snap2.status_code == 200 else []
    check(any(g.get("id") == gid for g in grants),
          "the owner's snapshot shows the live grant", show(snap2))

    await comp.expect("PUMP_RUNNING")

    # ── Input: real wire packets over the LiveKit data channel ───────────
    # The companion announces itself with a `ready` status packet and keeps
    # issuing `challenge` nonces; a packet must echo a live one or it is
    # refused. That is the freshness gate, and it is why we wait here.
    end = time.time() + 20
    while not status["ready"] and time.time() < end:
        await asyncio.sleep(0.2)
    check(status["ready"], "controller received `ready` from the companion")
    end = time.time() + 20
    while not status["nonces"] and time.time() < end:
        await asyncio.sleep(0.2)
    check(bool(status["nonces"]), "controller received a freshness challenge")

    gv = await th(ctrl.get, f"/grants/{gid}/")
    epoch = gv.json().get("epoch", "") if gv.status_code == 200 else ""
    check(bool(epoch), "controller can read the grant's epoch", show(gv))

    comp_ident = f"rcdev_{pending}"
    seq = {"r": 0, "m": 0}
    order = asyncio.Lock()

    async def send(kind, body, reliable):
        # One lock covers "take the next sequence number" and "publish", so
        # reliable packets leave in order — an out-of-order pair looks to the
        # core like a sequence gap and is refused.
        async with order:
            key = "r" if reliable else "m"
            seq[key] += 1
            env = json.dumps({
                "v": 1, "grant_id": gid, "epoch": epoch, "seq": seq[key],
                "challenge": status["nonces"][-1] if status["nonces"] else "",
                "capture_generation": 1, "kind": kind, "body": body,
            }).encode()
            await c_room.local_participant.publish_data(
                env, reliable=reliable, destination_identities=[comp_ident],
                topic=T_INPUT if reliable else T_MOTION)
            if DATA_TRACE and reliable:
                log(f"DATA_OUT reliable seq={seq[key]} kind={kind} from_sid={c_room.local_participant.sid}")

    beating = {"on": True}

    async def beat():
        while beating["on"] and status["stopped"] is None:
            await send("heartbeat", {"keys": [], "buttons": [], "last_ack": 0}, True)
            await asyncio.sleep(0.4)

    beat_task = asyncio.create_task(beat())
    await asyncio.sleep(0.8)
    for _ in range(5):
        await send("move", {"u": 0.25, "v": 0.25}, False)
        await asyncio.sleep(0.1)

    injected = await comp.expect("INJECTED", 30)
    check(int(injected) > 0, "the controller's packets reached the adapter", injected)

    renewed = await comp.expect("LEASE_RENEWED", 30)
    check(renewed == gid, "the lease renewed against the real server", renewed)

    # ── Pause, hold, resume (E2E_SCENARIO=resume) ────────────────────────
    # The owner pauses from the browser; the companion must HOLD it (no terminate), the owner
    # asks to resume, and the companion re-activates through /resume/ with a new epoch. Consent
    # is scripted on the Linux side; everything the server and transport check is real.
    if SCENARIO == "resume":
        old_epoch = epoch
        g0 = await th(owner.get, f"/grants/{gid}/")
        p = await th(owner.post, f"/grants/{gid}/pause/",
                     {"expected_version": g0.json()["version"], "reason": "user_pause"})
        check(p.status_code == 200 and p.json().get("state") == "paused",
              "owner paused the grant from the browser", show(p))

        held = (await comp.expect("PAUSE_HELD", 30)).split()
        check(held[0] == gid, "the companion HELD the pause instead of ending the grant", held)
        n_at_pause = int(held[1])

        end = time.time() + 10
        while status["stopped"] is None and time.time() < end:
            await asyncio.sleep(0.1)
        check(status["stopped"] == "owner_paused",
              "the controller was told the owner paused (not that control broke)", status["stopped"])

        g1 = await th(owner.get, f"/grants/{gid}/")
        check(g1.json().get("state") == "paused",
              "the server still holds the grant as paused (the companion sent no terminate)",
              g1.json().get("state"))

        # Input sent during the hold must go nowhere.
        await beat_task
        await send("move", {"u": 0.6, "v": 0.6}, False)
        await asyncio.sleep(0.5)

        ri = await th(owner.post, f"/grants/{gid}/resume-intent/",
                      {"expected_version": g1.json()["version"]})
        check(ri.status_code == 200 and ri.json().get("state") == "paused",
              "owner asked to resume (the grant stays paused: no browser-only resume)", show(ri))

        offered = await comp.expect("RESUME_OFFERED", 40)
        check(offered == gid, "the heartbeat told the device about the resume intent", offered)
        rr = await comp.expect("RESUME_READY", 20)
        check(rr == gid, "ready_from accepted the paused grant as a resume", rr)
        resumed = await comp.expect("RESUMED", 30)
        check(resumed == gid, "the device resumed through /resume/ with a fresh ticket and lease", resumed)

        # A new epoch: the old one must not work again.
        status.update(ready=False, nonces=[], stopped=None, errors=[])
        seq["r"] = seq["m"] = 0
        g2 = await th(ctrl.get, f"/grants/{gid}/")
        epoch = g2.json().get("epoch", "")
        check(g2.json().get("state") == "active" and epoch and epoch != old_epoch,
              "the grant is active again under a NEW epoch", f"{old_epoch[:8]} -> {epoch[:8]}")

        end = time.time() + 10
        while not status["nonces"] and time.time() < end:
            await asyncio.sleep(0.05)
        check(bool(status["nonces"]), "controller received a fresh challenge after the resume")
        beat_task = asyncio.create_task(beat())
        for _ in range(5):
            await send("move", {"u": 0.75, "v": 0.75}, False)
            await asyncio.sleep(0.1)

        after = int(await comp.expect("INJECTED_AFTER_RESUME", 30))
        check(after > n_at_pause, "input flows again after the resume", f"{n_at_pause} -> {after}")

    # ── Fault rounds (RC-016) ────────────────────────────────────────────
    # Input keeps flowing through every fault, so "the gate closed" can only mean the
    # companion refused it, never that the controller happened to stop sending.
    moving = {"on": True}

    async def keep_moving():
        i = 0
        while moving["on"]:
            i += 1
            try:
                await send("move", {"u": 0.3 + (i % 10) / 50, "v": 0.4}, False)
            except Exception:
                pass
            await asyncio.sleep(0.1)

    mover = asyncio.create_task(keep_moving()) if SCENARIO in FAULTS else None
    if SCENARIO in FAULTS:
        end = time.time() + 5
        while (comp.state is None or comp.state[1] != "open") and time.time() < end:
            await asyncio.sleep(0.05)
        check(comp.state and comp.state[1] == "open", "trace: the gate is open before the fault",
              comp.state)
    # A fault round's timing checks mean nothing if the gate was already shut (the
    # first-packet flake does that): they would "pass" in zero seconds.
    pre_open = bool(comp.state and comp.state[1] == "open")

    if SCENARIO == "flag_off":
        await th(set_control_flag, False)
        try:
            took = await comp.wait_gate("closed", 15)
            check(pre_open and took is not None and took <= LEASE_BOUND_S,
                  f"kill switch: authority ended within {LEASE_BOUND_S}s", took)
            check("not_found" in comp.refusals,
                  "the lease was refused as the switch says (a disabled plane is absent: 404)",
                  comp.refusals)
            r = await th(ctrl.post, "/grants/", {
                "controller_binding_id": c_bid, "host_binding_id": pending,
                "capabilities": ["pointer.move"]})
            check(r.status_code == 404, "no new request can be made while it is off", show(r))
        finally:
            await th(set_control_flag, True)

    elif SCENARIO == "api_outage":
        pid = int(os.environ["E2E_DAPHNE_PID"])
        os.kill(pid, signal.SIGSTOP)
        try:
            took = await comp.wait_gate("closed", 15)
            check(pre_open and took is not None and took <= LEASE_BOUND_S,
                  f"API frozen: authority ended within {LEASE_BOUND_S}s with no server help",
                  took)
            n = comp.state[0] if comp.state else -1
            await asyncio.sleep(3)
            check(comp.state and comp.state[0] == n and comp.state[1] == "closed",
                  "nothing was injected while the API stayed down, though input kept arriving",
                  f"{n} -> {comp.state}")
        finally:
            os.kill(pid, signal.SIGCONT)
        await asyncio.sleep(4)
        check(comp.state and comp.state[1] == "closed",
              "the API coming back does not revive the grant on its own", comp.state)

    elif SCENARIO == "room_end":
        took = await comp.wait_gate("closed", max(5, room_deadline - time.time() + 10))
        late = time.time() - room_deadline
        check(pre_open and took is not None and -1.0 <= late <= LEASE_BOUND_S,
              "the grant ended with the room's deadline, not its own 10 minutes",
              f"{late:+.1f}s from the deadline")
        # Two correct ways to end here, depending on which side of the deadline the
        # last lease renewal fell: the server refuses the lease as `expired`, or the
        # companion's own copy of the ticket deadline (the server signs the room
        # deadline into it) closes the gate first and stops `activation_expired`.
        # The sweep of 2026-12-09 saw the second (-0.3 s); the earlier run the first.
        end = time.time() + 5
        while status["stopped"] is None and time.time() < end:
            await asyncio.sleep(0.2)
        check("expired" in comp.refusals or status["stopped"] == "activation_expired",
              "the room deadline ended it (lease refused `expired`, or the ticket's own deadline)",
              (comp.refusals, status["stopped"]))
        # Put the room's clock back, or the NEXT round's grant is born expired (410 at
        # activation) — which is how this was found.
        await th(django, "from django.utils import timezone\n"
                 "from sessions_app.models import GroupSession as S\n"
                 f"S.objects.filter(id='{sess['id']}').update(room_started_at=timezone.now())")

    elif SCENARIO == "ctrl_drop":
        # The controller's tab closes or its network drops: no more binding heartbeats,
        # no more input heartbeats, and it leaves the LiveKit room.
        alive["ctrl"] = False
        moving["on"] = False
        beating["on"] = False
        beat_task.cancel()
        await c_room.disconnect()
        took = await comp.wait_gate("closed", 15)
        check(pre_open and took is not None and took <= LEASE_BOUND_S,
              f"controller gone: authority ended within {LEASE_BOUND_S}s", took)

    elif SCENARIO == "crash":
        moving["on"] = False
        comp.p.kill()
        comp.p.wait()
        log("companion SIGKILLed mid-grant")

    if mover:
        moving["on"] = False
        await asyncio.sleep(0.2)
        mover.cancel()

    # ── The ending ───────────────────────────────────────────────────────
    if SCENARIO in ("owner", "resume"):
        gv2 = await th(owner.get, f"/grants/{gid}/")
        ver = gv2.json()["version"]
        t = await th(owner.post, f"/grants/{gid}/terminate/",
                     {"reason": "user_stop", "expected_version": ver})
        check(t.status_code in (200, 204), "owner terminated the grant", show(t))
    elif SCENARIO == "silent":
        beating["on"] = False          # stop heartbeating; the deadline ends it
        check(True, "controller went silent")
    # "chord": the companion presses its own Stop; nothing to do here.

    if SCENARIO != "crash":
        ended = await comp.expect("ENDED", 60)
        _scn, before, after = ended.split()
        check(before == after,
              f"no input was injected after the '{SCENARIO}' ending",
              f"{before} -> {after}")
        # 🔴 Every round used to pass even when the grant had already died of a
        # protocol error — the ending checks only ask "did input stop", and a grant
        # killed early has stopped. Found when 2 runs that logged a sequence gap still
        # exited 0. The ending under test must be the one that ended it.
        broke = [l.strip() for l in comp.lines
                 if "sequence gap" in l or "protocol_error" in l]
        check(not broke, "the grant was not ended by a protocol error first", broke[:2])

        beating["on"] = False
        beat_task.cancel()

        if SCENARIO != "ctrl_drop":    # a controller that left cannot be told anything
            end = time.time() + 10
            while status["stopped"] is None and time.time() < end:
                await asyncio.sleep(0.2)
            check(status["stopped"] is not None,
                  "controller was told the grant stopped, and why", status["stopped"])

        await comp.expect("DONE")
    else:
        beating["on"] = False
        beat_task.cancel()

    # ── What the server recorded ─────────────────────────────────────────
    # The owner's page renders the server's view, so an ending that never reaches
    # the server leaves "someone is controlling this computer" on screen.
    gstate, greason = None, None
    t_ending = time.time()
    end = time.time() + (40 if SCENARIO == "crash" else 15)
    while time.time() < end:
        g = await th(owner.get, f"/grants/{gid}/")
        if g.status_code == 200:
            gstate, greason = g.json().get("state"), g.json().get("reason")
            if gstate != "active":
                break
        await asyncio.sleep(1)
    check(gstate not in (None, "active"),
          "the server no longer holds the grant as active",
          f"{gstate} ({greason}), seen {time.time() - t_ending:.1f}s after the ending")
    if SCENARIO in FAULTS and SCENARIO != "crash":
        log(f"companion revokes sent: {comp.revokes or 'none'}; lease refusals: {comp.refusals}")

    # ── Coming back needs a fresh request ────────────────────────────────
    if SCENARIO == "ctrl_drop":
        c_room = rtc.Room()
        await c_room.connect(LK_URL, token(f"{CTRL['id']}_{sess['id']}", room_name))
        new_sid = c_room.local_participant.sid
        check(new_sid != c_sid, "the reconnected tab has a new LiveKit SID", f"{c_sid} -> {new_sid}")
        hb = await th(ctrl.post, f"/bindings/{c_bid}/heartbeat/", {"participant_sid": new_sid})
        check(hb.status_code >= 400, "the old binding refuses the new SID", show(hb))
        old = await th(ctrl.post, "/grants/", {
            "controller_binding_id": c_bid, "host_binding_id": pending,
            "capabilities": ["pointer.move"]})
        check(old.status_code >= 400, "the old binding cannot ask again", show(old))
        rb2 = await th(ctrl.post, "/bindings/", {"session": ref, "participant_sid": new_sid})
        check(rb2.status_code == 201, "the reconnected tab binds afresh", show(rb2))
        if rb2.status_code == 201:
            again = await th(ctrl.post, "/grants/", {
                "controller_binding_id": rb2.json()["binding_id"], "host_binding_id": pending,
                "capabilities": ["pointer.move"]})
            st = again.json().get("state") if again.status_code < 300 else None
            check(again.status_code >= 400 or st == "requested",
                  "a fresh request is only a REQUEST: nothing comes back without the owner",
                  show(again))
            if st == "requested":
                d = await th(owner.post, f"/grants/{again.json()['id']}/decision/",
                             {"allow": False, "capabilities": [],
                              "expected_version": again.json()["version"]})
                check(d.status_code in (200, 204), "the owner can still decline it", show(d))

    # ── The meeting carries on ───────────────────────────────────────────
    # The classroom's own data protocol (raise-hand and friends ride `publishData`
    # with no Astra topic) must still work after the grant ends, whatever ended it.
    before_n = len(meeting)
    await c_room.local_participant.publish_data(
        json.dumps({"type": "raise-hand", "from": "e2e"}).encode(), reliable=True)
    end = time.time() + 10
    while len(meeting) == before_n and time.time() < end:
        await asyncio.sleep(0.1)
    check(len(meeting) > before_n and meeting[-1].get("type") == "raise-hand",
          "the meeting still carries the classroom's own messages afterwards")
    check(o_room.connection_state == rtc.ConnectionState.CONN_CONNECTED
          and c_room.connection_state == rtc.ConnectionState.CONN_CONNECTED,
          "both people are still in the room")

    keepalive_task.cancel()
    comp.stop()

    # ── The companion is not an attendee ─────────────────────────────────
    if WEBHOOKS:
        await asyncio.sleep(4)       # let LiveKit report the companion's departure
        out = json.loads(await th(django,
            "import json\nfrom datetime import datetime, timezone as tz\n"
            "from livestream.models import LiveKitWebhookEvent as E\n"
            "from sessions_app.models import GroupSessionAttendanceInterval as I\n"
            f"since = datetime.fromtimestamp({run_started}, tz=tz.utc)\n"
            "evs = [e for e in E.objects.filter(received_at__gte=since)]\n"
            "def ident(e):\n"
            "    return ((e.payload or {}).get('participant') or {}).get('identity', '')\n"
            "comp = [e for e in evs if ident(e).startswith('rcdev_')]\n"
            f"iv = I.objects.filter(session_id='{sess['id']}', joined_at__gte=since)\n"
            "print(json.dumps({'events': len(evs),"
            " 'companion': [[e.event_type, e.processed, e.error] for e in comp],"
            " 'interval_users': sorted({str(i.user_id) for i in iv}),"
            f" 'owner_intervals': iv.filter(user_id='{OWNER['id']}').count()}}))"))
        log(f"webhooks: {out}")
        kinds = {k for k, _, _ in out["companion"]}
        check("participant_joined" in kinds,
              "LiveKit told the backend the companion joined (the check below is not vacuous)",
              out["companion"])
        check(all(not err for _, _, err in out["companion"]),
              "the companion's webhooks were handled without error", out["companion"])
        check(set(out["interval_users"]) <= {OWNER["id"], CTRL["id"]},
              "attendance holds only the two people, not the companion", out["interval_users"])
        check(out["owner_intervals"] == 1,
              "the owner's own attendance was not reopened or closed by their companion",
              out["owner_intervals"])

    await c_room.disconnect()
    await o_room.disconnect()


if __name__ == "__main__":
    # Our own busy processes only, so tearing them down can never hit anything else.
    load = [subprocess.Popen([sys.executable, "-c", "while True: pass"]) for _ in range(CPU_LOAD)]
    if load:
        print(f"CPU load: {len(load)} busy process(es)", flush=True)
    try:
        asyncio.run(main())
    except Exception as e:
        print(f"\nRUN ERROR: {e}", flush=True)
        checks.append((False, f"run completed without error ({e})"))
    finally:
        for p in load:
            p.kill()
    bad = [d for ok, d in checks if not ok]
    print()
    if bad:
        print(f"FAILED: {len(bad)} of {len(checks)}")
        for d in bad:
            print("  -", d)
        sys.exit(1)
    print(f"ALL CHECKS PASSED ({len(checks)})")
