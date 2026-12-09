#!/bin/bash
# vllm-dashboard unhealthy watcher (audit 2026-10-20 P2-18).
# Docker --restart only covers the EXITED case; a hung-but-alive main
# process stays unhealthy without being restarted. The container's
# HEALTHCHECK (30s interval, 3 retries) marks it unhealthy first, so this
# restart targets a confirmed dead endpoint, not a transient blip.
# Installed on the production host as /home/uforce/bin/vdb-health-watch.sh
# with a per-minute crontab entry (output -> ~/.vdb-health-watch.log).
# Audit 2026-11-04 D-42: consecutive-failure counter + escalation marker —
# a crash-looping container used to produce one SILENT log line per
# minute forever ("unavailable for 2h" looked identical to "unavailable
# for 2min"). Now a state file counts consecutive unhealthy ticks; at
# >= THRESHOLD (default 10 = ten minutes) the watcher writes
# ~/.vdb-health-watch.escalated (the ops signal) and logs an ESCALATED
# line. Recovery resets the streak and clears the marker.
# Audit 2026-11-26 O-04: "container absent" (docker inspect fails) used to
# fall into the healthy else-branch and silently reset the streak — in the
# ROLLBACK_IMPOSSIBLE terminal state (no container) the last automated
# defense line stayed blind forever. Absent now counts as down and
# participates in escalation (reason=absent in the marker file).
# Audit 2026-12-09 O-04 follow-up: best-effort outbound webhook. The
# marker file + ESCALATED log line only reach someone who reads the target
# host, and in the worst terminal state (container absent) the panel API
# itself is unreachable — so "notify via the panel" can never be the
# channel. Configure a webhook URL either as env VDB_WATCH_WEBHOOK or as
# the first line of ~/.vdb-health-watch.webhook (a config FILE, so it
# survives the deploy chain re-syncing this script). The watcher then
# POSTs {"event","host","container","reason","streak","since","ts"} on
# ESCALATED and on recovery (curl -sf, short timeout). Best-effort by
# design: a webhook failure only logs, never blocks the watcher or affects
# the streak counters. UNCONFIGURED = exactly today's behavior. LIMITATION:
# with the panel container absent and no webhook set there is NO
# out-of-band channel at all — the signals stay on this host only.
# The script itself ships through the deploy chain (server_deploy.py
# syncs it to the host + sha-verifies — the repo copy and the on-host
# copy can no longer drift).
set -u

CONTAINER="${VDB_WATCH_CONTAINER:-vllm-dashboard}"
STATE="${VDB_WATCH_STATE:-$HOME/.vdb-health-watch.state}"
ESCALATE="${VDB_WATCH_ESCALATE:-$HOME/.vdb-health-watch.escalated}"
THRESHOLD="${VDB_WATCH_THRESHOLD:-10}"
NOW="$(date '+%F %T')"

# Outbound escalation/recovery notification (audit 2026-12-09 O-04
# follow-up). Env var wins; otherwise a config file the operator lands on
# the target host once (it is NOT touched by script re-syncs).
WEBHOOK="${VDB_WATCH_WEBHOOK:-}"
WEBHOOK_FILE="${VDB_WATCH_WEBHOOK_FILE:-$HOME/.vdb-health-watch.webhook}"
if [ -z "$WEBHOOK" ] && [ -f "$WEBHOOK_FILE" ]; then
  WEBHOOK="$(head -n1 "$WEBHOOK_FILE" 2>/dev/null | tr -d ' \r' || true)"
fi
WEBHOOK_TIMEOUT="${VDB_WATCH_WEBHOOK_TIMEOUT:-5}"

