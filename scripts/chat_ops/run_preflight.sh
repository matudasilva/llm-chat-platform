#!/usr/bin/env bash
# ORQ-46 T2: run preflight.sql from a disposable psql container. Read-only.
#
#   scripts/chat_ops/run_preflight.sh APP_ROLE OUTPUT_FILE
#
# APP_ROLE is the database role the application logs in as (the user part of its
# connection string). OUTPUT_FILE must not exist and must be outside the
# repository, which is public.
#
# Host, port, database, user and password come from PGHOST, PGPORT, PGDATABASE,
# PGUSER and PGPASSWORD; anything missing is asked for here, the password without
# echo, so nothing sensitive reaches the command line or the shell history. Use
# the direct (non-pooled) host and the database owner login.
#
# Host, address, user and database are masked in error text. Read the output
# before sharing it: it lists database object names.
set -euo pipefail
umask 077

if [ "$#" -ne 2 ]; then
    echo "usage: $0 APP_ROLE OUTPUT_FILE" >&2
    exit 2
fi
app_role=$1
output=$2
scripts_dir=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$scripts_dir/../.." && pwd)

target=$(realpath -m -- "$output")
case "$target" in
    "$repo"/*) echo "refused: OUTPUT_FILE is inside the repository" >&2; exit 2 ;;
esac
if [ -e "$target" ]; then
    echo "refused: OUTPUT_FILE already exists" >&2
    exit 2
fi

ask() {  # name, prompt, [silent]
    local name=$1
    if [ -z "${!name:-}" ]; then
        if [ "${3:-}" = silent ]; then
            read -r -s -p "$2: " "${name?}"
            echo >&2
        else
            read -r -p "$2: " "${name?}"
        fi
    fi
    if [ -z "${!name:-}" ]; then
        echo "refused: $name is empty" >&2
        exit 2
    fi
    export "${name?}"
}
ask PGHOST "Database host (direct, not pooled)"
ask PGDATABASE "Database name"
ask PGUSER "Owner login"
ask PGPASSWORD "Password" silent
export PGPORT=${PGPORT:-5432} PGSSLMODE=${PGSSLMODE:-require} PGCONNECT_TIMEOUT=15

errors=$(mktemp)
results=$(mktemp)
trap 'rm -f "$errors" "$results"' EXIT

status=0
docker run --rm \
    -e PGHOST -e PGPORT -e PGDATABASE -e PGUSER -e PGPASSWORD -e PGSSLMODE -e PGCONNECT_TIMEOUT \
    -v "$scripts_dir:/work:ro" "${PREFLIGHT_IMAGE:-pgvector/pgvector:pg16}" \
    psql -X -v "app_role=$app_role" -f /work/preflight.sql >"$results" 2>"$errors" || status=$?

message=$(cat "$errors")
# Longest first: the host's first label is also the endpoint id some providers echo.
for secret in "$PGPASSWORD" "$PGHOST" "${PGHOST%%.*}" "$PGUSER" "$PGDATABASE"; do
    message=${message//"$secret"/<masked>}
done
message=$(printf '%s' "$message" \
    | sed -E 's/([0-9]{1,3}\.){3}[0-9]{1,3}/<masked>/g; s/([0-9a-fA-F]{0,4}:){2,}[0-9a-fA-F]{1,4}/<masked>/g')

{
    cat "$results"
    [ -z "$message" ] || printf '%s\n' "$message"
    echo "preflight exit status: $status"
} | tee "$target"
exit "$status"
