"""RC-018 on the real stack: the OTHER side of a transfer with a REAL browser.

`run_transfers.py` proved the server's and LiveKit's halves with simulated
browsers on both sides. This proves the **browser code** — `fileStreams.js`,
`useFileTransfers.js` and `PrivateTransferPanel.jsx`, running in a real
browser against a real Vite build — by being its counterpart.

    PYTHONPATH=$E2E E2E_BASE=http://localhost:8100 \
    E2E_PEER_MODE=receive python run_browser_peer.py

Two modes, one round each:

* `receive` — the peer waits for an offer FROM the browser, accepts it,
  reads the stream, hashes it and posts the receipt. It proves the browser's
  **sender** path: hash before offer, no bytes before `start`, the stream
  aimed at one identity, the bounded write loop.
* `send` — the peer asks the browser for its binding over the ratified
  handshake, offers a file, waits to be accepted, and streams it. It proves
  the browser's **receiver** path: the handshake answer, the header↔record
  check, the bounded read, the digest and the receipt.

🔴 Why a peer and not a second browser: two tabs in one browser share one
cookie jar, so they cannot be two different signed-in people. The peer is the
proven RC-017 implementation; the browser is the code under test.

RC-019 adds two durable (large-file) modes:

* `durable-receive` — the browser offers a file over 10 MB; the peer accepts,
  waits for the browser's upload, the server's hash and scan, then downloads
  it and checks every byte. Proves the browser's part-upload path.
* `durable-send` — the peer offers, uploads in parts to the URLs the server
  hands out (with no cookie, as a browser must), and completes; the browser
  should then show a virus-checked file with a Download button.

It answers `bind-who` on `shiksha.collab.bind.v1` exactly as
`realtime-event-contracts.md` requires: to the asker only, with its own id.
"""
import asyncio
import hashlib
import json
import os
import time

import requests

from livekit import api as lkapi, rtc

import run_transfers
from lib import show
from run_transfers import Person, TOPIC, CHUNK, log, seed, th  # noqa: F401


def _named_token(identity, room, display_name="E2E Peer (teacher)"):
    """Like `run_transfers.token`, but with a HUMAN participant name.

    🔴 Not cosmetic. The real server mints the join token with the person's
    name (`services/group_session_token.py` → `with_name(display_name)`), and
    the browser's recipient picker shows `participant.name || identity`. A
    peer that names itself after its own identity makes the picker read as a
    70-character UUID, which looks exactly like a UI bug in the code under
    test and is not one. Mint it the way the server does.
    """
    g = lkapi.VideoGrants(room_join=True, room=room, can_publish=True,
                          can_subscribe=True, can_publish_data=True)
    return (lkapi.AccessToken(run_transfers.LK_KEY, run_transfers.LK_SECRET)
            .with_identity(identity).with_name(display_name).with_grants(g).to_jwt())


run_transfers.token = _named_token

MODE = os.environ.get("E2E_PEER_MODE", "receive")
WAIT = int(os.environ.get("E2E_PEER_WAIT", "180"))
SIZE = int(os.environ.get("E2E_PEER_SIZE", str(3 * 1024 * 1024)))
NAME = os.environ.get("E2E_PEER_NAME", "peer-notes.pdf")
CRASH_AFTER = int(os.environ.get("E2E_PEER_CRASH_AFTER_PART", "0"))
HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.environ.get("E2E_WORK", os.path.join(HERE, "work"))

BIND_TOPIC = "shiksha.collab.bind.v1"
BROWSER = seed["owner"]          # whoever is signed in to the real browser
PEER = seed["controller"]

t0 = time.time()
checks = []


def check(ok, desc, extra=""):
    checks.append((bool(ok), desc))
    print(f"{'PASS' if ok else 'FAIL'}  {desc}{('  ' + str(extra)) if extra else ''}", flush=True)


async def wait_for(cond, secs):
    end = time.time() + secs
    while time.time() < end:
        got = cond()
        if got:
            return got
        await asyncio.sleep(0.25)
    return None


