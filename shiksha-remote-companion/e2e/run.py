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
# The app's API base. `api_outage` points it at relay.py (E2E_APP_BASE); the backend's
# COLLABORATION_CANONICAL_URL must then name the relay too, since it is the DPoP `htu`.
API_BASE = os.environ.get("E2E_APP_BASE", os.environ.get("E2E_BASE", "http://127.0.0.1:8000")) + "/api/sessions/collaboration/v1"
TRUST = os.environ["E2E_TRUST_KEY"]
CUT = os.environ.get("E2E_RELAY_CUT", os.path.join(WORK, "relay.cut"))  # relay.py's cut file
API_CUT = os.environ.get("E2E_API_CUT", os.path.join(WORK, "api.cut"))  # the API relay's cut file  # from `manage.py print_control_public_key`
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


# -- WINDOWS_TODO 1.4: an administrator window in front ----------------------------------
ADMIN_TITLE = os.environ.get("E2E_ADMIN_TITLE", "Administrator:")


def find_window(part):
    """The first visible top-level window whose title contains `part`."""
    u = ctypes.windll.user32
    found = []
    proto = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def cb(h, _):
        if u.IsWindowVisible(h):
            buf = ctypes.create_unicode_buffer(512)
            u.GetWindowTextW(h, buf, 512)
            if part in buf.value:
                found.append((h, buf.value))
                return False
        return True
    u.EnumWindows(proto(cb), 0)
    return found[0] if found else (None, None)


def bring_to_front(h):
    """SetForegroundWindow, with the usual Alt tap so Windows lets a background process do it.
    The tap is injected (not physical), so the companion does not read it as the owner."""
    u = ctypes.windll.user32
    u.keybd_event(0x12, 0, 0, 0)
    u.SetForegroundWindow(h)
    u.keybd_event(0x12, 0, 2, 0)
    time.sleep(0.3)
    if u.GetForegroundWindow() != h:
        # Windows refuses a background process the foreground now and then; minimising and
        # restoring the window is honoured where SetForegroundWindow is not.
        u.ShowWindow(h, 6)  # SW_MINIMIZE
        time.sleep(0.2)
        u.ShowWindow(h, 9)  # SW_RESTORE
        time.sleep(0.4)
    return u.GetForegroundWindow() == h


def screenshot(path):
    script = (
        "Add-Type -AssemblyName System.Windows.Forms,System.Drawing;"
        "Add-Type -TypeDefinition 'using System;using System.Runtime.InteropServices;"
        "public class D{[DllImport(\"user32.dll\")]public static extern bool SetProcessDPIAware();}';"
        "[D]::SetProcessDPIAware()|Out-Null;"
        "$b=[System.Windows.Forms.SystemInformation]::VirtualScreen;"
        "$bmp=New-Object System.Drawing.Bitmap $b.Width,$b.Height;"
        "$g=[System.Drawing.Graphics]::FromImage($bmp);$g.CopyFromScreen($b.Left,$b.Top,0,0,$bmp.Size);"
        f"$bmp.Save('{path}')"
    )
    subprocess.run(["powershell", "-NoProfile", "-Command", script], timeout=30)


# -- WINDOWS_TODO 1.7: what a class-length share costs ------------------------------------
class _FT(ctypes.Structure):
    _fields_ = [("lo", ctypes.c_uint32), ("hi", ctypes.c_uint32)]


class _PMC(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_uint32), ("PageFaultCount", ctypes.c_uint32),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
                ("PrivateUsage", ctypes.c_size_t)]


