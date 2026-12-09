"""A TCP relay in front of LiveKit that can cut the companion's connection on demand.

Used by the `reconnect` round of run.py (WINDOWS_TODO 1.2: "SDK reconnect must end
authority"). The backend hands the app `LIVEKIT_URL`, so pointing that at this relay puts
the app's signalling connection through here; the simulated browsers in run.py keep talking
to LiveKit directly.

Only LiveKit's signalling WebSocket (`GET /rtc...`) is cut. The backend reaches LiveKit's
HTTP API through the same `LIVEKIT_URL` (roster checks on every binding heartbeat), and
cutting that would end the share for an unrelated reason and hide what is being tested.

While the file named by --cut exists: every open /rtc connection is closed and new ones
are refused. Delete the file to let the SDK reconnect.

    python relay.py --listen 7890 --target 7880 --cut work/relay.cut
"""
import argparse
import asyncio
import os
import time

conns = set()  # (writer_a, writer_b) for open /rtc connections


def log(*a):
    print(f"[relay {time.strftime('%H:%M:%S')}]", *a, flush=True)


async def pipe(reader, writer):
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError, asyncio.CancelledError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def handle(cr, cw, target, cut_path, cut_all):
    try:
        first = await asyncio.wait_for(cr.read(65536), 10)
    except Exception:
        cw.close()
        return
    is_rtc = cut_all or first.startswith(b"GET /rtc")
    if is_rtc and os.path.exists(cut_path):
        log("refused a new /rtc connection (cut)")
        cw.close()
        return
    try:
        sr, sw = await asyncio.open_connection("127.0.0.1", target)
    except OSError as e:
        log("target unreachable", e)
        cw.close()
        return
    sw.write(first)
    await sw.drain()
    pair = (cw, sw)
    if is_rtc:
        conns.add(pair)
        if not cut_all:
            log("relaying /rtc", first.split(b"\r\n", 1)[0][:60])
    try:
        await asyncio.gather(pipe(cr, sw), pipe(sr, cw))
    finally:
        conns.discard(pair)


async def watch(cut_path):
    was = False
    while True:
        now = os.path.exists(cut_path)
        if now and not was:
            log(f"CUT: closing {len(conns)} /rtc connection(s)")
            for a, b in list(conns):
                for w in (a, b):
                    try:
                        w.transport.abort()
                    except Exception:
                        pass
            conns.clear()
        elif was and not now:
            log("RESTORED: /rtc connections allowed again")
        was = now
        await asyncio.sleep(0.1)


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen", type=int, default=7890)
    ap.add_argument("--target", type=int, default=7880)
    ap.add_argument("--cut", required=True)
    # --all: cut every connection, not only LiveKit signalling. Used in front of the Django
    # API for the `api_outage` round (the companion's own API traffic only).
    ap.add_argument("--all", action="store_true")
    a = ap.parse_args()
    if os.path.exists(a.cut):
        os.remove(a.cut)
    server = await asyncio.start_server(lambda r, w: handle(r, w, a.target, a.cut, a.all), "127.0.0.1", a.listen)
    log(f"listening on {a.listen} -> {a.target}; cut file {a.cut}")
    async with server:
        await asyncio.gather(server.serve_forever(), watch(a.cut))


if __name__ == "__main__":
    asyncio.run(main())
