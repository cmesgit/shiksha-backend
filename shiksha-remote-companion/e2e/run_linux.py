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

    comp = Companion()
    await comp.start()

    # ── Pairing: the device asks, the browser confirms ───────────────────
    code = await comp.expect("PAIRING_CODE")
    check(bool(code), "companion produced a pairing code", code)

    # 🔴 T02: a stolen code is worthless without the device half, and a stolen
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

    await comp.expect("DONE")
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
