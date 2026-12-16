#!/bin/sh
# Start the API, then the UI, in one container.
#
# The UI is a thin HTTP client over the API and must stay one: the brief requires the
# questionnaire to reach the agents through a backend. Single-container hosts (Hugging Face
# Spaces, Render free tier) expose exactly one port, so uvicorn binds loopback and only
# Streamlit is published.
set -eu

API_PORT="${API_PORT:-8000}"
PORT="${PORT:-7860}"          # Spaces defaults to 7860; Render injects its own.

uvicorn dinewise.api.main:app \
    --host 127.0.0.1 --port "${API_PORT}" --workers 1 &
api_pid=$!

# Fail fast and loudly. A container that serves a UI whose backend never came up looks
# healthy and answers every request with an error.
i=0
until python -c "
import sys, urllib.request
sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:${API_PORT}/api/health', timeout=2).status == 200 else 1)
" 2>/dev/null; do
    i=$((i + 1))
    if [ "$i" -ge 60 ]; then
        echo "api did not become healthy on :${API_PORT} after 60s" >&2
        kill "$api_pid" 2>/dev/null || true
        exit 1
    fi
    if ! kill -0 "$api_pid" 2>/dev/null; then
        echo "api exited during startup" >&2
        wait "$api_pid"
        exit 1
    fi
    sleep 1
done
echo "api healthy on :${API_PORT}"

streamlit run ui/app.py --server.address 0.0.0.0 --server.port "${PORT}" &
ui_pid=$!

trap 'kill "$api_pid" "$ui_pid" 2>/dev/null || true' TERM INT

# Polled rather than `wait -n`, which is not POSIX and is unavailable in dash, the /bin/sh
# of the debian-slim base. If either process exits, take the container down: a UI served
# over a dead backend looks healthy and answers every request with an error.
while kill -0 "$api_pid" 2>/dev/null && kill -0 "$ui_pid" 2>/dev/null; do
    sleep 2
done
kill -0 "$api_pid" 2>/dev/null || echo "api exited" >&2
kill -0 "$ui_pid" 2>/dev/null || echo "ui exited" >&2
kill "$api_pid" "$ui_pid" 2>/dev/null || true
wait || true
