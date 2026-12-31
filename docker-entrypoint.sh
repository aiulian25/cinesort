#!/bin/bash
set -eu

# CineSort Docker Entrypoint Script
#
# Everything here is about one question: WHO will own the files CineSort
# writes, and can that account actually write them? The answer used to be
# discovered after startup, by the application failing to save its history.
#
#   * groupmod/usermod failures were swallowed, so a rejected identity change
#     meant the app ran as whoever it happened to be;
#   * PUID=0 was accepted, which quietly made the "runs as a non-root user"
#     claim a matter of configuration;
#   * /data was initialized even when CINESORT_DATA_DIR pointed somewhere
#     else, so the real state directory was never created or chowned;
#   * `chown -R` swept the whole mounted volume on every start;
#   * being started with an explicit `user:` (already non-root) reached gosu
#     and died with "operation not permitted" and no explanation.
#
# So: validate, change identity loudly, prepare the CONFIGURED directory,
# prove the target account can write it, and only then exec.

SERVICE_USER="cinesort"
DATA_DIR="${CINESORT_DATA_DIR:-/data}"
HISTORY_FILE="$DATA_DIR/history.json"
CONFIG_DIR="$DATA_DIR/config"
CONFIG_MODE=700          # see prepare_state()
LEGACY_TOKEN_FILE="$CONFIG_DIR/token"   # see describe_access()
# Must stay in sync with the Dockerfile's CMD — see exec_service().
STOCK_COMMAND="python -m uvicorn app.main:app --host 0.0.0.0 --port 8888"

PUID=${PUID:-1000}
PGID=${PGID:-1000}

die() {
    echo "ERROR: $*" >&2
    exit 1
}

# ── identity ─────────────────────────────────────────────────────────────

require_id() {
    local name="$1" value="$2"
    case "$value" in
        '' | *[!0-9]*)
            die "$name=\"$value\" is not a number. Set $name to a numeric id — run 'id -u' and 'id -g' on the host for the account that owns your media." ;;
    esac
    [ "$value" -ne 0 ] || die "$name=0 would run CineSort as root, which this image exists to avoid: it can move and delete anything it can reach. Use your own ids (id -u / id -g). If running as root is genuinely what you want, set CINESORT_ALLOW_ROOT=1 as well and accept that."
}

validate_ids() {
    # Deliberate, documented root mode. Written as an if rather than
    # `[ ... ] && return 0`: under `set -e` a false test there is a failing
    # statement, which would exit before the ids were ever checked.
    if [ "${CINESORT_ALLOW_ROOT:-0}" = "1" ]; then
        echo "CINESORT_ALLOW_ROOT=1 — id validation skipped; CineSort may run as root."
        return 0
    fi
    require_id PUID "$PUID"
    require_id PGID "$PGID"
}

apply_identity() {
    # Loudly: a refused change used to leave the app running as the old uid,
    # writing files the host account cannot read.
    if [ "$PGID" != "$(id -g "$SERVICE_USER")" ]; then
        groupmod -o -g "$PGID" "$SERVICE_USER" \
            || die "could not set the $SERVICE_USER group to $PGID. Nothing has started."
    fi
    if [ "$PUID" != "$(id -u "$SERVICE_USER")" ]; then
        usermod -o -u "$PUID" "$SERVICE_USER" \
            || die "could not set the $SERVICE_USER user to $PUID. Nothing has started."
    fi

    local effective
    effective="$(runuser_service id -u):$(runuser_service id -g)"
    [ "$effective" = "$PUID:$PGID" ] \
        || die "asked for $PUID:$PGID but the account resolves to $effective. Nothing has started."
}

runuser_service() {
    if [ "$(id -u)" -eq 0 ]; then
        gosu "$SERVICE_USER" "$@"
        return
    fi
    "$@"
}

# ── state ────────────────────────────────────────────────────────────────

# Limit migration to CineSort stores. Never follow a link into user media.
prepare_directory() {
    local dir="$1"
    [ ! -L "$dir" ] || die "Replace the linked state directory $dir with a real directory."
    mkdir -p "$dir" || die "could not create $dir. Check the mount and permissions."
    if [ "$(id -u)" -eq 0 ]; then
        chown -h "$PUID:$PGID" "$dir" 2>/dev/null || true
    fi
    if [ "$dir" != "$DATA_DIR" ]; then
        runuser_service chmod "$CONFIG_MODE" "$dir" 2>/dev/null || true
    fi
    runuser_service sh -c 'test -r "$1" && test -w "$1" && test -x "$1"' sh "$dir" ||
        die "$dir is not writable by $PUID:$PGID or cannot be listed. CineSort could not create or update state. Restore the previous account or fix this directory on the host."
    if [ "$dir" != "$DATA_DIR" ]; then
        [ "$(stat -c %u:%a "$dir")" = "$PUID:$CONFIG_MODE" ] ||
            die "$dir needs owner $PUID and mode $CONFIG_MODE. Restore the previous account or fix this directory on the host."
    fi
}

