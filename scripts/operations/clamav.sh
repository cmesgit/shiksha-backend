#!/usr/bin/env bash
# ClamAV for Shiksha Remote large-file transfers (RC-019).
#
# Owner decision 2026-12-09: INSTALL NOW, RUN LATER. Until the scanner runs,
# files are capped at 10 MB (realtime, browser to browser) and nothing is
# stored on the server. See docs/architecture/shiksha-remote/SCANNER-TODO.md.
#
#   sudo scripts/operations/clamav.sh install             # packages + config, NOTHING started
#   sudo scripts/operations/clamav.sh status              # what is installed / running
#   sudo scripts/operations/clamav.sh enable [--listen IP] # LATER: start it (needs ~1.5 GB free RAM)
#
# 🔴 Why `install` masks the services BEFORE apt runs: Ubuntu's postinst
# starts clamav-freshclam (downloads ~300 MB of signatures) and clamav-daemon
# (loads them into ~1.2 GB of RAM) the moment the packages land. On a box
# with ~0.5 GB free that would push the site's own processes into the OOM
# killer. A masked unit cannot be started by anything, postinst included.
set -euo pipefail

CONF=${CLAMD_CONF:-/etc/clamav/clamd.conf}
UNITS=(clamav-daemon.service clamav-daemon.socket clamav-freshclam.service)

need_root() { [ "$(id -u)" -eq 0 ] || { echo "run with sudo" >&2; exit 1; }; }

# Set "Key value" in clamd.conf, replacing any existing line for Key.
set_opt() {
  local key=$1 value=$2
  if grep -qE "^#?${key}[[:space:]]" "$CONF"; then
    sed -i -E "s|^#?${key}[[:space:]].*|${key} ${value}|" "$CONF"
  else
    echo "${key} ${value}" >> "$CONF"
  fi
}

configure() {
  # Measured 2026-12-09 on clamd 1.5.4 (evidence/rc019-real-infra.md): the
  # default stream cap is exactly 100 MiB = durable_transfer_max_bytes. Give
  # it headroom; a file over the cap fails CLOSED as scan_failed, never
  # half-scanned. Raise this together with the file limit, never alone.
  set_opt StreamMaxLength 110M
  set_opt MaxFileSize 110M
  set_opt MaxScanSize 400M
  set_opt MaxRecursion 16
  set_opt MaxFiles 10000
  set_opt AlertExceedsMax yes      # an archive too big to unpack is NOT "clean"
  set_opt AlertEncrypted yes       # encrypted archives cannot be inspected
  # Without this a signature reload briefly holds TWO databases (~2.4 GB peak).
  # Off: scans pause for under a minute per reload instead; uploads just wait.
  set_opt ConcurrentDatabaseReload no
}

cmd_install() {
  need_root
  for u in "${UNITS[@]}"; do systemctl mask "$u" >/dev/null; done
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    clamav-daemon clamav-freshclam
  configure
  # Belt and braces: if anything started regardless, stop it.
  for u in "${UNITS[@]}"; do systemctl stop "$u" 2>/dev/null || true; done
  echo
  echo "ClamAV installed and configured. NOT running (services masked)."
  echo "Large files stay off; the 10 MB limit applies. To switch on later:"
  echo "  docs/architecture/shiksha-remote/SCANNER-TODO.md"
}

cmd_enable() {
  need_root
  local listen=""
  if [ "${1:-}" = "--listen" ]; then listen=${2:?--listen needs an IP}; fi
  local free_mb
  free_mb=$(awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo)
  if [ "$free_mb" -lt 1500 ]; then
    echo "Only ${free_mb} MB of memory available; clamd needs about 1.5 GB." >&2
    echo "Refusing to start it here (it would starve the site). Use a bigger box." >&2
    exit 1
  fi
  if [ -n "$listen" ]; then
    # A separate scanner box: listen on the PRIVATE interface only. Never a
    # public address — clamd has no authentication.
    set_opt TCPSocket 3310
    set_opt TCPAddr "$listen"
  fi
  for u in "${UNITS[@]}"; do systemctl unmask "$u" >/dev/null; done
  systemctl enable --now clamav-freshclam.service
  echo "Waiting for the first signature download…"
  for _ in $(seq 1 60); do
    ls /var/lib/clamav/*.c[lv]d >/dev/null 2>&1 && break
    sleep 10
  done
  systemctl enable --now clamav-daemon.service
  echo "clamd started. Set on the app box, then restart the app:"
  if [ -n "$listen" ]; then
    echo "  COLLAB_CLAMD_ADDRESS=tcp://${listen}:3310"
  else
    echo "  COLLAB_CLAMD_ADDRESS=unix:///run/clamav/clamd.ctl"
  fi
}

cmd_status() {
  dpkg -s clamav-daemon >/dev/null 2>&1 && echo "installed: yes ($(dpkg-query -W -f='${Version}' clamav-daemon))" \
    || echo "installed: no"
  for u in "${UNITS[@]}"; do
    printf '%-28s %s / %s\n' "$u" "$(systemctl is-enabled "$u" 2>/dev/null || true)" \
      "$(systemctl show -p SubState --value "$u" 2>/dev/null || true)"
  done
  [ -f "$CONF" ] && grep -E "^(StreamMaxLength|ConcurrentDatabaseReload|TCPSocket|TCPAddr|LocalSocket) " "$CONF" || true
}

case "${1:-}" in
  install) cmd_install ;;
  enable) shift; cmd_enable "$@" ;;
  status) cmd_status ;;
  *) sed -n '2,12p' "$0"; exit 2 ;;
esac
