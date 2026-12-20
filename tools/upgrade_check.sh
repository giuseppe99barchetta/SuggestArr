#!/usr/bin/env bash
# Upgrade check: build the schema with OLD_REF (default: latest stable tag), insert dirty rows, start NEW_REF
# (default: HEAD) on the same database and check that it boots, migrates, keeps every row and runs the scheduler.
# Usage: tools/upgrade_check.sh sqlite|postgres|mysql   (mysql also covers MariaDB)
# Env: OLD_REF NEW_REF; PY (python with api_service/requirements.txt installed, default python3);
#      DB_HOST DB_PORT DB_USER DB_PASSWORD DB_NAME (the user must be able to drop/create the database; not for sqlite).
# shortcut: runs both versions from source (git worktrees), not from the Docker images; same code, same env, no Docker needed
#   locally. Use one dependency set (PY) for both: re-check if requirements.txt diverges a lot between the two refs.
set -euo pipefail
export DB_TYPE=${1:?usage: $0 sqlite|postgres|mysql}
cd "$(git rev-parse --show-toplevel)"
OLD_REF=${OLD_REF:-$(git tag --list 'v[0-9]*' --sort=-v:refname | grep -v -- '-' | head -1)}
NEW_REF=${NEW_REF:-HEAD}
PY=${PY:-python3}; PORT=${APP_PORT:-5099}
W=$(mktemp -d); export SEED_IDS=$W/seed_ids
export DB_NAME=${DB_NAME:-$([ "$DB_TYPE" = sqlite ] && echo "$W/requests.db" || echo sa_upgrade)}
helper() { "$PY" -I tools/upgrade_check_db.py "$@"; }
cleanup() { [ -n "${PID:-}" ] && kill "$PID" 2>/dev/null || true; git worktree remove --force "$W/old" "$W/new" 2>/dev/null || true; }
trap cleanup EXIT
echo "upgrade check $DB_TYPE: $OLD_REF -> $NEW_REF"

start() { # $1 = worktree: write its config, boot the app, wait for the scheduler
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
  (cd "$d" && exec env -u SUGGESTARR_DISABLE_BACKGROUND "$PY" -m uvicorn api_service.app:asgi_app --port "$PORT" >"$W/$1.log" 2>&1) &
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
helper reset
start old; stop            # 1. old release creates its schema
helper seed                # 2. dirty rows
start new                  # 3. new version boots on them
if grep -E "Traceback|migration failed|Migration failed" "$W/new.log" >/dev/null; then
  grep -E -B2 -A8 "Traceback|igration failed" "$W/new.log" | head -40; echo "FAIL: errors in the start log"; exit 1
fi
helper verify
stop
echo "OK $DB_TYPE upgrade $OLD_REF -> $NEW_REF"
