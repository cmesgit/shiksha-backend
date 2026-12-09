"""RC-017 on the real stack: private file sending through Django + LiveKit.

Three people in one real LiveKit room — a sender, a recipient and a bystander
— each a simulated browser with a real login, CSRF, Origin and idempotency
keys, and a real participant whose SID the server checks. Real bytes cross a
real LiveKit byte stream; the server only ever sees metadata.

    PYTHONPATH=$E2E E2E_BASE=http://127.0.0.1:8100 python run_transfers.py

Needs the same stack as `run_linux.py` (seeded, livekit-server, daphne) but
no companion. `E2E_DB` set lets it prove no file byte reached the database.

The recipient's side here is a stand-in for RC-018's browser code, and does
what `file-transfer-architecture.md` requires a receiver to do: compare the
stream header to the transfer read from the API, read bounded, hash, and
report — the server then decides. What this run proves is the *server's* and
*LiveKit's* half: consent before bytes, one-recipient delivery, verdicts only
from the recipient, cancellation that sticks, and no bytes at the backend.
"""
import asyncio
import hashlib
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
TOPIC = "shiksha.file.bytes.v1"
CHUNK = 64 * 1024                       # the design's application chunk bound
MAX = 10 * 1024 * 1024

seed = json.load(open(os.path.join(WORK, "seed.json")))
SENDER, RECIPIENT, BYSTANDER = seed["owner"], seed["student2"], seed["controller"]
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
    g = lkapi.VideoGrants(room_join=True, room=room, can_publish=True,
                          can_subscribe=True, can_publish_data=True)
    return (lkapi.AccessToken(LK_KEY, LK_SECRET).with_identity(identity)
            .with_name(identity).with_grants(g).to_jwt())


class Person:
    """A browser plus its LiveKit participant and its byte-stream inbox."""

    def __init__(self, who, name):
        self.who, self.name = who, name
        self.b = Browser(who["email"], seed["password"], name)
        self.room = rtc.Room()
        self.streams = []           # every byte stream that reached this participant
        self.sent_body_bytes = 0    # what this browser ever sent to Django
        post = self.b.post

        def counting_post(path, body=None, method="POST"):
            self.sent_body_bytes += len(json.dumps(body or {}))
            return post(path, body, method)

        self.b.post = counting_post

    async def join(self, sess):
        await th(self.b.login)
        await th(self.b.csrf)
        self.identity = f"{self.who['id']}_{sess['id']}"
        await self.room.connect(LK_URL, token(self.identity, sess["room_name"]))
        self.sid = self.room.local_participant.sid
        r = await th(self.b.post, "/bindings/", {"session": {"kind": sess["kind"], "id": sess["id"]},
                                                 "participant_sid": self.sid})
        if r.status_code != 201:
            raise RuntimeError(f"{self.name} bind failed: {show(r)}")
        self.binding = r.json()["binding_id"]

    async def keepalive(self, stop):
        while not stop.is_set():
            await th(self.b.post, f"/bindings/{self.binding}/heartbeat/",
                     {"participant_sid": self.sid})
            try:
                await asyncio.wait_for(stop.wait(), 2)
            except asyncio.TimeoutError:
                pass


