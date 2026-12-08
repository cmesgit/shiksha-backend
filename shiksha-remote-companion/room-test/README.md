# Real-room test harness

A round trip through a **real LiveKit server**: a companion and a controller in one room.
It exists because everything else in this repository was tested against fakes, loopback
sockets or a single machine. This is the first thing that exercises the companion's room
code (`join`, `publish_screen`, the event pump `run`, directed status) against the real
SFU, and it answers the questions the unit tests cannot:

* does the screen track actually publish, and does a controller **receive and decode** it
  (LiveKit subscription)?
* does the companion, joined with auto-subscribe off, stay subscribed to **no one's** media,
  even a participant who is publishing?
* does a controller's input, sent as real data packets, reach the adapter **through the
  gate**, and does the same input from a stranger, or with a stale challenge, not?
* is status **directed** (a bystander receives none)?
* after the owner's Stop, is the controller told, is injection finished, and is the server
  notified to revoke?

## It runs on Linux (and Windows, macOS) with no Windows code

It uses only the `core`, `transport` and `livekit` crates. The "screen" is a synthetic
moving picture; the backend's tokens are minted locally with the dev key. Nothing here
needs the Windows adapter, dialogs, hotkey or capture.

## Run it

### Ubuntu, with Docker (recommended)

```bash
# Rust, and the native packages the LiveKit/WebRTC crates link against.
# (From the LiveKit Rust SDK's documentation, not verified here: if the build asks for
#  another library, install it.)
sudo apt install -y build-essential pkg-config libssl-dev libclang-dev libx11-dev libgl1-mesa-dev libxext-dev

cd shiksha-remote-companion
./room-test/run.sh
```

`run.sh` starts `livekit/livekit-server --dev` (host networking, key `devkey`, secret
`secret`), waits for it, runs the harness, then stops the server. The exit code is the
harness's: `0` all passed, `1` a check failed, `2` could not even join.

### Without Docker

Start any LiveKit server yourself, then:

```bash
LIVEKIT_URL=ws://127.0.0.1:7880 LIVEKIT_API_KEY=devkey LIVEKIT_API_SECRET=secret \
  cargo run -p shiksha-companion-livekit --features testkit --example room_harness
```

On Windows use `room-test/run.ps1 -Server C:\path\to\livekit-server.exe`.

### Just the tokens

```bash
cargo run -p shiksha-companion-livekit --features testkit --example mint_token -- \
    companion my-room rcdev_hb-1
```

LiveKit's own Python verifier accepts these (checked 2026-12-01): identity, room, grants and
the companion's screen-only publish restriction all read back correctly, and a wrong secret is
refused.

## What a run looks like

```
room harness-1a2b3c4d on ws://127.0.0.1:7880
PASS  controller joined  (PA_...)
PASS  companion joined under its own identity, in the approved room  (PA_...)
PASS  screen track published  (TR_...)
PASS  the core accepted the activation
...
PASS  controller subscribed to the companion's screen track
PASS  the controller decoded real frames of the screen  (38 frames, 640x360)
PASS  the companion subscribed to no one's media
...
ALL CHECKS PASSED
```

## Status: it has run, and passed

First real run: 2026-12-01, Windows 11, `livekit-server` v1.13.11 (official release, SHA-256
checked against the published checksums) in `--dev` mode. After fixing three mistakes **in the
harness** (not the product), it passed all 23 checks four runs in a row, plus once through
`run.ps1` end to end.

What the first runs taught (so the next person is not surprised):

* The controller must **heartbeat from the first moment**. An early version only started after
  ten seconds of other checks; the gate (correctly) ended the grant on heartbeat timeout and
  every later input check failed. A real controller heartbeats at 250 ms from activation.
* A packet that is meant to have **no effect** (a stranger's, or one with an invented
  challenge) must not consume the controller's sequence number, or the gate sees a gap and
  ends the grant, which it should.
* Use **one clock** for the whole run. `Mono` readings from two `SystemClock::new()`
  instances are not comparable, and a fresh one made the second grant's first lease "Late".
* The run is one large `async` function; on Windows it needs a big stack (it runs on a
  64 MB thread) and a hard overall timeout so a hang cannot look like a pass.

The harness has real teeth: each refusal check has a positive twin that goes through the same
path, and the early failures above were genuine detections, not noise.

## What it does NOT test

* The Windows adapter, native dialogs, input hooks, the Stop chord or real screen capture.
* Heartbeat loss and lease expiry against the real clock (covered by the core's tests with a
  fake clock); a good second harness once this one passes.
* The backend: activation and lease claims are built directly, as the gate's own tests do,
  not fetched from Django. (The real-token seam is tested separately in
  `crates/transport/tests/fixtures.rs`.)
* TLS (`wss://`) and a real LiveKit Cloud project. A dev server speaks plain `ws://`.
* Load: one controller, one companion, one bystander.
