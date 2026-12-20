#!/usr/bin/env bash
# Upgrade check: build the schema with OLD_REF (default: latest stable tag), insert dirty rows, start NEW_REF
# (default: HEAD) on the same database and check that it boots, migrates, keeps every row and runs the scheduler.
# Usage: tools/upgrade_check.sh sqlite|postgres|mysql   (mysql also covers MariaDB)
# Env: OLD_REF NEW_REF; PY (python with api_service/requirements.txt installed, default python3);
#      DB_HOST DB_PORT DB_USER DB_PASSWORD DB_NAME (the user must be able to drop/create the database; not for sqlite).
#      VENV_DIR (cache of the virtualenvs, default ~/.cache/venvs/suggestarr-upgrade-check, one per requirements.txt hash).
# shortcut: runs both versions from source (git worktrees), not from the Docker images; each ref gets its own venv built
#   from its own api_service/requirements.txt (they differ: httpx vs httpx2). Needs network for pip on a cold cache.
set -euo pipefail
export DB_TYPE=${1:?usage: $0 sqlite|postgres|mysql}
cd "$(git rev-parse --show-toplevel)"
OLD_REF=${OLD_REF:-$(git tag --list 'v[0-9]*' --sort=-v:refname | grep -v -- '-' | head -1)}
NEW_REF=${NEW_REF:-HEAD}
VENV_DIR=${VENV_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/venvs/suggestarr-upgrade-check}; PORT=${APP_PORT:-5099}
W=$(mktemp -d); export SEED_IDS=$W/seed_ids
export DB_NAME=${DB_NAME:-$([ "$DB_TYPE" = sqlite ] && echo "$W/requests.db" || echo sa_upgrade)}
venv() { # $1 = worktree: echo the python of a venv built from its requirements.txt (cached by hash)
  local v; v=$VENV_DIR/$(sha256sum "$W/$1/api_service/requirements.txt" | cut -c1-16)
  if [ ! -x "$v/bin/python" ]; then
    if command -v uv >/dev/null; then  # uv works where python3-venv/ensurepip is missing
      uv venv -q --python "$(command -v python3)" "$v.tmp" && uv pip install -q -p "$v.tmp/bin/python" -r "$W/$1/api_service/requirements.txt"
    else
      python3 -m venv "$v.tmp" && "$v.tmp/bin/pip" install -q -r "$W/$1/api_service/requirements.txt"
    fi && mv "$v.tmp" "$v" || { rm -rf "$v.tmp"; echo "FAIL: venv for $1" >&2; exit 1; }
  fi
  echo "$v/bin/python"
}
helper() { "$PYNEW" -I tools/upgrade_check_db.py "$@"; }
cleanup() { [ -n "${PID:-}" ] && kill "$PID" 2>/dev/null || true; git worktree remove --force "$W/old" "$W/new" 2>/dev/null || true; }
trap cleanup EXIT
echo "upgrade check $DB_TYPE: $OLD_REF -> $NEW_REF"

start() { # $1 = worktree, $2 = its python: write its config, boot the app, wait for the scheduler
  local d=$W/$1; mkdir -p "$d/config/config_files"
  cat > "$d/config/config_files/config.yaml" <<YAML
DB_TYPE: $DB_TYPE
DB_HOST: ${DB_HOST:-127.0.0.1}
DB_PORT: ${DB_PORT:-0}
DB_USER: ${DB_USER:-x}
DB_PASSWORD: ${DB_PASSWORD:-x}
DB_NAME: "$DB_NAME"
YAML
  [ "$DB_TYPE" = sqlite ] && ln -sf "$DB_NAME" "$d/config/config_files/requests.db"
  (cd "$d" && exec env -u SUGGESTARR_DISABLE_BACKGROUND "$2" -m uvicorn api_service.app:asgi_app --port "$PORT" >"$W/$1.log" 2>&1) &
  PID=$!
  for _ in $(seq 90); do
    grep -q "Jobs scheduler initialized" "$W/$1.log" && break
    kill -0 "$PID" 2>/dev/null || { cat "$W/$1.log"; echo "FAIL $1: app exited"; exit 1; }
    sleep 1
  done
  grep -q "Jobs scheduler initialized" "$W/$1.log" || { tail -40 "$W/$1.log"; echo "FAIL $1: scheduler not up after 90s"; exit 1; }
  curl -fsS "http://127.0.0.1:$PORT/api/health/live" >/dev/null || { echo "FAIL $1: /api/health/live"; exit 1; }
}
stop() { kill "$PID"; wait "$PID" 2>/dev/null || true; PID=; }

git worktree add --detach -f "$W/old" "$OLD_REF" >/dev/null
git worktree add --detach -f "$W/new" "$NEW_REF" >/dev/null
[ "$DB_TYPE" = sqlite ] || export DB_PORT=${DB_PORT:?DB_PORT}
PYOLD=$(venv old); PYNEW=$(venv new)
for i in $(seq 60); do helper reset 2>"$W/reset.log" && break; [ "$i" = 60 ] && { cat "$W/reset.log"; echo "FAIL: database not ready"; exit 1; }; sleep 2; done  # server may still be starting
start old "$PYOLD"; stop   # 1. old release creates its schema
helper seed                # 2. dirty rows
start new "$PYNEW"                # 3. new version boots on them
if grep -E "Traceback|migration failed|Migration failed" "$W/new.log" >/dev/null; then
  grep -E -B2 -A8 "Traceback|igration failed" "$W/new.log" | head -40; echo "FAIL: errors in the start log"; exit 1
fi
helper verify
stop
echo "OK $DB_TYPE upgrade $OLD_REF -> $NEW_REF"