async def main():
    sess = seed["session"]
    s, r, by = (Person(SENDER, "sender"), Person(RECIPIENT, "recipient"),
                Person(BYSTANDER, "bystander"))
    for p in (s, r, by):
        await p.join(sess)
    log("three people in the room, all bound")
    stop = asyncio.Event()
    beats = [asyncio.create_task(p.keepalive(stop)) for p in (s, r, by)]

    verdicts = {}        # transfer_id -> what the recipient concluded locally
    cancel_after = {}    # transfer_id -> bytes after which the recipient cancels

    def on_stream(person):
        def handler(reader, sender_identity):
            info = reader.info
            person.streams.append({"id": info.stream_id, "from": sender_identity,
                                   "attrs": dict(info.attributes or {})})
            if person is r:
                asyncio.ensure_future(receive(reader, sender_identity))
        return handler

    async def receive(reader, sender_identity):
        """RC-018's receiver, in miniature. Every header field is an untrusted
        hint until it matches the transfer the API says this person accepted."""
        info = reader.info
        tid = (info.attributes or {}).get("transfer_id", "")
        got = await th(r.b.get, f"/transfers/{tid}/") if tid else None
        t = got.json() if got is not None and got.status_code == 200 else None
        ok = (t is not None and t["state"] == "sending"
              and t["stream_id"] == info.stream_id
              and t["recipient"]["user_id"] == RECIPIENT["id"]
              and sender_identity == f"{t['sender']['user_id']}_{sess['id']}"
              and (info.attributes or {}).get("sha256") == t["sha256"]
              and info.size == t["size_bytes"])
        if not ok:
            verdicts[f"discarded:{info.stream_id}"] = tid
            return                  # never read, never allocated
        h, n = hashlib.sha256(), 0
        async for chunk in reader:
            n += len(chunk)
            if n > t["size_bytes"]:
                verdicts[tid] = "too_large"
                await th(r.b.post, f"/transfers/{tid}/cancel/", {"reason": "error"})
                return
            h.update(chunk)
            if tid in cancel_after and n >= cancel_after[tid]:
                c = await th(r.b.post, f"/transfers/{tid}/cancel/", {"reason": "user_cancel"})
                verdicts[tid] = f"cancelled_at {n}"
                verdicts[tid + ":cancel"] = c.status_code
                return
        cur = (await th(r.b.get, f"/transfers/{tid}/")).json()
        rr = await th(r.b.post, f"/transfers/{tid}/receipt/", {
            "expected_version": cur["version"], "bytes_received": n,
            "sha256": h.hexdigest(), "result": "verified"})
        verdicts[tid] = (rr.json().get("state") if rr.status_code == 200
                         else f"receipt {rr.status_code}")

    for p in (r, by):
        p.room.register_byte_stream_handler(TOPIC, on_stream(p))

    async def wait_for(cond, secs=20):
        end = time.time() + secs
        while time.time() < end:
            if cond():
                return True
            await asyncio.sleep(0.1)
        return False

    async def offer(data, name, mime="application/pdf", sha=None):
        return await th(s.b.post, "/transfers/", {
            "sender_binding_id": s.binding, "recipient_binding_id": r.binding,
            "name": name, "size_bytes": len(data), "mime": mime,
            "sha256": sha or hashlib.sha256(data).hexdigest(), "mode": "realtime"})

    async def send(start_body, data, *, poll_every=None, pace=0.0):
        """The sender's loop: bounded chunks, each write awaited, and — like the
        real page on `transfer.changed` — it stops producing once the transfer
        is no longer `sending`."""
        w = await s.room.local_participant.stream_bytes(
            start_body["transfer"]["name"], total_size=len(data),
            mime_type=start_body["transfer"]["mime"] or "application/octet-stream",
            attributes=start_body["attributes"], stream_id=start_body["stream_id"],
            destination_identities=[start_body["destination_identity"]], topic=start_body["topic"])
        sent, stopped = 0, None
        for i in range(0, len(data), CHUNK):
            if poll_every and i and (i // CHUNK) % poll_every == 0:
                st = (await th(s.b.get, f"/transfers/{start_body['transfer']['id']}/")).json()["state"]
                if st != "sending":
                    stopped = st
                    break
            await w.write(data[i:i + CHUNK])
            sent += len(data[i:i + CHUNK])
            if pace:
                await asyncio.sleep(pace)
        await w.aclose()
        return sent, stopped

    # Offers are rate-limited per clock minute, and a previous run's may still
    # count; start on a fresh one so the burst check in §7 is deterministic.
    wait = 61 - (time.time() % 60)
    log(f"waiting {wait:.0f}s for a fresh rate-limit minute")
    await asyncio.sleep(wait)

    # ── 1. The whole flow, with a name Windows would mangle ────────────────
    marker = os.urandom(32)
    data = marker + os.urandom(3 * 1024 * 1024 - 32)
    o = await offer(data, "..\\..\\Desktop\\CON.pdf. ")
    check(o.status_code == 201, "sender offered a 3 MiB file to one person", show(o))
    t = o.json()
    check(t["name"] == "_CON.pdf",
          "the name is reduced to a basename Windows will save as shown", t["name"])
    check(t["state"] == "offered" and t["stream_id"] is None, "nothing to stream yet")

    early = await th(s.b.post, f"/transfers/{t['id']}/start/", {"expected_version": t["version"]})
    check(early.status_code == 409 and early.json().get("code") == "not_accepted",
          "the sender cannot start before the recipient accepts", show(early))

    seen = await th(r.b.get, f"/snapshot/?binding_id={r.binding}")
    listed = [x for x in seen.json().get("transfers", []) if x["id"] == t["id"]]
    check(bool(listed) and listed[0]["warning"] is None,
          "the recipient sees the offer in their snapshot, with no warning", listed[:1])
    stranger = await th(by.b.get, f"/transfers/{t['id']}/")
    check(stranger.status_code == 404, "the bystander cannot read it", stranger.status_code)
    steal = await th(by.b.post, f"/transfers/{t['id']}/decision/",
                     {"accept": True, "expected_version": t["version"]})
    check(steal.status_code == 404, "the bystander cannot accept it", steal.status_code)

    a = await th(r.b.post, f"/transfers/{t['id']}/decision/",
                 {"accept": True, "expected_version": t["version"]})
    check(a.status_code == 200 and a.json()["state"] == "accepted", "the recipient accepted", show(a))
    st = await th(s.b.post, f"/transfers/{t['id']}/start/", {"expected_version": a.json()["version"]})
    check(st.status_code == 200, "the sender started it", show(st))
    sb = st.json()
    check(sb["destination_identity"] == r.identity and sb["stream_id"] == t["id"]
          and sb["topic"] == TOPIC, "start named exactly the recipient, this stream and topic")
    fake_receipt = await th(s.b.post, f"/transfers/{t['id']}/receipt/", {
        "expected_version": sb["transfer"]["version"], "bytes_received": len(data),
        "sha256": hashlib.sha256(data).hexdigest(), "result": "verified"})
    check(fake_receipt.status_code == 404, "the sender cannot declare it received",
          fake_receipt.status_code)

    t_send = time.time()
    sent, _ = await send(sb, data)
    check(await wait_for(lambda: t["id"] in verdicts),
          "the recipient got the stream and reported", verdicts.get(t["id"]))
    took = time.time() - t_send
    check(verdicts.get(t["id"]) == "received", "the server recorded it as received",
          f"{verdicts.get(t['id'])}, {sent} bytes in {took:.2f}s")
    check(not any(x["id"] == t["id"] for x in by.streams),
          "the bystander's participant never received a byte of it", len(by.streams))
    final = (await th(s.b.get, f"/transfers/{t['id']}/")).json()
    check(final["state"] == "received" and final["completed_at"],
          "the sender sees 'received' only after the recipient's receipt", final["state"])

    # ── 2. Bytes that are not the ones offered ─────────────────────────────
    data2 = os.urandom(512 * 1024)
    o2 = (await offer(data2, "photo.png", "image/png")).json()
    a2 = (await th(r.b.post, f"/transfers/{o2['id']}/decision/",
                   {"accept": True, "expected_version": o2["version"]})).json()
    sb2 = (await th(s.b.post, f"/transfers/{o2['id']}/start/",
                    {"expected_version": a2["version"]})).json()
    tampered = bytearray(data2)
    tampered[1000] ^= 0xFF
    await send(sb2, bytes(tampered))
    await wait_for(lambda: o2["id"] in verdicts)
    t2 = (await th(s.b.get, f"/transfers/{o2['id']}/")).json()
    check(t2["state"] == "failed" and t2["reason"] == "hash_mismatch",
          "altered bytes end the transfer failed, even when reported 'verified'",
          (t2["state"], t2["reason"]))

    # ── 3. A stream nobody accepted ────────────────────────────────────────
    before = len(r.streams)
    w = await s.room.local_participant.stream_bytes(
        "surprise.exe", total_size=4096, attributes={"v": "1", "transfer_id": t["id"],
                                                     "sha256": "0" * 64, "attempt": "1"},
        destination_identities=[r.identity], topic=TOPIC)
    await w.write(os.urandom(4096))
    await w.aclose()
    await wait_for(lambda: len(r.streams) > before, 10)
    unsolicited = r.streams[-1]["id"] if len(r.streams) > before else None
    await wait_for(lambda: f"discarded:{unsolicited}" in verdicts, 5)
    check(unsolicited is not None and f"discarded:{unsolicited}" in verdicts
          and verdicts.get(t["id"]) == "received"
          and (await th(r.b.get, f"/transfers/{t['id']}/")).json()["state"] == "received",
          "a stream reusing a finished transfer's id is discarded; the record is unchanged")

    # ── 4. Cancelled part-way; the late verdict changes nothing ────────────
    data4 = os.urandom(MAX)
    o4 = (await offer(data4, "lecture.pdf")).json()
    a4 = (await th(r.b.post, f"/transfers/{o4['id']}/decision/",
                   {"accept": True, "expected_version": o4["version"]})).json()
    sb4 = (await th(s.b.post, f"/transfers/{o4['id']}/start/",
                    {"expected_version": a4["version"]})).json()
    cancel_after[o4["id"]] = 2 * 1024 * 1024
    sent4, stopped4 = await send(sb4, data4, poll_every=8, pace=0.01)
    await wait_for(lambda: o4["id"] in verdicts)
    check(verdicts.get(o4["id"] + ":cancel") == 200, "the recipient cancelled part-way",
          verdicts.get(o4["id"]))
    check(stopped4 == "cancelled" and sent4 < len(data4),
          "the sender stopped producing once it saw the cancel",
          f"sent {sent4} of {len(data4)}")
    late = await th(r.b.post, f"/transfers/{o4['id']}/receipt/", {
        "expected_version": sb4["transfer"]["version"], "bytes_received": len(data4),
        "sha256": hashlib.sha256(data4).hexdigest(), "result": "verified"})
    t4 = (await th(s.b.get, f"/transfers/{o4['id']}/")).json()
    check(late.status_code == 409 and t4["state"] == "cancelled",
          "a full, correct receipt after the cancel does not revive it", (late.status_code, t4["state"]))

    # ── 5. Limits and warnings ─────────────────────────────────────────────
    big = await th(s.b.post, "/transfers/", {
        "sender_binding_id": s.binding, "recipient_binding_id": r.binding, "name": "big.bin",
        "size_bytes": MAX + 1, "sha256": "c" * 64, "mode": "realtime"})
    check(big.status_code == 413, "10 MiB + 1 byte is refused", big.status_code)
    exe = await offer(os.urandom(2048), "setup.exe", "application/x-msdownload")
    check(exe.status_code == 201 and exe.json()["warning"]["kind"] == "executable",
          "an executable is allowed, carrying a warning for the recipient",
          exe.json().get("warning"))
    await th(s.b.post, f"/transfers/{exe.json()['id']}/cancel/", {"reason": "user_cancel"})

    # ── 6. The backend never held a byte ───────────────────────────────────
    total_sent = sum(p.sent_body_bytes for p in (s, r, by))
    moved = len(data) + len(data2) + sent4
    check(total_sent < 64 * 1024,
          "every request body the three browsers sent Django totals under 64 KiB",
          f"{total_sent} bytes of API traffic for {moved} bytes of file")
    db = os.environ.get("E2E_DB")
    if db and os.path.exists(db):
        raw = b""
        for path in (db, db + "-wal"):
            if os.path.exists(path):
                raw += open(path, "rb").read()
        check(marker not in raw and marker.hex().encode() not in raw,
              "the first file's opening bytes appear nowhere in the database", f"{len(raw)} bytes scanned")
    else:
        log("E2E_DB not set: database scan skipped")

    # ── 7. A flood of offers is cut off ────────────────────────────────────
    # Five offers per minute per sender (and per recipient). How many this
    # minute already used depends on timing, so offer until refused: the 429
    # must come within six tries.
    codes = []
    for i in range(6):
        res = await offer(os.urandom(256), f"flood{i}.txt", "text/plain")
        codes.append(res.status_code)
        if res.status_code == 201:
            await th(s.b.post, f"/transfers/{res.json()['id']}/cancel/", {"reason": "user_cancel"})
        if res.status_code == 429:
            break
    check(codes[-1] == 429 and all(c == 201 for c in codes[:-1]),
          "a burst of offers is refused 429 before a sixth gets through this minute", codes)

    # ── 8. Leaving fails what was in flight ────────────────────────────────
    wait = 61 - (time.time() % 60)
    log(f"waiting {wait:.0f}s for the next rate-limit minute")
    await asyncio.sleep(wait)
    res7 = await offer(os.urandom(1024), "left.pdf")
    check(res7.status_code == 201, "a new minute takes offers again", res7.status_code)
    o7 = res7.json()
    gone = await th(r.b.post, f"/bindings/{r.binding}/", None, "DELETE")
    t7 = (await th(s.b.get, f"/transfers/{o7['id']}/")).json()
    check(gone.status_code == 204 and t7["state"] == "failed" and t7["reason"] == "disconnected",
          "the recipient leaving fails their pending offer", (gone.status_code, t7["state"], t7["reason"]))

    stop.set()
    await asyncio.gather(*beats, return_exceptions=True)
    for p in (s, r, by):
        await p.room.disconnect()

    failed = [d for ok, d in checks if not ok]
    print("\nALL CHECKS PASSED (%d)" % len(checks) if not failed
          else "\nFAILED: %d of %d\n" % (len(failed), len(checks)) + "\n".join(f"  - {d}" for d in failed))
    return 0 if not failed else 1


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except Exception as exc:
        print(f"RUN ERROR: {exc}")
        sys.exit(1)
