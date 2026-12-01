"""End-to-end driver: simulated owner + controller browsers (real login, real LiveKit
participants) around the REAL companion app. Prints a PROMPT line before each native dialog."""
import asyncio
import ctypes
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from lib import Browser, show  # noqa: E402
from livekit import api as lkapi, rtc  # noqa: E402

WORK = os.environ.get("E2E_WORK", os.path.join(HERE, "work"))  # seed.json in, app.log out
APP = os.environ.get("E2E_APP", os.path.join(HERE, "..", "target", "debug", "shiksha-companion.exe"))
API_BASE = "http://127.0.0.1:8000/api/sessions/collaboration/v1"
TRUST = os.environ["E2E_TRUST_KEY"]  # from `manage.py print_control_public_key`
LK_URL, LK_KEY, LK_SECRET = "ws://127.0.0.1:7880", "devkey", "secret"
APPLOG = os.path.join(WORK, "app.log")
T_STATUS, T_INPUT, T_MOTION = "shiksha.rc.status.v1", "shiksha.rc.input.v1", "shiksha.rc.motion.v1"

seed = json.load(open(os.path.join(WORK, "seed.json")))
t0 = time.time()


def log(*a):
    print(f"[{time.time()-t0:6.1f}s]", *a, flush=True)


def prompt(msg):
    print(f"\n>>>>>> PROMPT: {msg}\n", flush=True)


def cursor():
    class PT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
    p = PT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


async def th(f, *a):
    return await asyncio.to_thread(f, *a)


def token(identity, room):
    g = lkapi.VideoGrants(room_join=True, room=room, can_publish=False, can_subscribe=True, can_publish_data=True)
    return lkapi.AccessToken(LK_KEY, LK_SECRET).with_identity(identity).with_name(identity).with_grants(g).to_jwt()


async def wait_until(desc, fn, secs):
    end = time.time() + secs
    while time.time() < end:
        v = await th(fn)
        if v:
            return v
        await asyncio.sleep(0.5)
    raise RuntimeError(f"timed out ({secs}s) waiting for: {desc}")


