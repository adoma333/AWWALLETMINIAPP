#!/usr/bin/env bash
# Self-repair, run every 5 minutes by aw-wallet-autoheal.timer (installed by update.sh / setup.sh).
#   • disk above 85 % → frees space from things that are always safe to delete (caches, rotated logs, old journal,
#     the frontend's node_modules — the app is built on GitHub now — and old snap revisions). Never touches the
#     database, wallet keys, uploads or backups.
#   • the API or the worker is down → restarts them; nginx down → restarts it.
#   • anything it had to do, or could not fix, becomes an admin alert (admin panel + Telegram).
# Log: journalctl -t aw-autoheal
set -uo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$APP_DIR/.venv/bin/python"
LIMIT="${AW_DISK_LIMIT:-85}"
say() { logger -t aw-autoheal "$*"; echo "$*"; }
alert() {  # best effort: the alert itself needs a little disk space
  sudo -u awwallet -H bash -c "cd '$APP_DIR/backend' && '$PY' -m aw.cli alert \"\$0\" \"\$1\"" "$1" "$2" >/dev/null 2>&1 || true
}
used() { df --output=pcent / | tail -1 | tr -dc '0-9'; }

# ── disk ──
before=$(used)
if [ "$before" -ge "$LIMIT" ]; then
  apt-get clean -qq 2>/dev/null
  journalctl --vacuum-size=100M >/dev/null 2>&1
  find /var/log -type f \( -name '*.gz' -o -name '*.[0-9]' -o -name '*.old' \) -delete 2>/dev/null
  # logs still being written to: keep the last 20 MB of any that grew past 100 MB
  find /var/log -type f -name '*.log' -size +100M -exec sh -c 'tail -c 20M "$1" > "$1.tmp" && cat "$1.tmp" > "$1" && rm -f "$1.tmp"' _ {} \; 2>/dev/null
  rm -rf /root/.cache/pip /root/.npm/_cacache /home/*/.npm/_cacache /home/*/.cache/pip "$APP_DIR/frontend/node_modules/.vite" 2>/dev/null
  [ -f "$APP_DIR/frontend/dist/index.html" ] && rm -rf "$APP_DIR/frontend/node_modules" "$APP_DIR/frontend/dist.old" 2>/dev/null
  find /tmp /var/tmp -xdev -type f -mtime +2 -delete 2>/dev/null
  # docker containers' own logs grow without limit: keep the last 20 MB of any past 100 MB
  find /var/lib/docker/containers -name '*-json.log' -size +100M -exec sh -c 'tail -c 20M "$1" > "$1.tmp" && cat "$1.tmp" > "$1" && rm -f "$1.tmp"' _ {} \; 2>/dev/null
  # snap keeps a second copy of every download in its cache — always safe to drop
  find /var/lib/snapd/cache -type f -delete 2>/dev/null
  command -v snap >/dev/null && snap list --all 2>/dev/null | awk '/disabled/{print $1, $3}' | while read -r n r; do snap remove "$n" --revision="$r" >/dev/null 2>&1; done
  command -v docker >/dev/null && docker image prune -f >/dev/null 2>&1   # dangling layers only; never containers
  after=$(used)
  say "disk was ${before}% → now ${after}%"
  if [ "$after" -ge 95 ]; then
    alert "Server disk is ${after}% full even after automatic cleanup — free space or the wallet will stop. Biggest folders: $(du -xh --max-depth=2 / 2>/dev/null | sort -rh | sed -n '2,5p' | tr '\n' ' ')" error
  elif [ "$before" -ge 95 ]; then
    alert "Server disk was ${before}% full — cleaned automatically to ${after}%." warn
  fi
fi

# ── services ──
PORT="$(grep -E '^AW_PORT=' "$APP_DIR/backend/.env" 2>/dev/null | head -1 | cut -d= -f2)"; PORT="${PORT:-8000}"
if ! curl -fsS -m 10 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
  sleep 15
  if ! curl -fsS -m 10 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
    say "API not answering → restarting"
    systemctl restart aw-wallet
    sleep 10
    if curl -fsS -m 10 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then alert "The wallet API was down and was restarted automatically." warn
    else alert "The wallet API is down and a restart did not help — check: aw-wallet logs" error; fi
  fi
fi
systemctl is-active -q aw-wallet-worker || { say "worker down → restarting"; systemctl restart aw-wallet-worker; alert "The deposit/withdrawal worker was down and was restarted automatically." warn; }
systemctl is-active -q nginx || { say "nginx down → restarting"; systemctl restart nginx; }
exit 0