async def main():
    sess = seed["session"]
    peer = Person(PEER, "peer")
    await peer.join(sess)
    browser_identity = f"{BROWSER['id']}_{sess['id']}"
    log(f"peer joined as {peer.identity}; expecting the browser at {browser_identity}")

    state = {"asks": 0, "browser_binding": None, "streams": [], "verdict": None}

    # ── the ratified handshake, both halves ──────────────────────────────
    def on_data(packet: rtc.DataPacket):
        if packet.topic != BIND_TOPIC or packet.participant is None:
            return
        try:
            msg = json.loads(packet.data.decode())
        except Exception:
            return
        if msg.get("v") != 1:
            return
        if msg.get("t") == "bind-who":
            state["asks"] += 1
            asyncio.ensure_future(peer.room.local_participant.publish_data(
                json.dumps({"v": 1, "t": "bind-is", "binding_id": peer.binding}).encode(),
                reliable=True, topic=BIND_TOPIC,
                destination_identities=[packet.participant.identity]))
        elif msg.get("t") == "bind-is":
            state["browser_binding"] = msg.get("binding_id")

    peer.room.on("data_received", on_data)

    # ── the receiver, as the design requires one to behave ───────────────
    def on_stream(reader, sender_identity):
        state["streams"].append(reader.info.stream_id)
        asyncio.ensure_future(receive(reader, sender_identity))

    async def receive(reader, sender_identity):
        info = reader.info
        tid = (info.attributes or {}).get("transfer_id", "")
        got = await th(peer.b.get, f"/transfers/{tid}/") if tid else None
        t = got.json() if got is not None and got.status_code == 200 else None
        ok = (t is not None and t["state"] == "sending"
              and t["stream_id"] == info.stream_id
              and t["recipient"]["user_id"] == PEER["id"]
              and sender_identity == browser_identity
              and (info.attributes or {}).get("sha256") == t["sha256"]
              and info.size == t["size_bytes"])
        check(ok, "the browser's stream matched the server's record in every field",
              None if ok else {"state": t and t["state"], "sid": sender_identity})
        if not ok:
            return
        h, n = hashlib.sha256(), 0
        async for chunk in reader:
            n += len(chunk)
            if n > t["size_bytes"]:
                state["verdict"] = "too_large"
                return
            h.update(chunk)
        cur = (await th(peer.b.get, f"/transfers/{tid}/")).json()
        rr = await th(peer.b.post, f"/transfers/{tid}/receipt/", {
            "expected_version": cur["version"], "bytes_received": n,
            "sha256": h.hexdigest(), "result": "verified"})
        state["verdict"] = rr.json().get("state") if rr.status_code == 200 else f"receipt {rr.status_code}"
        check(n == t["size_bytes"], "every byte arrived", f"{n}/{t['size_bytes']}")
        check(h.hexdigest() == t["sha256"], "the bytes hashed to the digest the browser offered")
        check(state["verdict"] == "received", "the server recorded it received", state["verdict"])

    peer.room.register_byte_stream_handler(TOPIC, on_stream)

    stop = asyncio.Event()
    beat = asyncio.create_task(peer.keepalive(stop))

    try:
        if MODE == "durable-receive":
            await durable_receive(peer, state)
        elif MODE == "durable-send":
            await durable_send(peer, state, browser_identity)
        elif MODE == "receive":
            log("waiting for the browser to offer a file…")
            # The browser asks US for a binding first; that ask is the
            # handshake's other half and has to arrive before any offer can.
            asked = await wait_for(lambda: state["asks"] > 0, WAIT)
            check(asked, "the browser asked for this peer's binding, privately", state["asks"])

            def offered():
                snap = peer.b.get(f"/snapshot/?binding_id={peer.binding}")
                if snap.status_code != 200:
                    return None
                for t in snap.json().get("transfers", []):
                    if t["state"] == "offered" and t["recipient"]["user_id"] == PEER["id"]:
                        return t
                return None

            t = await wait_for(lambda: offered(), WAIT)
            check(t, "an offer from the browser reached the recipient's snapshot")
            if not t:
                return
            check(t["stream_id"] is None, "nothing was streamed before the offer was accepted",
                  t["stream_id"])
            log(f"offer: {t['name']} {t['size_bytes']}B warning={t['warning']}")
            d = await th(peer.b.post, f"/transfers/{t['id']}/decision/",
                         {"accept": True, "expected_version": t["version"]})
            check(d.status_code == 200, "accepted", show(d))
            done = await wait_for(lambda: state["verdict"], WAIT)
            check(done == "received", "the round finished", done)

        else:  # send
            # 🔴 Wait for the browser to actually be a KNOWN remote
            # participant, then ask more than once. A packet aimed at one
            # identity is dropped outright if the sender's room does not yet
            # know that identity, and a peer that has just connected does not
            # — so a single ask fired at join time is simply lost. (The
            # browser's own `askForBinding` asks once with a 4s timeout and
            # can lose the same race; see the evidence note.)
            seen = await wait_for(
                lambda: browser_identity in peer.room.remote_participants, 60)
            check(seen, "the browser is visible to the peer as a participant")
            if not seen:
                return
            log("asking the browser for its binding…")
            bid = None
            for attempt in range(5):
                await peer.room.local_participant.publish_data(
                    json.dumps({"v": 1, "t": "bind-who"}).encode(),
                    reliable=True, topic=BIND_TOPIC,
                    destination_identities=[browser_identity])
                bid = await wait_for(lambda: state["browser_binding"], 6)
                if bid:
                    # 🔴 NOT "answered the first ask". A directed packet sent
                    # moments after a peer connects is routinely dropped while
                    # the data channel to it warms up — measured here as the
                    # first ask going unanswered and the identical second one
                    # being answered at once. Neither side can prevent that;
                    # both sides retry inside their ask window, and the only
                    # contract worth asserting is that the answer arrives.
                    check(attempt < 4, "the browser answered the handshake",
                          f"on attempt {attempt + 1}")
                    break
            check(bid, "the handshake produced a binding id to offer against")
            if not bid:
                return

            data = os.urandom(SIZE)
            o = await th(peer.b.post, "/transfers/", {
                "sender_binding_id": peer.binding, "recipient_binding_id": bid,
                "name": NAME, "size_bytes": len(data), "mime": "application/pdf",
                "sha256": hashlib.sha256(data).hexdigest(), "mode": "realtime"})
            check(o.status_code == 201, "the offer was created against the browser's binding", show(o))
            if o.status_code != 201:
                return
            t = o.json()
            json.dump({"transfer_id": t["id"], "sha256": t["sha256"], "size": len(data)},
                      open(os.path.join(WORK, "peer-offer.json"), "w"))
            log(f"offered {t['id']}; waiting for the browser to accept…")

            def accepted():
                r = peer.b.get(f"/transfers/{t['id']}/")
                return r.json() if r.status_code == 200 and r.json()["state"] == "accepted" else None

            acc = await wait_for(lambda: accepted(), WAIT)
            check(acc, "the browser accepted")
            if not acc:
                return
            st = await th(peer.b.post, f"/transfers/{t['id']}/start/",
                          {"expected_version": acc["version"]})
            check(st.status_code == 200, "start issued the stream binding", show(st))
            if st.status_code != 200:
                return
            sb = st.json()
            check(sb["destination_identity"] == browser_identity,
                  "the server aimed the stream at the browser and nobody else",
                  sb["destination_identity"])
            w = await peer.room.local_participant.stream_bytes(
                name=NAME, total_size=len(data), mime_type="application/pdf",
                attributes=sb["attributes"], stream_id=sb["stream_id"],
                destination_identities=[sb["destination_identity"]], topic=sb["topic"])
            for i in range(0, len(data), CHUNK):
                await w.write(data[i:i + CHUNK])
            await w.aclose()
            log("streamed; waiting for the browser's receipt…")

            def received():
                r = peer.b.get(f"/transfers/{t['id']}/")
                return r.json() if r.status_code == 200 and r.json()["state"] in (
                    "received", "failed", "cancelled") else None

            fin = await wait_for(lambda: received(), WAIT)
            check(fin and fin["state"] == "received",
                  "the BROWSER verified the bytes and the server recorded it received",
                  fin and fin["state"])
    finally:
        stop.set()
        beat.cancel()
        await peer.room.disconnect()

    bad = [d for ok, d in checks if not ok]
    print("\n" + ("ALL CHECKS PASSED (%d)" % len(checks) if not bad
                  else "FAILED: " + "; ".join(bad)), flush=True)
    raise SystemExit(1 if bad else 0)