def proc_sample(pid):
    """(cpu seconds, working set MB, private MB, handles) for a process, or None if gone."""
    k = ctypes.windll.kernel32
    k.OpenProcess.restype = ctypes.c_void_p
    h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        c, e, kt, ut = _FT(), _FT(), _FT(), _FT()
        if not k.GetProcessTimes(ctypes.c_void_p(h), ctypes.byref(c), ctypes.byref(e), ctypes.byref(kt), ctypes.byref(ut)):
            return None
        cpu = (((kt.hi << 32) | kt.lo) + ((ut.hi << 32) | ut.lo)) / 1e7
        pmc = _PMC()
        pmc.cb = ctypes.sizeof(_PMC)
        ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.c_void_p(h), ctypes.byref(pmc), pmc.cb)
        handles = ctypes.c_uint32(0)
        k.GetProcessHandleCount(ctypes.c_void_p(h), ctypes.byref(handles))
        return cpu, pmc.WorkingSetSize / 2**20, pmc.PrivateUsage / 2**20, handles.value
    finally:
        k.CloseHandle(ctypes.c_void_p(h))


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
    APPS.append(app)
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

    # ── control: one scenario per way a grant can end ──
    caps = ["pointer.move"]
    cr = rooms["controller"]
    sw = ctypes.windll.user32.GetSystemMetrics(0)
    sh = ctypes.windll.user32.GetSystemMetrics(1)
    log("screen", sw, sh)
    verdicts = {}

    def share_state():
        r = owner.get(f"/host-bindings/{hb_id}/")
        j = r.json() if r.status_code == 200 else {}
        return j.get("host_binding", j).get("state")

    async def scenario(how):
        """how: owner (browser terminates), silent (controller stops heartbeating),
        chord (a person presses the Stop chord)."""
        status.update(ready=False, nonces=[], stopped=None, errors=[], packets=0)
        gcaps = caps + ["keyboard.physical"] if how in ("keys", "refusals", "held", "admin") else caps
        r = await th(ctrl.post, "/grants/", {"controller_binding_id": cb_id, "host_binding_id": hb_id, "capabilities": gcaps})
        log(f"[{how}] grant request", show(r))
        g = r.json()
        grant = g.get("grant", g)
        gid, ver = grant.get("id") or grant.get("grant_id"), grant["version"]
        if how == "admin":
            prompt("[admin] FIRST click inside the Administrator PowerShell window (on its text, nowhere else). "
                   "Then the CONTROL dialog appears: wait ~3 s, click ALLOW, then HANDS OFF.")
            await asyncio.sleep(15)  # time to read the prompt and click the admin window
        else:
            prompt(f"[{how}] CONTROL dialog will appear in a few seconds. Wait ~3 s, then click ALLOW, then HANDS OFF the mouse.")
        r = await th(owner.post, f"/grants/{gid}/decision/", {"allow": True, "capabilities": gcaps, "expected_version": ver})
        log(f"[{how}] owner decision", show(r))

        def active():
            r = ctrl.get(f"/grants/{gid}/")
            j = r.json() if r.status_code == 200 else {}
            j = j.get("grant", j)
            return j if j.get("state") in ("active", "ready") and j.get("epoch") else None
        gv = await wait_until("grant active (needs the native Allow click)", active, 120)
        epoch = gv["epoch"]
        await wait_until("ready status packet", lambda: status["ready"], 30)
        others = [p.identity for p in cr.remote_participants.values()]
        comp_ident = next((i for i in others if i.startswith("rcdev")), None)
        assert comp_ident, "the companion is not in the room"
        log(f"[{how}] GRANT ACTIVE", epoch)
        seq = {"r": 0, "m": 0}

        def env(kind, body, s_):
            return json.dumps({"v": 1, "grant_id": gid, "epoch": epoch, "seq": s_,
                               "challenge": status["nonces"][-1] if status["nonces"] else "",
                               "capture_generation": 1, "kind": kind, "body": body}).encode()

        order = asyncio.Lock()

        async def send(kind, body, reliable):
            # One lock covers "take the next sequence number" and "publish", so reliable packets
            # leave in sequence order even when the heartbeat task and a test send together
            # (an unordered pair looks to the core like a sequence gap).
            async with order:
                key = "r" if reliable else "m"
                seq[key] += 1
                await cr.local_participant.publish_data(env(kind, body, seq[key]), reliable=reliable,
                                                        destination_identities=[comp_ident],
                                                        topic=T_INPUT if reliable else T_MOTION)
        beating = {"on": True}
        held = []  # keys this controller is holding: the heartbeat must say so, or the core releases them

        async def hb():
            while beating["on"] and status["stopped"] is None:
                await send("heartbeat", {"keys": list(held), "buttons": [], "last_ack": 0}, True)
                await asyncio.sleep(0.4)
        hbtask = asyncio.create_task(hb())
        await asyncio.sleep(1.0)

        async def move(u, v):
            for _ in range(5):
                await send("move", {"u": u, "v": v}, False)
                await asyncio.sleep(0.1)
            await asyncio.sleep(0.4)
            x, y = cursor()
            ex, ey = round(u * (sw - 1)), round(v * (sh - 1))
            return (x, y), (ex, ey), abs(x - ex) <= 2 and abs(y - ey) <= 2

        if how != "admin":
            pos, exp, ok = await move(0.25, 0.25)
            log(f"[{how}] MOVE expected {exp} cursor {pos} {'PASS' if ok else 'FAIL'}")
            verdicts[f"{how}: moved"] = ok

        if how == "held":
            # Hold Right Shift by injection (harmless: it types nothing), as a controller
            # mid-drag or mid-shortcut would. The person's chord uses LEFT Shift, so their own
            # release cannot be what lets it go.
            held.append("ShiftRight")
            await send("key", {"code": "ShiftRight", "down": True}, True)
            await asyncio.sleep(0.6)
            down = bool(ctypes.windll.user32.GetAsyncKeyState(0xA1) & 0x8000)
            log(f"[held] Right Shift down while held: {down}")
            verdicts["held: Right Shift is down while the controller holds it"] = down

        if how == "admin":
            # WINDOWS_TODO 1.4. The person put their administrator window in front before allowing
            # control (a normal process cannot bring an elevated window forward: UIPI blocks that
            # too). With no input flowing, the indicator must warn. The controller's first input is
            # dropped by Windows, and control must end as elevated_window -- not adapter_failure --
            # with the reason shown to the owner.
            u = ctypes.windll.user32
            buf = ctypes.create_unicode_buffer(512)
            u.GetWindowTextW(u.GetForegroundWindow(), buf, 512)
            log(f"[admin] window in front: {buf.value!r}")
            verdicts["admin: the administrator window is in front"] = ADMIN_TITLE in buf.value
            await asyncio.sleep(1.5)  # the app looks every 0.5 s
            await asyncio.to_thread(screenshot, os.path.join(WORK, "admin-warn.png"))
            log("[admin] screenshot work/admin-warn.png (indicator should warn)")
            verdicts["admin: the grant is still live while no input is sent"] = status["stopped"] is None
            before = cursor()
            t0 = time.time()
            for _ in range(3):
                await send("move", {"u": 0.7, "v": 0.7}, False)
                await asyncio.sleep(0.1)
            await wait_until("the app reports stopped", lambda: status["stopped"] is not None, 5)
            log(f"[admin] STOPPED reason={status['stopped']} after {time.time() - t0:.2f}s")
            verdicts["admin: control ended elevated_window on the first refused input"] = status["stopped"] == "elevated_window"
            verdicts["admin: the refused move did not land"] = cursor() == before
            await asyncio.sleep(1.0)
            await asyncio.to_thread(screenshot, os.path.join(WORK, "admin-notice.png"))
            log("[admin] screenshot work/admin-notice.png (owner should see why)")
            await asyncio.sleep(1.0)  # the revoke goes out on its own thread
            g = (await th(ctrl.get, f"/grants/{gid}/")).json()
            g = g.get("grant", g)
            log(f"[admin] grant on the server: {g.get('state')} ({g.get('reason')}, ended_by {g.get('ended_by')})")
            verdicts["admin: the server has the grant ended local_stop"] = g.get("reason") == "local_stop"

        if how in ("keys", "refusals", "nocap"):
            # Type into our own window, never the person's: a focused Tk box that logs its text.
            target = os.path.join(WORK, "keytarget.txt")
            for f in (target, target + ".quit"):
                try:
                    os.remove(f)
                except OSError:
                    pass
            tp = subprocess.Popen([sys.executable, os.path.join(HERE, "keytarget.py"), target])
            await asyncio.sleep(2.0)

            def typed_now():
                try:
                    return open(target, encoding="utf8").read()
                except OSError:
                    return None

            async def tap(code):
                await send("key", {"code": code, "down": True}, True)
                await asyncio.sleep(0.08)
                await send("key", {"code": code, "down": False}, True)
                await asyncio.sleep(0.15)

            if how == "keys":
                for code in ("KeyH", "KeyI"):
                    await tap(code)
                await asyncio.sleep(0.8)
                typed = typed_now()
                log(f"[keys] the target window contains {typed!r}")
                verdicts["keys: 'hi' arrived in the focused window"] = typed == "hi"

            elif how == "nocap":
                # Approved for the pointer only: a key must be refused, and nothing typed.
                await tap("KeyH")
                await wait_until("a capability_denied error", lambda: "capability_denied" in status["errors"], 5)
                verdicts["nocap: a key without the capability is refused (capability_denied)"] = "capability_denied" in status["errors"]
                verdicts["nocap: nothing was typed"] = typed_now() == ""
                verdicts["nocap: the grant is still active after the refusal"] = status["stopped"] is None

            else:
                # (a) a key outside the allowlist
                await send("key", {"code": "F13", "down": True}, True)
                await wait_until("an unsupported_key error", lambda: "unsupported_key" in status["errors"], 5)
                verdicts["refusals: a key outside the allowlist is refused (unsupported_key)"] = "unsupported_key" in status["errors"]
                # (b) a never-injectable chord. Ctrl+Alt+Shift+F12 is the Stop chord itself: if it
                # leaked through, the grant would end with local_stop. (Win+L is not used here:
                # a leak would lock the person's screen.)
                for code in ("ControlLeft", "AltLeft", "ShiftLeft"):
                    held.append(code)
                    await send("key", {"code": code, "down": True}, True)
                    await asyncio.sleep(0.1)
                await send("key", {"code": "F12", "down": True}, True)
                await wait_until("a prohibited_chord error", lambda: "prohibited_chord" in status["errors"], 5)
                verdicts["refusals: Ctrl+Alt+Shift+F12 is refused (prohibited_chord)"] = "prohibited_chord" in status["errors"]
                await asyncio.sleep(0.6)
                verdicts["refusals: the chord did not reach the OS (grant not stopped by it)"] = status["stopped"] is None
                for code in ("F12", "ShiftLeft", "AltLeft", "ControlLeft"):
                    if code in held:
                        held.remove(code)
                    await send("key", {"code": code, "down": False}, True)
                    await asyncio.sleep(0.1)
                await asyncio.sleep(0.5)
                # (c) nothing was typed by any of it, and the grant still works afterwards.
                verdicts["refusals: nothing was typed by the refused keys"] = typed_now() == ""
                await tap("KeyH")
                await asyncio.sleep(0.6)
                verdicts["refusals: a normal key still works afterwards (grant alive, modifiers released)"] = typed_now() == "h"
            open(target + ".quit", "w").close()
            try:
                tp.wait(timeout=10)
            except subprocess.TimeoutExpired:
                tp.kill()

        t_end = None
        if how in ("owner", "keys", "refusals", "nocap"):
            cur = (await th(owner.get, f"/grants/{gid}/")).json()
            cur = cur.get("grant", cur)
            r = await th(owner.post, f"/grants/{gid}/terminate/", {"reason": "user_stop", "expected_version": cur.get("version")})
            log(f"[{how}] owner terminate", show(r))
            t_end = time.time()
        elif how == "admin":
            pass  # ended above, by the refused input
        elif how == "reconnect":
            # WINDOWS_TODO 1.2: the app's LiveKit signalling drops mid-grant (relay.py closes it
            # and refuses new attempts). The SDK must not carry authority across a reconnect.
            open(CUT, "w").close()
            log(f"[{how}] CUT the app's LiveKit signalling")
            t_end = time.time()

            def g_now():
                g = (ctrl.get(f"/grants/{gid}/")).json()
                return g.get("grant", g)

            def ended():
                g = g_now()
                return g if g.get("state") not in ("active", "ready", "approved", "paused") else None
            # The server must hear within seconds. The controller's `stopped` packet is advisory
            # and cannot cross a reconnecting room, so it is not what this round waits for.
            try:
                g_end = await wait_until("the server to end the grant during the outage", ended, 15)
                took = time.time() - t_end
                log(f"[{how}] server ended the grant {took:.1f}s after the cut: {g_end.get('state')} ({g_end.get('reason')})")
                verdicts["reconnect: the server ended the grant within 15 s of the cut"] = True
                verdicts["reconnect: reason disconnected"] = g_end.get("reason") == "disconnected"
            except RuntimeError:
                log(f"[{how}] the server still has the grant {g_now().get('state')} 15 s after the cut")
                verdicts["reconnect: the server ended the grant within 15 s of the cut"] = False
            # Still cut: moves now must not land.
            for _ in range(5):
                await send("move", {"u": 0.6, "v": 0.6}, False)
                await asyncio.sleep(0.1)
            await asyncio.sleep(0.5)
            at = cursor()
            ex = (round(0.6 * (sw - 1)), round(0.6 * (sh - 1)))
            log(f"[{how}] during the outage: sent moves to {ex}, cursor at {at}")
            verdicts["reconnect: moves sent during the outage did not land"] = abs(at[0] - ex[0]) > 20 or abs(at[1] - ex[1]) > 20
        elif how == "api_outage":
            # The companion's API is cut (the browsers' is not). Its lease cannot renew, so the
            # gate must close within about one lease; its revoke then fails, and must reach the
            # server by retrying once the API is back (pump::send_with_retry).
            open(API_CUT, "w").close()
            log(f"[{how}] CUT the app's API")
            t_end = time.time()
            try:
                await wait_until("the gate to close (status stopped)", lambda: status["stopped"] is not None, 15)
                took = time.time() - t_end
                log(f"[{how}] stopped {status['stopped']} {took:.1f}s after the cut")
                verdicts["api_outage: the gate closed within 5 s of the cut"] = took <= 5.0
            except RuntimeError:
                log(f"[{how}] the app did NOT report stopped within 15 s")
                verdicts["api_outage: the gate closed within 5 s of the cut"] = False
            # Keep the API cut past the share's 6 s TTL (about 13 s in all), so the share must be
            # revived by the companion's own heartbeat (host_bindings.HOST_RECONNECT_GRACE_SECONDS).
            await asyncio.sleep(10.0)
            os.remove(API_CUT)
            log(f"[{how}] RESTORED the app's API")

            def landed():
                txt = open(APPLOG, "r", errors="ignore").read()
                m = re.search(r"revoke of a grant reached the server after (\d+) retries", txt)
                if m:
                    return int(m.group(1))
                return -1 if "revoke of a grant failed" in txt else None
            try:
                n = await wait_until("the revoke to land or fail", landed, 25)
            except RuntimeError:
                n = None
            log(f"[{how}] revoke result: {n} (retries; -1 = failed, None = nothing logged)")
            verdicts["api_outage: the revoke reached the server by retrying"] = bool(n and n > 0)
            g3 = (await th(ctrl.get, f"/grants/{gid}/")).json()
            g3 = g3.get("grant", g3)
            log(f"[{how}] grant on the server: {g3.get('state')} ({g3.get('reason')}, ended_by {g3.get('ended_by')})")
            verdicts["api_outage: the grant is ended on the server"] = g3.get("state") not in ("active", "ready", "approved", "paused")
        elif how == "silent":
            beating["on"] = False
            log(f"[{how}] controller stops heartbeating now")
            t_end = time.time()
        else:
            if os.environ.get("E2E_AUTO_CHORD"):
                # Synthetic key events: RegisterHotKey honours them, and it removes "was it
                # really pressed?" from the question.
                u = ctypes.windll.user32
                keys = [0x11, 0x12, 0x10, 0x7B]  # Ctrl, Alt, Shift, F12
                log("[chord] pressing Ctrl+Alt+Shift+F12 (synthetic)")
                for k in keys:
                    u.keybd_event(k, 0, 0, 0)
                    await asyncio.sleep(0.05)
                for k in reversed(keys):
                    u.keybd_event(k, 0, 2, 0)
                    await asyncio.sleep(0.05)
                t_end = time.time()
            else:
                prompt(f"[{how}] NOW press Ctrl+Alt+Shift+F12 (the Stop chord) once" + (" -- use the LEFT Shift key." if how == "held" else "."))
        if how in ("reconnect", "api_outage", "admin"):
            pass  # judged above
        else:
          await wait_until("the app reports stopped", lambda: status["stopped"] is not None, 60 if how in ("chord", "held") else 10)
          took = (time.time() - t_end) if t_end else None
          log(f"[{how}] STOPPED reason={status['stopped']}" + (f" after {took:.2f}s" if took else ""))
        want = {"owner": "user_stopped", "keys": "user_stopped", "refusals": "user_stopped", "nocap": "user_stopped", "silent": "heartbeat_timeout", "chord": "local_stop", "held": "local_stop", "reconnect": "disconnected", "api_outage": "stale_lease", "admin": "elevated_window"}[how]
        if how in ("reconnect", "api_outage", "admin"):
            pass
        elif how == "held":
            await asyncio.sleep(0.3)
            up = not (ctypes.windll.user32.GetAsyncKeyState(0xA1) & 0x8000)
            log(f"[held] stopped {status['stopped']}; Right Shift released: {up}")
            verdicts["held: Right Shift is released after the person's chord"] = up
            verdicts["held: the grant ended local_activity or local_stop"] = status["stopped"] in ("local_activity", "local_stop")
        elif how == "chord" and not os.environ.get("E2E_AUTO_CHORD"):
            # A person presses Ctrl, Alt and Shift by hand before F12, and a real key press
            # during a grant ends it as local_activity by design, a few ms before the chord
            # completes. Either reason means the gate closed; whether the CHORD itself
            # registered is judged below, from the share ending as Stopped.
            verdicts["chord (human): the grant ended local_activity or local_stop"] = status["stopped"] in ("local_activity", "local_stop")
        else:
            verdicts[f"{how}: reason {want}"] = status["stopped"] == want
        if how == "reconnect":
            # Let the SDK reconnect, keep heartbeating as a live controller would, and only then
            # try to move: this is the moment a carried-over authority would show.
            os.remove(CUT)
            log(f"[{how}] RESTORED the app's LiveKit signalling; waiting for the SDK to reconnect")
            await asyncio.sleep(10.0)
            g2 = (await th(ctrl.get, f"/grants/{gid}/")).json()
            g2 = g2.get("grant", g2)
            log(f"[{how}] grant on the server after the reconnect: {g2.get('state')} ({g2.get('end_reason') or g2.get('reason')})")
            verdicts["reconnect: the grant is not active on the server afterwards"] = g2.get("state") not in ("active", "ready", "approved", "paused")
        beating["on"] = False
        hbtask.cancel()
        await asyncio.sleep(1.5)
        # Stopped means stopped: later moves are refused.
        before = cursor()
        for _ in range(5):
            await send("move", {"u": 0.05, "v": 0.05}, False)
            await asyncio.sleep(0.1)
        await asyncio.sleep(0.4)
        after = cursor()
        verdicts[f"{how}: cursor did not follow after stop"] = abs(after[0] - 76) > 20 or abs(after[1] - 43) > 20
        log(f"[{how}] after stop cursor {before} -> {after}")
        st = share_state()
        log(f"[{how}] share state after the grant ended: {st}")
        return st

    only = [x for x in os.environ.get("E2E_SCENARIOS", "keys,refusals,nocap,owner,silent,chord").split(",") if x]
    if "soak" in only:
        # A class-length share with a controller subscribed to the video, and no control
        # granted (nothing moves the person's mouse). Samples the companion every 10 s.
        minutes = float(os.environ.get("E2E_SOAK_MIN", "40"))
        ncpu = os.cpu_count() or 1
        csv_path = os.path.join(WORK, "soak.csv")
        rows, states = [], []
        prev = proc_sample(app.pid)
        t_prev = t0 = time.time()
        log(f"[soak] {minutes:g} min share, sampling pid {app.pid} every 10 s -> {csv_path}")
        with open(csv_path, "w", encoding="utf8") as f:
            f.write("t_s,cpu_pct_of_one_core,cpu_pct_of_machine,working_set_mb,private_mb,handles\n")
            while time.time() - t0 < minutes * 60:
                await asyncio.sleep(10)
                cur = proc_sample(app.pid)
                now_t = time.time()
                if cur is None or prev is None:
                    log("[soak] the companion is gone")
                    break
                core = 100.0 * (cur[0] - prev[0]) / (now_t - t_prev)
                row = (round(now_t - t0), round(core, 1), round(core / ncpu, 2), round(cur[1], 1), round(cur[2], 1), cur[3])
                rows.append(row)
                f.write(",".join(str(x) for x in row) + "\n")
                f.flush()
                prev, t_prev = cur, now_t
                if len(rows) % 6 == 0:
                    st = share_state()
                    states.append(st)
                    log(f"[soak] {row[0] // 60} min: cpu {row[1]}% of a core, ws {row[3]} MB, private {row[4]} MB, handles {row[5]}, share {st}")
        if rows:
            cpu = sorted(r[1] for r in rows)
            n = len(rows)
            head = [r for r in rows if r[0] <= 300] or rows[:30]
            tail = [r for r in rows if r[0] >= rows[-1][0] - 300] or rows[-30:]
            mean = lambda xs: sum(xs) / len(xs)
            grow = mean([r[4] for r in tail]) - mean([r[4] for r in head])
            log(f"[soak] {n} samples over {rows[-1][0] / 60:.1f} min")
            log(f"[soak] CPU % of one core: mean {mean(cpu):.1f}, median {cpu[n // 2]:.1f}, p95 {cpu[int(n * 0.95) - 1]:.1f}, max {cpu[-1]:.1f} (machine has {ncpu} logical CPUs)")
            log(f"[soak] private memory: first 5 min {mean([r[4] for r in head]):.1f} MB, last 5 min {mean([r[4] for r in tail]):.1f} MB, growth {grow:+.1f} MB; peak working set {max(r[3] for r in rows):.1f} MB")
            log(f"[soak] handles: first {rows[0][5]}, last {rows[-1][5]}")
            verdicts["soak: ran the full length"] = rows[-1][0] >= minutes * 60 - 20
            verdicts["soak: the share stayed ready throughout"] = bool(states) and all(x == "ready" for x in states)
            verdicts["soak: private memory grew less than 50 MB"] = grow < 50
            verdicts["soak: handles grew by fewer than 200"] = rows[-1][5] - rows[0][5] < 200
        else:
            verdicts["soak: ran the full length"] = False
    if "keys" in only:
        await scenario("keys")
    if "refusals" in only:
        await scenario("refusals")
    if "nocap" in only:
        await scenario("nocap")
    if "owner" in only:
        st = await scenario("owner")
        verdicts["owner: the share survives the grant ending"] = st == "ready"
    if "silent" in only:
        st = await scenario("silent")
        verdicts["silent: the share survives the grant ending"] = st == "ready"
    if "admin" in only:
        await scenario("admin")
    if "api_outage" in only:
        st = await scenario("api_outage")
        log(f"[api_outage] share state: {st}")
        # The share rode out the outage: still ready on the server, and the app says so.
        verdicts["api_outage: the share survived the outage (ready again)"] = st == "ready"
        txt = open(APPLOG, "r", errors="ignore").read()
        verdicts["api_outage: the app showed reconnecting, then reconnected"] = (
            "keeping the share and retrying" in txt and "Reconnected to Shiksha" in txt)
        verdicts["api_outage: the share did not end"] = "share ended" not in txt
    if "held" in only:
        await scenario("held")
        await asyncio.sleep(3)
        logged = "share ended: Stopped" in open(APPLOG, "r", errors="ignore").read()
        verdicts["held: the app ended the share as Stopped (the chord registered)"] = logged
    if "reconnect" in only:
        st = await scenario("reconnect")
        log(f"[reconnect] share state: {st}")
    if "chord" in only:
        st = await scenario("chord")
        await asyncio.sleep(3)
        st = share_state()
        verdicts["chord: the owner's Stop ends the share too"] = st != "ready"
        # Only the owner's Stop (chord or status button) moves the owner latch, and only that
        # ends a share as `Stopped`; a grant ending for local_activity leaves the share up.
        logged = False
        for _ in range(20):
            logged = "share ended: Stopped" in open(APPLOG, "r", errors="ignore").read()
            if logged:
                break
            await asyncio.sleep(0.5)
        verdicts["chord: the app ended the share as Stopped (the owner latch moved)"] = logged
        log(f"[chord] share state 3 s later: {st}")

    print("==== VERDICTS ====", flush=True)
    for k, v in verdicts.items():
        print(("PASS  " if v else "FAIL  ") + k, flush=True)
    print("ALL PASS" if all(verdicts.values()) else "SOME FAILED", flush=True)
    app.terminate()



# Every app this run started. A round that crashes must not leave one behind: a leftover holds
# the Stop chord (the next app then refuses control: AlreadyRegistered), and two apps refreshing
# with one device credential look like a stolen token, so the server revokes the device.
APPS = []
try:
    asyncio.run(main())
finally:
    for a in APPS:
        if a.poll() is None:
            a.terminate()