async def main():
    sess = seed["session"]
    room_name = sess["room_name"]
    owner = Browser(seed["owner"]["email"], seed["password"], "owner")
    ctrl = Browser(seed["controller"]["email"], seed["password"], "controller")
    await th(owner.login)
    await th(ctrl.login)
    log("both browsers logged in")

    rooms = {}
    status = {"ready": False, "nonces": [], "stopped": None, "errors": [], "packets": 0}

    async def join(name, user):
        ident = f"{user['id']}_{sess['id']}"
        r = rtc.Room()
        if name == "controller":
            @r.on("data_received")
            def on_data(pkt):
                if pkt.topic != T_STATUS:
                    return
                try:
                    v = json.loads(bytes(pkt.data))
                except Exception:
                    return
                status["packets"] += 1
                k = v.get("kind")
                if k == "ready":
                    status["ready"] = True
                elif k == "challenge":
                    status["nonces"].append(v["body"]["nonce"])
                    status["nonces"] = status["nonces"][-4:]
                elif k == "stopped":
                    status["stopped"] = v["body"].get("reason")
                elif k == "error":
                    status["errors"].append(v["body"].get("code"))
                log("STATUS", k, json.dumps(v.get("body"))[:120])
        await r.connect(LK_URL, token(ident, room_name))
        rooms[name] = r
        return r.local_participant.sid

    o_sid = await join("owner", seed["owner"])
    c_sid = await join("controller", seed["controller"])
    log("joined room", room_name, o_sid, c_sid)

    ref = {"kind": sess["kind"], "id": sess["id"]}
    ob = (await th(owner.post, "/bindings/", {"session": ref, "participant_sid": o_sid}))
    cb = (await th(ctrl.post, "/bindings/", {"session": ref, "participant_sid": c_sid}))
    log("owner binding", show(ob))
    log("controller binding", show(cb))
    ob_id, cb_id = ob.json()["binding_id"], cb.json()["binding_id"]

    async def beat():
        while True:
            for b, bid, sid in ((owner, ob_id, o_sid), (ctrl, cb_id, c_sid)):
                try:
                    r = await th(b.post, f"/bindings/{bid}/heartbeat/", {"participant_sid": sid})
                    if r.status_code >= 300:
                        log("binding heartbeat", b.name, show(r))
                except Exception as e:
                    log("binding heartbeat error", e)
            await asyncio.sleep(2)
    asyncio.create_task(beat())

    # ── pairing (skipped when this computer is already paired) ──
    open(APPLOG, "w").close()
    logf = open(APPLOG, "ab")

    def dev():
        r = owner.get("/devices/")
        d = r.json().get("devices") if r.status_code == 200 else None
        return d[0] if d else None
    d = await th(dev)
    if not d:
        prompt("PAIRING dialog will appear. Wait ~3 s, then click ALLOW.")
        p = subprocess.Popen([APP, "--api-base", API_BASE, "--dev-http", "--trust-key", TRUST, "--pair"],
                             stdout=logf, stderr=subprocess.STDOUT)

        def code():
            txt = open(APPLOG, "r", errors="ignore").read()
            m = re.search(r"\n\s+([A-Z0-9]{4,}-?[A-Z0-9]{2,})\s*\n", txt)
            return m.group(1) if m else None
        uc = await wait_until("pairing code in app log", code, 60)
        r = await th(owner.post, "/pairings/confirm/", {"user_code": uc})
        log("pairing confirm (browser)", show(r))
        d = await wait_until("device to appear (needs the native Allow click)", dev, 120)
        p.wait(timeout=30)
    device_id = d.get("id") or d.get("device_id")
    log("device paired", json.dumps(d)[:200])
    app = subprocess.Popen([APP, "--api-base", API_BASE, "--dev-http", "--trust-key", TRUST],
                           stdout=logf, stderr=subprocess.STDOUT)
    log("app running pid", app.pid)
    await asyncio.sleep(4)

    # ── share ──
    prompt("SHARE dialog (mentions the room) will appear shortly. Wait ~3 s, then click ALLOW.")
    r = await th(owner.post, "/host-bindings/", {"binding_id": ob_id, "device_id": device_id})
    log("host binding create", show(r))
    hb_id = r.json().get("host_binding_id") or r.json().get("id")

    def hb_ready():
        r = owner.get(f"/host-bindings/{hb_id}/")
        j = r.json() if r.status_code == 200 else {}
        j = j.get("host_binding", j)
        log("host binding state", j.get("state"), "" if r.status_code == 200 else show(r))
        return j if j.get("state") == "ready" else None
    hbv = await wait_until("host binding ready (needs the native Allow click)", hb_ready, 180)
    log("screen share READY", json.dumps(hbv)[:300])
    r = await th(owner.post, f"/host-bindings/{hb_id}/preferences/", {"allow_requests": True}, "PATCH")
    log("preferences PATCH", show(r))
    if r.status_code >= 300:
        r = await th(owner.post, f"/host-bindings/{hb_id}/preferences/", {"allow_requests": True}, "PUT")
        log("preferences PUT", show(r))

    # ── control ──
    caps = ["pointer.move"]
    r = await th(ctrl.post, "/grants/", {"controller_binding_id": cb_id, "host_binding_id": hb_id, "capabilities": caps})
    log("grant request", show(r))
    g = r.json()
    grant = g.get("grant", g)
    gid, ver = grant["id"] if "id" in grant else grant["grant_id"], grant["version"]
    prompt("CONTROL dialog will appear after the owner approves (next seconds). Wait ~3 s, then click ALLOW.")
    r = await th(owner.post, f"/grants/{gid}/decision/", {"allow": True, "capabilities": caps, "expected_version": ver})
    log("owner decision", show(r))

    def active():
        r = ctrl.get(f"/grants/{gid}/")
        j = r.json() if r.status_code == 200 else {}
        j = j.get("grant", j)
        log("grant state", j.get("state"), "epoch", j.get("epoch"))
        return j if j.get("state") in ("active", "ready") and j.get("epoch") else None
    gv = await wait_until("grant active (needs the native Allow click)", active, 180)
    epoch = gv["epoch"]
    log("GRANT ACTIVE epoch", epoch)
    await wait_until("ready status packet", lambda: status["ready"], 30)

    # ── move the real cursor ──
    cr = rooms["controller"]
    others = [p.identity for p in cr.remote_participants.values()]
    log("room participants", others)
    comp_ident = next((i for i in others if i.startswith("rcdev")), None)
    assert comp_ident, "the companion is not in the room"
    log("companion identity", comp_ident)
    seq = {"r": 0, "m": 0}
    sw = ctypes.windll.user32.GetSystemMetrics(0)
    sh = ctypes.windll.user32.GetSystemMetrics(1)
    log("screen", sw, sh)

    def env(kind, body, s):
        return json.dumps({"v": 1, "grant_id": gid, "epoch": epoch, "seq": s,
                           "challenge": status["nonces"][-1] if status["nonces"] else "",
                           "capture_generation": 1, "kind": kind, "body": body}).encode()

    async def send(kind, body, reliable):
        key = "r" if reliable else "m"
        seq[key] += 1
        await cr.local_participant.publish_data(env(kind, body, seq[key]), reliable=reliable,
                                                destination_identities=[comp_ident],
                                                topic=T_INPUT if reliable else T_MOTION)

    async def hb():
        while status["stopped"] is None:
            await send("heartbeat", {"keys": [], "buttons": [], "last_ack": 0}, True)
            await asyncio.sleep(0.4)
    hbtask = asyncio.create_task(hb())
    await asyncio.sleep(1.0)
    results = []
    for (u, v) in [(0.25, 0.25), (0.75, 0.5), (0.5, 0.75)]:
        for _ in range(5):
            await send("move", {"u": u, "v": v}, False)
            await asyncio.sleep(0.1)
        await asyncio.sleep(0.4)
        x, y = cursor()
        ex, ey = round(u * (sw - 1)), round(v * (sh - 1))
        ok = abs(x - ex) <= 2 and abs(y - ey) <= 2
        results.append(ok)
        log(f"MOVE u={u} v={v} expected≈({ex},{ey}) cursor=({x},{y}) {'PASS' if ok else 'FAIL'}")
    log("cursor verdict:", "ALL PASS" if all(results) else f"{results}")

    # ── stop 1: owner terminates ──
    prompt("Moves done. Now the OWNER stops the grant from the browser (no click needed).")
    cur = (await th(owner.get, f"/grants/{gid}/")).json()
    cur = cur.get("grant", cur)
    log("grant before terminate:", cur.get("state"), "version", cur.get("version"))
    r = await th(owner.post, f"/grants/{gid}/terminate/", {"reason": "user_stop", "expected_version": cur.get("version")})
    log("owner terminate", show(r))
    await asyncio.sleep(2)
    before = cursor()
    for _ in range(5):
        await send("move", {"u": 0.1, "v": 0.1}, False)
        await asyncio.sleep(0.1)
    await asyncio.sleep(0.4)
    log("after terminate: cursor", before, "->", cursor(), "(must NOT move to ~top-left)", "stopped:", status["stopped"])
    hbtask.cancel()
    log("DONE. App still running (pid %d); leave it for the manual chord test or press Ctrl+C elsewhere." % app.pid)
    await asyncio.sleep(3600)


asyncio.run(main())