prepare_file() {
    local file="$1"
    [ -e "$file" ] || [ -L "$file" ] || return 0
    [ ! -L "$file" ] && [ -f "$file" ] && [ "$(stat -c %h "$file")" = 1 ] ||
        die "Expected a regular, unlinked state file at $file. Restore it from backup."
    if [ "$(id -u)" -eq 0 ]; then
        chown -h "$PUID:$PGID" "$file" 2>/dev/null || true
    fi
    runuser_service sh -c 'test -r "$1" && test -w "$1"' sh "$file" ||
        die "$file is not readable and writable by $PUID:$PGID. Restore the previous account or fix this file on the host."
}

prepare_state() {
    local file
    prepare_directory "$DATA_DIR"
    prepare_directory "$CONFIG_DIR"
    for file in "$DATA_DIR"/{history.json,history.json.writing,journal.jsonl,history.lock,library.lock} \
                "$CONFIG_DIR"/{keys.env,keys.env.lock,watches.json,watches.json.tmp} \
                "$CONFIG_DIR"/{profiles,prefs,password,matches,aliases,episode_orders}.json{,.lock}; do
        prepare_file "$file"
    done
    if [ -e "$CONFIG_DIR/sessions" ] || [ -L "$CONFIG_DIR/sessions" ]; then
        prepare_directory "$CONFIG_DIR/sessions"
        for file in "$CONFIG_DIR"/sessions/*.json; do
            [[ ${file##*/} =~ ^[0-9a-f]{16}\.json$ ]] || continue
            prepare_file "$file"
        done
    fi
    if [ ! -e "$HISTORY_FILE" ]; then
        runuser_service sh -c 'set -C; echo "[]" > "$1"' sh "$HISTORY_FILE" ||
            die "could not create $HISTORY_FILE."
    fi
}

# ── access ───────────────────────────────────────────────────────────────
#
# A container cannot tell the host's own browser from any other client.
# Docker delivers a published port's traffic from the bridge gateway (e.g.
# 172.17.0.1), not from loopback, and every other container on the network
# arrives from a bridge address too. So every browser signs in: the app
# generates its password the first time a sign-in is needed and prints it in
# this log once. Nothing is set up here — this only says which of the three
# ways in applies, so the log answers "how do I get in?".
#
# The token file an earlier version generated is no longer read: exporting
# it would put the container back in token mode and hide the sign-in page.

describe_access() {
    if [ -n "${CINESORT_TOKEN:-}" ]; then
        echo "Access: CINESORT_TOKEN from the environment."
        return 0
    fi
    if [ "${CINESORT_ALLOW_UNAUTHENTICATED:-0}" = "1" ]; then
        echo "Access: open — CINESORT_ALLOW_UNAUTHENTICATED=1, so whatever is in front of CineSort must authenticate."
        return 0
    fi
    echo "Access: sign in with the CineSort password. A new install prints it in this"
    echo "  log the first time the page is opened; change it in Settings."
    if [ -e "$LEGACY_TOKEN_FILE" ]; then
        echo "  $LEGACY_TOKEN_FILE is from an earlier version and is no longer used; you can delete it."
    fi
}

# ── start ────────────────────────────────────────────────────────────────

exec_service() {
    # When the command is EXACTLY the image's stock CMD, honor
    # CINESORT_HOST/CINESORT_PORT so the documented env vars actually control
    # the bind address. Any other command — a compose `command:` override, a
    # debug shell, or even the same uvicorn line with the user's own --port —
    # passes through verbatim and is never rewritten.
    if [ "$*" = "$STOCK_COMMAND" ]; then
        set -- python -m uvicorn app.main:app \
            --host "${CINESORT_HOST:-0.0.0.0}" --port "${CINESORT_PORT:-8888}"
    fi
    if [ "$(id -u)" -eq 0 ]; then
        exec gosu "$SERVICE_USER" "$@"
    fi
    exec "$@"
}

echo "=========================================="
echo "  CineSort - Media File Organizer"
echo "=========================================="

if [ "$(id -u)" -eq 0 ]; then
    validate_ids
    echo "Starting with UID: $PUID, GID: $PGID"
    apply_identity
else
    # Started with an explicit `user:` / --user. Changing identity is not
    # possible and not wanted; PUID/PGID cannot apply, and saying so beats
    # gosu's "operation not permitted".
    PUID="$(id -u)"
    PGID="$(id -g)"
    echo "Started as a non-root user already ($PUID:$PGID) — PUID/PGID are ignored."
    echo "The volume behind $DATA_DIR must already be writable by this account."
fi

prepare_state
describe_access

echo "Data directory: $DATA_DIR"
echo "Media directory: /media (mount your media here)"
echo "Web UI: http://localhost:${CINESORT_PORT:-8888}"
echo "=========================================="
echo ""

exec_service "$@"
