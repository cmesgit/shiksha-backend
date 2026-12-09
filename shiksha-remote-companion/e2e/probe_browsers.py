"""Probe: the browser half of the Linux full-stack run, with no Windows code.

Logs both simulated browsers in for real, joins both to the real LiveKit dev
server under the identities the server checks, and creates real participant
bindings. Exits non-zero on the first failure.

    PYTHONPATH=$E2E E2E_BASE=http://127.0.0.1:8100 python probe_browsers.py
"""
import asyncio
import json
import os
import sys
import time

from livekit import api as lkapi, rtc

from lib import Browser, show

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.environ.get("E2E_WORK", os.path.join(HERE, "work"))
LK_URL = os.environ.get("E2E_LK_URL", "ws://127.0.0.1:7880")
LK_KEY, LK_SECRET = "devkey", "secret"

seed = json.load(open(os.path.join(WORK, "seed.json")))
t0 = time.time()
fails = []


def log(*a):
    print(f"[{time.time()-t0:6.1f}s]", *a, flush=True)


def check(ok, desc, extra=""):
    print(f"{'PASS' if ok else 'FAIL'}  {desc}{('  ' + str(extra)) if extra else ''}", flush=True)
    if not ok:
        fails.append(desc)


async def th(f, *a):
    return await asyncio.to_thread(f, *a)


def token(identity, room):
    g = lkapi.VideoGrants(room_join=True, room=room, can_publish=False,
                          can_subscribe=True, can_publish_data=True)
    return (lkapi.AccessToken(LK_KEY, LK_SECRET)
            .with_identity(identity).with_name(identity)
            .with_grants(g).to_jwt())


async def main():
    sess = seed["session"]
    room_name = sess["room_name"]
    ref = {"kind": sess["kind"], "id": sess["id"]}

    owner = Browser(seed["owner"]["email"], seed["password"], "owner")
    ctrl = Browser(seed["controller"]["email"], seed["password"], "controller")

    ob = await th(owner.login)
    cb_body = await th(ctrl.login)
    check(bool(ob) and "error" not in ob, "owner logged in")
    check(bool(cb_body) and "error" not in cb_body, "controller logged in")

    # CSRF is a separate round trip and a common source of 403s.
    check(bool(await th(owner.csrf)), "owner obtained a CSRF token")
    check(bool(await th(ctrl.csrf)), "controller obtained a CSRF token")

    rooms = {}

    async def join(name, user):
        ident = f"{user['id']}_{sess['id']}"
        r = rtc.Room()
        await r.connect(LK_URL, token(ident, room_name))
        rooms[name] = r
        return r.local_participant.sid

    o_sid = await join("owner", seed["owner"])
    c_sid = await join("controller", seed["controller"])
    check(bool(o_sid), "owner joined LiveKit", o_sid)
    check(bool(c_sid), "controller joined LiveKit", c_sid)

    # The server asks LiveKit whether this identity really holds this SID in
    # this room, so these cannot be invented.
    r_ob = await th(owner.post, "/bindings/", {"session": ref, "participant_sid": o_sid})
    r_cb = await th(ctrl.post, "/bindings/", {"session": ref, "participant_sid": c_sid})
    check(r_ob.status_code == 201, "owner binding created", show(r_ob))
    check(r_cb.status_code == 201, "controller binding created", show(r_cb))
    if r_ob.status_code != 201 or r_cb.status_code != 201:
        return

    ob_id = r_ob.json()["binding_id"]
    cb_id = r_cb.json()["binding_id"]

    # A binding that cannot be heartbeat is a binding that will lapse mid-grant.
    hb = await th(owner.post, f"/bindings/{ob_id}/heartbeat/", {"participant_sid": o_sid})
    check(hb.status_code in (200, 204), "owner binding heartbeat accepted", show(hb))

    # Note: The negative that makes the positives mean something: a SID the caller
    # does not actually hold must be refused, or the check above proves nothing.
    bad = await th(ctrl.post, "/bindings/", {"session": ref, "participant_sid": "PA_invented"})
    check(bad.status_code >= 400, "an invented participant_sid is refused", show(bad))

    snap = await th(owner.get, f"/snapshot/?binding_id={ob_id}")
    check(snap.status_code == 200, "owner can read the snapshot", show(snap))

    for r in rooms.values():
        await r.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
    print()
    if fails:
        print(f"FAILED: {len(fails)}")
        for f in fails:
            print("  -", f)
        sys.exit(1)
    print("ALL BROWSER-HALF CHECKS PASSED")