# ── RC-019: durable (large) files ─────────────────────────────────────────


def _snapshot_transfer(peer, pred):
    snap = peer.b.get(f"/snapshot/?binding_id={peer.binding}")
    if snap.status_code != 200:
        return None
    for t in snap.json().get("transfers", []):
        if pred(t):
            return t
    return None


async def _until_state(peer, tid, states, secs):
    def poll():
        r = peer.b.get(f"/transfers/{tid}/")
        return r.json() if r.status_code == 200 and r.json()["state"] in states else None
    return await wait_for(poll, secs)


async def durable_receive(peer, state):
    log("waiting for the browser to offer a LARGE file…")
    asked = await wait_for(lambda: state["asks"] > 0, WAIT)
    check(asked, "the browser asked for this peer's binding, privately", state["asks"])
    t = await wait_for(lambda: _snapshot_transfer(
        peer, lambda x: x["state"] == "offered" and x["recipient"]["user_id"] == PEER["id"]), WAIT)
    check(t, "an offer from the browser reached the recipient's snapshot")
    if not t:
        return
    check(t["mode"] == "durable", "a file over 10 MB was offered as durable", t["mode"])
    check(t["size_bytes"] > 10 * 1024 * 1024, "it really is over the realtime cap", t["size_bytes"])
    check(not any(k in t for k in ("storage_key", "upload_id")),
          "the offer carries no storage secrets")
    log(f"offer: {t['name']} {t['size_bytes']}B — accepting")
    d = await th(peer.b.post, f"/transfers/{t['id']}/decision/",
                 {"accept": True, "expected_version": t["version"]})
    check(d.status_code == 200, "accepted", show(d))

    up = await _until_state(peer, t["id"], ("uploading", "scanning", "ready", "failed",
                                            "cancelled"), 60)
    check(up and up["state"] != "failed", "the browser started the upload after Accept",
          up and up["state"])
    fin = await _until_state(peer, t["id"], ("ready", "failed", "cancelled", "expired"), WAIT)
    check(fin and fin["state"] == "ready", "uploaded, hashed and scanned clean by the server",
          fin and (fin["state"], fin.get("reason")))
    if not fin or fin["state"] != "ready":
        return
    check(fin["scan_state"] == "clean" and fin["download_available"],
          "the recipient's record says it can be downloaded")
    check(not state["streams"], "no LiveKit byte stream was used for a durable file",
          state["streams"])

    via = os.environ.get("E2E_DOWNLOAD_BASE")
    if via:
        # Through a real front proxy (nginx), as production serves it: the
        # API answers X-Accel-Redirect and nginx streams the file itself.
        url = via.rstrip("/") + "/api/sessions/collaboration/v1" + f"/transfers/{t['id']}/download/"
        r = await th(lambda: peer.b.s.get(url, headers={"Origin": run_transfers.ORIGIN
                                                        if hasattr(run_transfers, "ORIGIN")
                                                        else "http://localhost:5173"},
                                          timeout=60))
    else:
        r = await th(peer.b.get, f"/transfers/{t['id']}/download/")
    body = r.content
    check(r.status_code == 200, "the recipient downloaded it", r.status_code)
    check(len(body) == t["size_bytes"], "every byte came back", f"{len(body)}/{t['size_bytes']}")
    check(hashlib.sha256(body).hexdigest() == t["sha256"],
          "the downloaded bytes hash to the digest the browser offered")
    attachment = r.headers.get("Content-Disposition", "").startswith("attachment;")
    if r.history:
        # S3 backend: the API answers with a 302 to a 60 s presigned GET. The
        # API's own response carries nosniff; a bucket CANNOT send it (S3 has
        # no per-request override for that header), so the bytes come with a
        # forced attachment + safe Content-Type + no-store instead, from the
        # bucket's host rather than the app's origin.
        api = r.history[0]
        check(api.status_code == 302 and api.headers.get("X-Content-Type-Options") == "nosniff"
              and attachment and r.headers.get("Cache-Control") == "no-store",
              "S3: redirected by a nosniff API response to an attachment, no-store",
              {"api": api.status_code, "disp": attachment,
               "cache": r.headers.get("Cache-Control")})
    else:
        check(attachment and r.headers.get("X-Content-Type-Options") == "nosniff",
              "served as an attachment with nosniff")


