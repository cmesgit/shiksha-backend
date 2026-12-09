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
"""
import asyncio
import json
import os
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

seed = json.load(open(os.path.join(WORK, "seed.json")))
t0 = time.time()
checks = []


def log(*a):
    print(f"[{time.time()-t0:6.1f}s]", *a, flush=True)


def check(ok, desc, extra=""):
    checks.append((bool(ok), desc))
    print(f"{'PASS' if ok else 'FAIL'}  {desc}{('  ' + str(extra)) if extra else ''}", flush=True)


async def th(f, *a):
    return await asyncio.to_thread(f, *a)


def token(identity, room):
    g = lkapi.VideoGrants(room_join=True, room=room, can_publish=False,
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

    async def start(self):
        env = dict(os.environ)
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
            self.lines.append(line)
            print(f"    companion | {line}", flush=True)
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


async def main():
    sess = seed["session"]
    room_name, ref = sess["room_name"], {"kind": sess["kind"], "id": sess["id"]}

    owner = Browser(seed["owner"]["email"], seed["password"], "owner")
    ctrl = Browser(seed["controller"]["email"], seed["password"], "controller")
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
    await o_room.connect(LK_URL, token(f"{seed['owner']['id']}_{sess['id']}", room_name))
    o_sid = o_room.local_participant.sid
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

    await c_room.connect(LK_URL, token(f"{seed['controller']['id']}_{sess['id']}", room_name))
    c_sid = c_room.local_participant.sid
    rcb = await th(ctrl.post, "/bindings/", {"session": ref, "participant_sid": c_sid})
    check(rcb.status_code == 201, "controller participant binding created", show(rcb))
    c_bid = rcb.json()["binding_id"]

    # Real browsers renew their bindings every 2 s (a binding lives 6 s). Without this the run
    # only works while it is short, and a longer one — a pause held for a resume — ends with
    # `binding_stale`, which looks like a product bug and is the harness going quiet.
    async def keep_bindings_alive():
        while True:
            for b, bid, sid in ((owner, o_bid, o_sid), (ctrl, c_bid, c_sid)):
                try:
                    await th(b.post, f"/bindings/{bid}/heartbeat/", {"participant_sid": sid})
                except Exception:
                    pass
            await asyncio.sleep(2)

    # Only the resume scenario is long enough to need it; the others behave exactly as before.
    keepalive_task = asyncio.create_task(
        keep_bindings_alive() if SCENARIO == "resume" else asyncio.sleep(0))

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

    ended = await comp.expect("ENDED", 60)
    _scn, before, after = ended.split()
    check(before == after,
          f"no input was injected after the '{SCENARIO}' ending",
          f"{before} -> {after}")

    beating["on"] = False
    beat_task.cancel()

    end = time.time() + 10
    while status["stopped"] is None and time.time() < end:
        await asyncio.sleep(0.2)
    check(status["stopped"] is not None,
          "controller was told the grant stopped, and why", status["stopped"])

    await comp.expect("DONE")
    keepalive_task.cancel()
    await c_room.disconnect()
    await o_room.disconnect()
    comp.stop()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as e:
        print(f"\nRUN ERROR: {e}", flush=True)
        checks.append((False, f"run completed without error ({e})"))
    bad = [d for ok, d in checks if not ok]
    print()
    if bad:
        print(f"FAILED: {len(bad)} of {len(checks)}")
        for d in bad:
            print("  -", d)
        sys.exit(1)
    print(f"ALL CHECKS PASSED ({len(checks)})")
