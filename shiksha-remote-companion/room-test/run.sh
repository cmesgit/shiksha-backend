#!/usr/bin/env bash
# Start a throwaway LiveKit dev server, run the room harness against it, stop the server.
# Exit code is the harness's: 0 all checks passed, 1 a check failed, 2 could not join.
set -u

here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/.." && pwd)"
export LIVEKIT_URL="${LIVEKIT_URL:-ws://127.0.0.1:7880}"
export LIVEKIT_API_KEY="${LIVEKIT_API_KEY:-devkey}"
export LIVEKIT_API_SECRET="${LIVEKIT_API_SECRET:-secret}"

started=0
if [ -z "${SKIP_SERVER:-}" ]; then
  if ! command -v docker >/dev/null 2>&1; then
    echo "docker not found. Start a LiveKit server yourself and re-run with SKIP_SERVER=1." >&2
    exit 3
  fi
  docker compose -f "$here/docker-compose.yml" up -d || exit 3
  started=1
  trap '[ "$started" = 1 ] && docker compose -f "$here/docker-compose.yml" down >/dev/null 2>&1' EXIT

  echo "waiting for the server on 7880..."
  for _ in $(seq 1 40); do
    if (exec 3<>/dev/tcp/127.0.0.1/7880) 2>/dev/null; then ready=1; break; fi
    sleep 0.5
  done
  if [ -z "${ready:-}" ]; then
    echo "the server did not come up. Logs:" >&2
    docker compose -f "$here/docker-compose.yml" logs --tail 30 >&2
    exit 3
  fi
  sleep 1
fi

cd "$root"
cargo run -p shiksha-companion-livekit --features testkit --example room_harness
exit $?