async def durable_send(peer, state, browser_identity):
    seen = await wait_for(lambda: browser_identity in peer.room.remote_participants, 60)
    check(seen, "the browser is visible to the peer as a participant")
    if not seen:
        return
    bid = None
    for _ in range(5):
        await peer.room.local_participant.publish_data(
            json.dumps({"v": 1, "t": "bind-who"}).encode(), reliable=True,
            topic=BIND_TOPIC, destination_identities=[browser_identity])
        bid = await wait_for(lambda: state["browser_binding"], 6)
        if bid:
            break
    check(bid, "the browser answered the handshake")
    if not bid:
        return
    data = os.urandom(SIZE)
    o = await th(peer.b.post, "/transfers/", {
        "sender_binding_id": peer.binding, "recipient_binding_id": bid,
        "name": NAME, "size_bytes": len(data), "mime": "application/pdf",
        "sha256": hashlib.sha256(data).hexdigest(), "mode": "durable"})
    check(o.status_code == 201, "a durable offer was created against the browser", show(o))
    if o.status_code != 201:
        return
    t = o.json()
    json.dump({"transfer_id": t["id"], "sha256": t["sha256"], "size": len(data)},
              open(os.path.join(WORK, "peer-durable-offer.json"), "w"))
    log(f"offered {t['id']} ({len(data)}B); waiting for the browser to accept…")
    acc = await _until_state(peer, t["id"], ("accepted", "rejected", "expired"), WAIT)
    check(acc and acc["state"] == "accepted", "the browser accepted", acc and acc["state"])
    if not acc or acc["state"] != "accepted":
        return
    st = await th(peer.b.post, f"/transfers/{t['id']}/start/", {"expected_version": acc["version"]})
    check(st.status_code == 200, "start opened the upload", show(st))
    if st.status_code != 200:
        return
    part = st.json()["part_size_bytes"]
    n = max(1, -(-len(data) // part))
    pu = await th(peer.b.post, f"/transfers/{t['id']}/upload-parts/",
                  {"part_numbers": list(range(1, n + 1))})
    check(pu.status_code == 200, "part URLs issued", show(pu))
    etags = []
    for p in pu.json()["parts"]:
        i = p["number"]
        # No cookie, no CSRF: the URL is the whole authority, as for a bucket.
        chunk = data[(i - 1) * part: i * part]
        r = await th(lambda u=p["url"], c=chunk: requests.put(
            u, data=c, headers={"Content-Type": "application/octet-stream"}, timeout=60))
        check(r.status_code == 200, f"part {i} uploaded with no cookie", r.status_code)
        etags.append({"number": i, "etag": r.headers["ETag"].strip('"')})
        if CRASH_AFTER and i >= CRASH_AFTER:
            # A hard crash: no room disconnect, no binding delete, no cancel.
            # Only LiveKit noticing the dead connection can tell the server.
            log(f"CRASHING after part {i} (os._exit) — transfer {t['id']}")
            os._exit(9)
    cur = (await th(peer.b.get, f"/transfers/{t['id']}/")).json()
    c = await th(peer.b.post, f"/transfers/{t['id']}/upload-complete/",
                 {"parts": etags, "expected_version": cur["version"]})
    check(c.status_code == 200, "upload completed into quarantine", show(c))
    fin = await _until_state(peer, t["id"], ("ready", "failed"), WAIT)
    check(fin and fin["state"] == "ready", "the server scanned it clean",
          fin and (fin["state"], fin.get("reason")))
    log("READY — the browser should now show a virus-checked file with Download. "
        f"Waiting up to {WAIT}s for it to be downloaded or discarded…")
    end = await _until_state(peer, t["id"], ("received", "cancelled", "expired"), WAIT)
    log(f"final state as the sender sees it: {end and end['state']}")


if __name__ == "__main__":
    asyncio.run(main())
