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
# participates in escalation (reason=absent in the marker file). Outbound
# notification of escalation beyond marker+log is out of minimal scope.
# The script itself ships through the deploy chain (server_deploy.py
# syncs it to the host + sha-verifies — the repo copy and the on-host
# copy can no longer drift).
set -u

CONTAINER="${VDB_WATCH_CONTAINER:-vllm-dashboard}"
STATE="${VDB_WATCH_STATE:-$HOME/.vdb-health-watch.state}"
ESCALATE="${VDB_WATCH_ESCALATE:-$HOME/.vdb-health-watch.escalated}"
THRESHOLD="${VDB_WATCH_THRESHOLD:-10}"
NOW="$(date '+%F %T')"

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
  fi
else
  # healthy — reset the streak; clear the marker.
  if [ "$COUNT" -gt 0 ]; then
    echo "$NOW $CONTAINER recovered (after streak $COUNT)"
    echo "0" > "$STATE"
    rm -f "$ESCALATE"
  fi
fi
