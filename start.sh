#!/bin/bash
set -euo pipefail

cd "$(dirname "$0")"

echo "========================================"
echo "  vLLM-Dashboard"
echo "========================================"

envFile=".env"
apiHost="0.0.0.0"
apiPort=5174
if [ -f "$envFile" ]; then
    apiHost=$(grep -E '^[[:space:]]*API_HOST[[:space:]]*=' "$envFile" | head -n1 | cut -d= -f2- | tr -d '[:space:]' || true)
    apiPort=$(grep -E '^[[:space:]]*API_PORT[[:space:]]*=' "$envFile" | head -n1 | cut -d= -f2- | tr -d '[:space:]' || true)
    [ -n "$apiHost" ] || apiHost="0.0.0.0"
    case "$apiPort" in (*[!0-9]*|"") apiPort=5174;; esac
fi

# Audit 2026-11-04 D-34 extension: the dev/native uvicorn path used to BYPASS
# main()'s open-auth fail-fast (zero signal, keyless start). Enforce the SAME
# explicit confirmation here, reading the key/confirm exactly the way the
# backend does (env vars win over .env — settings.py env_file=".env").
apiKey="${VLLM_DASHBOARD_API_KEY:-${API_KEY:-}}"
allowOpenAuth="${DEPLOY_ALLOW_OPEN_AUTH:-}"
if [ -f "$envFile" ]; then
    if [ -z "$apiKey" ]; then
        apiKey=$(grep -E '^[[:space:]]*(VLLM_DASHBOARD_API_KEY|API_KEY)[[:space:]]*=' "$envFile" | head -n1 | cut -d= -f2- | tr -d '[:space:]"' || true)
    fi
    if [ "$allowOpenAuth" != "1" ]; then
        allowOpenAuth=$(grep -E '^[[:space:]]*DEPLOY_ALLOW_OPEN_AUTH[[:space:]]*=' "$envFile" | head -n1 | cut -d= -f2- | tr -d '[:space:]"' || true)
    fi
fi
if [ -z "$apiKey" ] && [ "$allowOpenAuth" != "1" ]; then
    echo "========================================"
    echo "  REFUSING TO START: no API key and DEPLOY_ALLOW_OPEN_AUTH is not \"1\""
    echo "  (audit 2026-11-04 D-34 extension — the dev/native path used to start"
    echo "   keyless with zero signal; the production path already enforces this)"
    echo "  Two ways out:"
    echo "   1) set a key:         API_KEY=<key>            in .env (recommended)"
    echo "   2) confirm open auth: DEPLOY_ALLOW_OPEN_AUTH=1 in .env (trusted intranet only)"
    echo "========================================"
    exit 1
fi
if [ -z "$apiKey" ]; then
    echo "  WARNING: starting WITHOUT an API key — DEPLOY_ALLOW_OPEN_AUTH=1 confirms open auth (audit 2026-11-04 D-34)"
fi

pythonExe="python3"
venvPython="venv/bin/python"
if [ -x "$venvPython" ]; then pythonExe="$venvPython"; fi

# A process on our ports is only ours if its command line matches the
# dashboard backend (uvicorn backend.main:app) or a vite dev server under
# this project directory. Anything else is left untouched.
is_ours() {
    local args owner
    args=$(ps -p "$1" -o args= 2>/dev/null) || return 1
    # Audit 2026-11-04 D-35: multi-user hosts — the *vLLM-Dashboard*vite*
    # pattern also matched ANOTHER user's same-named checkout; require the
    # process owner to be the invoking user before treating it as ours.
    owner=$(ps -p "$1" -o user= 2>/dev/null | tr -d '[:space:]') || return 1
    [ "$owner" = "$(id -un)" ] || return 1
    case "$args" in
        *backend.main:app*) return 0 ;;
        *"$PWD"*vite*) return 0 ;;
        *vLLM-Dashboard*vite*) return 0 ;;
        *) return 1 ;;
    esac
}

echo ""
echo "Cleaning up old vLLM-Dashboard processes..."
echo "  (only processes whose command line matches this project are killed; other services on these ports are left running)"
if command -v lsof &> /dev/null; then
    for port in 5173 "$apiPort"; do
        pids=$(lsof -ti tcp:"$port" -sTCP:LISTEN 2>/dev/null | sort -u || true)
        for pid in $pids; do
            if is_ours "$pid"; then
                kill -9 "$pid" 2>/dev/null || true
                echo "  Killed PID $pid (port $port)"
            else
                echo "  Skipping PID $pid (port $port): not a vLLM-Dashboard process"
            fi
        done
    done
else
    echo "  lsof not found, skipping port cleanup"
fi
sleep 1

echo ""
echo "[1/2] Backend (port $apiPort)..."
uvicornArgs=(-m uvicorn backend.main:app --host "$apiHost" --port "$apiPort")
if [ "${VLLM_DASHBOARD_DEV:-}" = "1" ]; then
    uvicornArgs+=(--reload)
    echo "  (dev mode: --reload enabled)"
fi
"$pythonExe" "${uvicornArgs[@]}" &
backendPid=$!
echo "  PID: $backendPid"