notify_webhook() {
  # $1=event (escalated|recovered), $2=reason, $3=streak, $4=since.
  # Best-effort: no webhook configured -> no-op; curl failure -> one log
  # line, return 0. Must never alter counters or watcher logic.
  [ -n "$WEBHOOK" ] || return 0
  local host payload
  host="$(hostname 2>/dev/null || echo unknown)"
  payload="$(printf '{"event":"%s","host":"%s","container":"%s","reason":"%s","streak":%s,"since":"%s","ts":"%s"}' \
    "$1" "$host" "$CONTAINER" "$2" "$3" "$4" "$NOW")"
  if curl -sf -m "$WEBHOOK_TIMEOUT" -X POST -H 'Content-Type: application/json' \
        -d "$payload" "$WEBHOOK" >/dev/null; then
    echo "$NOW webhook $1 notification sent ($CONTAINER)"
  else
    echo "$NOW WARNING: webhook $1 notification failed (non-fatal; streak unaffected)"
  fi
  return 0
}

# State file: line 1 = consecutive unhealthy count, line 2 = streak start.
COUNT=0
if [ -f "$STATE" ]; then
  COUNT="$(sed -n 1p "$STATE" 2>/dev/null | grep -E '^[0-9]+$' || true)"
  [ -n "$COUNT" ] || COUNT=0
fi

STATUS="$(docker inspect --format '{{.State.Health.Status}}' "$CONTAINER" 2>/dev/null || echo "")"
if [ "$STATUS" = "unhealthy" ] || [ -z "$STATUS" ]; then
  # Audit 2026-11-26 O-04: empty STATUS means docker inspect failed — the
  # container is ABSENT (never started / removed / ROLLBACK_IMPOSSIBLE) or
  # the daemon is unreachable. Both count toward the down streak now; only
  # an explicitly "healthy" status resets it.
  if [ -z "$STATUS" ]; then
    REASON="absent"
  else
    REASON="unhealthy"
  fi
  COUNT=$((COUNT + 1))
  if [ "$COUNT" -eq 1 ]; then
    STREAK_START="$NOW"
  elif [ -f "$STATE" ]; then
    STREAK_START="$(sed -n 2p "$STATE" 2>/dev/null || echo "$NOW")"
  else
    STREAK_START="$NOW"
  fi
  printf '%s\n%s\n' "$COUNT" "$STREAK_START" > "$STATE"
  # A restart can only rescue an existing (unhealthy) container; for an
  # absent one it fails by definition — don't even try, just say so.
  if [ "$REASON" = "unhealthy" ] && docker restart "$CONTAINER" >/dev/null 2>&1; then
    echo "$NOW $CONTAINER was unhealthy (streak $COUNT, since $STREAK_START) — restarted"
  elif [ "$REASON" = "unhealthy" ]; then
    echo "$NOW $CONTAINER was unhealthy (streak $COUNT, since $STREAK_START) — restart FAILED"
  else
    echo "$NOW $CONTAINER is ABSENT (streak $COUNT, since $STREAK_START) — no container to restart; deploy state or image is gone"
  fi
  if [ "$COUNT" -ge "$THRESHOLD" ]; then
    {
      echo "count=$COUNT"
      echo "reason=$REASON"
      echo "since=$STREAK_START"
      echo "at=$NOW"
    } > "$ESCALATE"
    echo "$NOW ESCALATED: $COUNT consecutive $REASON (>= $THRESHOLD) — $CONTAINER has been down for >= $THRESHOLD minutes; see $ESCALATE"
    notify_webhook "escalated" "$REASON" "$COUNT" "$STREAK_START"
  fi
else
  # healthy — reset the streak; clear the marker.
  if [ "$COUNT" -gt 0 ]; then
    # Read the streak start BEFORE the state file is reset (best-effort
    # payload field; empty falls back to now).
    RS="$(sed -n 2p "$STATE" 2>/dev/null || echo "$NOW")"
    echo "$NOW $CONTAINER recovered (after streak $COUNT)"
    echo "0" > "$STATE"
    rm -f "$ESCALATE"
    notify_webhook "recovered" "healthy" "$COUNT" "${RS:-$NOW}"
  fi
fi
