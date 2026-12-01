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
TOKEN_FILE="$CONFIG_DIR/token"
TOKEN_FILE_MODE=600
TOKEN_BYTES=32           # secrets.token_urlsafe: 32 bytes -> 43 URL-safe chars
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

prepare_state() {
    mkdir -p "$CONFIG_DIR" || die "could not create $CONFIG_DIR. Check that the volume behind $DATA_DIR is mounted and writable."

    # Only the directories and files CineSort owns. NOT `chown -R $DATA_DIR`:
    # that rewrote the ownership of everything an operator put in the volume,
    # on every single start, and on a large or root-squashed mount it either
    # took minutes or failed silently. A chown that does not work is reported
    # through the writability check below, not here — a root-squashed volume
    # that is already writable by the target account is a working setup.
    chown "$PUID:$PGID" "$DATA_DIR" "$CONFIG_DIR" 2>/dev/null || true

    # 0700 explicitly: keys.env lives here and the app writes it 0600, which
    # does not help if anything else in the container can list and write the
    # directory holding it — that is where a planted symlink would go. This
    # directory only, never the volume: a shared /data may use group access
    # deliberately.
    chmod "$CONFIG_MODE" "$CONFIG_DIR" 2>/dev/null || true

    if [ ! -e "$HISTORY_FILE" ]; then
        echo "[]" > "$HISTORY_FILE" || die "could not create $HISTORY_FILE."
    fi
    # Every start, not only the first: an operator who changes PUID after the
    # first run would otherwise leave the log owned by the previous account
    # and discover it at the first rename. This is CineSort's own file, so
    # re-owning it is not the recursive sweep over somebody's volume that the
    # chown above deliberately avoids.
    chown "$PUID:$PGID" "$HISTORY_FILE" 2>/dev/null || true
}

verify_state_writable() {
    local target
    for target in "$DATA_DIR" "$CONFIG_DIR"; do
        runuser_service test -w "$target" \
            || die "$target is not writable by $PUID:$PGID. CineSort would start and then fail to save its history. Fix the ownership of the volume on the host (chown -R $PUID:$PGID <host path>), or set PUID/PGID to the account that already owns it."
    done
    [ ! -e "$HISTORY_FILE" ] || runuser_service test -w "$HISTORY_FILE" \
        || die "$HISTORY_FILE exists but is not writable by $PUID:$PGID. Undo history would be lost on every rename."
}

# ── access token ─────────────────────────────────────────────────────────
#
# A container cannot tell the host's own browser from any other client.
# Docker delivers a published port's traffic from the bridge gateway (e.g.
# 172.17.0.1), not from loopback, and every other container on the network
# arrives from a bridge address too. So the app's "without a token, only
# loopback" rule cannot protect a container: judged honestly by peer address
# it locks the user out, and judged by the Host header — as it used to be —
# it let anyone in who simply claimed to be 127.0.0.1.
#
# A container therefore always has a token: the operator's own
# CINESORT_TOKEN, or one generated here once and kept in the state volume, so
# it survives restarts and recreations and the browser only needs it once
# (the page keeps it). CINESORT_ALLOW_UNAUTHENTICATED=1 is the explicit way
# out, for a proxy that authenticates in front.

prepare_token() {
    if [ -n "${CINESORT_TOKEN:-}" ]; then
        echo "Access token: CINESORT_TOKEN from the environment."
        return 0
    fi
    if [ "${CINESORT_ALLOW_UNAUTHENTICATED:-0}" = "1" ]; then
        echo "Access token: none — CINESORT_ALLOW_UNAUTHENTICATED=1, so whatever is in front of CineSort must authenticate."
        return 0
    fi

    local generated=0
    if [ ! -s "$TOKEN_FILE" ]; then
        ( umask 077 && python -c "import secrets; print(secrets.token_urlsafe($TOKEN_BYTES))" > "$TOKEN_FILE" ) \
            || die "could not write $TOKEN_FILE."
        generated=1
    fi
    chown "$PUID:$PGID" "$TOKEN_FILE" 2>/dev/null || true
    chmod "$TOKEN_FILE_MODE" "$TOKEN_FILE" 2>/dev/null || true

    CINESORT_TOKEN="$(cat "$TOKEN_FILE")"
    [ -n "$CINESORT_TOKEN" ] || die "$TOKEN_FILE is empty. Delete it to have a new token generated."
    export CINESORT_TOKEN

    # The full URL once, on the start that created the token, so a first run
    # works without reading any documentation. Never again after that: logs
    # are shipped and kept, and the token is the whole of the access control.
    if [ "$generated" -eq 1 ]; then
        echo "Access token: generated. Open CineSort once with:"
        echo "    http://localhost:${CINESORT_PORT:-8888}/#token=$CINESORT_TOKEN"
        echo "  (the page remembers it; the token is kept in $TOKEN_FILE)"
    else
        echo "Access token: kept in $TOKEN_FILE — read it with"
        echo "    docker exec <this container> cat $TOKEN_FILE"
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
verify_state_writable
prepare_token

echo "Data directory: $DATA_DIR"
echo "Media directory: /media (mount your media here)"
echo "Web UI: http://localhost:${CINESORT_PORT:-8888}"
echo "=========================================="
echo ""

exec_service "$@"