printf "  Waiting..."
ready=false
backend_dead=false
deadline=$((SECONDS + 20))
while [ $SECONDS -lt $deadline ]; do
    if kill -0 "$backendPid" 2>/dev/null; then
        if (exec 3<>"/dev/tcp/127.0.0.1/$apiPort") 2>/dev/null; then
            ready=true
            break
        fi
    else
        wait "$backendPid" || true
        echo ""
        backend_dead=true
        break
    fi
    printf "."
    sleep 1
done
echo ""
# Audit 2026-10-23 E-11: a DEAD backend (process exited) is not the same
# as a slow one (port not listening yet) — starting the frontend against
# a dead API and printing the "Started" banner hid the real failure.
if [ "$backend_dead" = true ]; then
    echo "========================================"
    echo "  ERROR: Backend process exited unexpectedly"
    echo "  (the port may already be taken, or the backend crashed at startup)"
    echo "  Check: lsof -ti tcp:$apiPort  —  or run '$pythonExe -m uvicorn backend.main:app --host $apiHost --port $apiPort' in the foreground for the traceback"
    echo "  The frontend is NOT started."
    echo "========================================"
    exit 1
fi
if [ "$ready" != true ]; then
    # Audit 2026-11-04 D-35: "Timeout, continue anyway" used to start the
    # frontend against an API that never opened its port, with no follow-up
    # signal. Poll 50 more seconds (10 x 5s); if the backend still does not
    # listen, fail out explicitly instead of continuing with a broken pair.
    echo "  Backend not ready after 20s — extending (up to 50s more)..."
    extendedDeadline=$((SECONDS + 50))
    while [ $SECONDS -lt $extendedDeadline ]; do
        if kill -0 "$backendPid" 2>/dev/null; then
            if (exec 3<>"/dev/tcp/127.0.0.1/$apiPort") 2>/dev/null; then
                ready=true
                break
            fi
        else
            break
        fi
        sleep 5
    done
fi
if [ "$ready" = true ]; then
    echo "  OK"
else
    echo "========================================"
    if kill -0 "$backendPid" 2>/dev/null; then
        echo "  ERROR: backend still not listening after ~70s (process alive but port closed)"
    else
        echo "  ERROR: backend process died during the startup wait"
    fi
    echo "  The frontend is NOT started. Run in the foreground for the traceback:"
    echo "  $pythonExe -m uvicorn backend.main:app --host $apiHost --port $apiPort"
    echo "========================================"
    kill "$backendPid" 2>/dev/null || true
    exit 1
fi

echo ""
echo "[2/2] Frontend (port 5173)..."
if ! command -v npm &> /dev/null; then
    echo "  ERROR: npm not found on PATH. Install Node.js 18+ first: https://nodejs.org/"
    echo "  Frontend will not start (backend on port $apiPort keeps running). Re-run this script after installing Node.js"
    exit 1
fi
# Audit 2026-11-04 D-45: node_modules that is STALE (package-lock.json newer
# than the install — a dependency update) used to be skipped, causing
# runtime "Cannot find module". `npm ci` (never rewrites the lock — unlike
# the old `npm install`, which was a lock-drift source) runs when
# node_modules is missing OR the lock file is newer than it.
if [ ! -d "frontend/node_modules" ]; then
    echo "  frontend/node_modules not found, running npm ci first..."
    (cd frontend && npm ci)
    echo "  npm ci done"
elif [ frontend/package-lock.json -nt frontend/node_modules ]; then
    echo "  package-lock.json is newer than node_modules — reinstalling (npm ci)..."
    (cd frontend && npm ci)
    echo "  npm ci done (dependencies changed since last install)"
else
    echo "  frontend/node_modules up to date (skipping install)"
fi
(cd frontend && npm run dev) &
frontendPid=$!
echo "  PID: $frontendPid"

echo ""
echo "========================================"
echo "  Started"
echo "========================================"
echo ""
echo "  Backend:  http://localhost:$apiPort"
echo "  Frontend: http://localhost:5173"
echo "  API Docs: http://localhost:$apiPort/docs"
echo ""
if [[ -t 0 ]]; then
    echo "  Press Enter to stop all services..."
    read -r || true
else
    # Audit 2026-11-04 D-35: with non-interactive stdin (CI, cron, nested
    # scripts) `read -r` failed immediately and the script killed the
    # services it had just started — exit code 0, caller unaware. Stay
    # resident instead; the backend dying IS the stop signal.
    echo "  Non-interactive stdin — running in the foreground until the backend exits."
    wait "$backendPid" || true
    echo "  Backend exited — stopping frontend."
fi

echo ""
echo "Stopping..."

kill_tree() {
    local pid=$1
    local children
    children=$(pgrep -P "$pid" 2>/dev/null || true)
    for child in $children; do
        kill_tree "$child"
    done
    if kill "$pid" 2>/dev/null; then
        echo "  Stopped PID $pid"
    fi
}

kill_tree "$backendPid"

kill_tree "$frontendPid"

if command -v lsof &> /dev/null; then
    for procId in $(lsof -ti tcp:5173 -sTCP:LISTEN 2>/dev/null | sort -u); do
        if is_ours "$procId" && kill -9 "$procId" 2>/dev/null; then
            echo "  Stopped node PID $procId (port 5173)"
        fi
    done
fi

echo "Stopped"
