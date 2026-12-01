#!/usr/bin/env bash
#
# Container entrypoint behavior — FIX-030. Real containers, not shell linting.
#
# Everything here is about who owns what CineSort writes. The cases are the
# ones that used to fail quietly: an id that is not a number, PUID=0, a data
# directory moved with CINESORT_DATA_DIR, a volume the target account cannot
# write, and a container started with an explicit `user:`.
#
# Usage:  tests/test_entrypoint.sh [IMAGE]
#
# Builds ./Dockerfile when no image is given. Needs docker. Every case runs
# with --rm and its own throwaway directory under $TMPDIR; nothing outside
# that directory is touched.
set -uo pipefail

IMAGE="${1:-}"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORKSPACE="$(mktemp -d "${TMPDIR:-/tmp}/cinesort-entrypoint.XXXXXX")"
PASSED=0
FAILED=0
# Ids no account on a normal host owns, so a stray file is obvious.
ALT_UID=1507
ALT_GID=1508
FOREIGN_UID=4242

# Containers write into the workspace as other uids, so the host user cannot
# always remove what they left. Clear it from inside the image first, where
# we are root.
cleanup() {
    [ -n "${WORKSPACE:-}" ] || return 0
    [ -z "${IMAGE:-}" ] || docker run --rm -v "$WORKSPACE:/workspace" \
        --entrypoint sh "$IMAGE" -c 'rm -rf /workspace/..?* /workspace/.[!.]* /workspace/*' >/dev/null 2>&1
    rm -rf "$WORKSPACE"
}
trap cleanup EXIT

# A fixture owned by somebody who is not CineSort, built inside a container
# because the host user cannot chown to an arbitrary uid.
own_as() {
    docker run --rm -v "$2:/fixture" --entrypoint sh "$IMAGE" \
        -c "chown -R $1 /fixture" >/dev/null 2>&1
}

pass() { PASSED=$((PASSED + 1)); printf 'ok   %s\n' "$1"; }
fail() {
    FAILED=$((FAILED + 1))
    printf 'FAIL %s\n' "$1"
    [ $# -lt 2 ] || printf '     %s\n' "$2"
}

check() {
    local name="$1" expected="$2" actual="$3"
    if [ "$expected" = "$actual" ]; then
        pass "$name"
        return
    fi
    fail "$name" "expected [$expected], got [$actual]"
}

contains() {
    local name="$1" needle="$2" haystack="$3"
    case "$haystack" in
        *"$needle"*) pass "$name" ;;
        *) fail "$name" "expected output to mention [$needle], got: $(printf '%s' "$haystack" | tr '\n' ' ' | cut -c1-200)" ;;
    esac
}

# Run the entrypoint with `cmd` in place of the stock CMD and print its output.
entrypoint() {
    local cmd="$1"; shift
    docker run --rm "$@" --entrypoint sh "$IMAGE" \
        -c "exec /usr/local/bin/docker-entrypoint.sh sh -c '$cmd'" 2>&1
}

status_of() {
    local cmd="$1"; shift
    docker run --rm "$@" --entrypoint sh "$IMAGE" \
        -c "exec /usr/local/bin/docker-entrypoint.sh sh -c '$cmd'" >/dev/null 2>&1
    echo "$?"
}

if [ -z "$IMAGE" ]; then
    IMAGE="cinesort:entrypoint-test"
    echo "building $IMAGE…"
    docker build -q -t "$IMAGE" "$REPO_ROOT" >/dev/null || { echo "build failed"; exit 1; }
fi
echo "image: $IMAGE"
echo

# ── identity ─────────────────────────────────────────────────────────────

check "the default start runs as the stock non-root account" \
    "1000:1000" \
    "$(entrypoint 'id -u; id -g' | tail -2 | paste -sd: -)"

check "custom ids are applied to the account that runs the app" \
    "$ALT_UID:$ALT_GID" \
    "$(entrypoint 'id -u; id -g' -e "PUID=$ALT_UID" -e "PGID=$ALT_GID" | tail -2 | paste -sd: -)"

check "a non-numeric PUID is refused" "1" "$(status_of 'id' -e 'PUID=abc')"
contains "a non-numeric PUID says what to do about it" "is not a number" \
    "$(entrypoint 'id' -e 'PUID=abc')"
check "a negative PGID is refused" "1" "$(status_of 'id' -e 'PGID=-1')"

check "PUID=0 is refused" "1" "$(status_of 'id' -e 'PUID=0' -e 'PGID=0')"
contains "PUID=0 explains the root mode that does exist" "CINESORT_ALLOW_ROOT=1" \
    "$(entrypoint 'id' -e 'PUID=0' -e 'PGID=0')"

check "the documented root mode still works when asked for" \
    "0" \
    "$(entrypoint 'id -u' -e 'PUID=0' -e 'PGID=0' -e 'CINESORT_ALLOW_ROOT=1' | tail -1)"

# ── already non-root (an explicit compose `user:`) ────────────────────────

NONROOT_STATE="$WORKSPACE/nonroot"
mkdir -p "$NONROOT_STATE"
chmod 777 "$NONROOT_STATE"

check "a container started with --user runs, instead of failing in gosu" \
    "$ALT_UID" \
    "$(entrypoint 'id -u' --user "$ALT_UID:$ALT_GID" -v "$NONROOT_STATE:/data" | tail -1)"

contains "a container started with --user says PUID/PGID do not apply" \
    "PUID/PGID are ignored" \
    "$(entrypoint 'true' --user "$ALT_UID:$ALT_GID" -v "$NONROOT_STATE:/data" -e "PUID=1000")"

# ── the configured state directory ───────────────────────────────────────

MOVED_STATE="$WORKSPACE/moved"
mkdir -p "$MOVED_STATE"

check "CINESORT_DATA_DIR is the directory that gets initialized" \
    "config history.json" \
    "$(entrypoint 'ls /state' -e 'CINESORT_DATA_DIR=/state' -v "$MOVED_STATE:/state" | tail -2 | paste -sd' ' -)"

check "/data is left alone when the state directory is somewhere else" \
    "empty" \
    "$(entrypoint 'ls -A /data | head -1' -e 'CINESORT_DATA_DIR=/state' -v "$MOVED_STATE:/state" | tail -1 | sed 's/^$/empty/')"

MOVED_OWNED="$WORKSPACE/moved-owned"
mkdir -p "$MOVED_OWNED"
check "the moved state directory belongs to the requested account" \
    "$ALT_UID:$ALT_GID" \
    "$(entrypoint 'stat -c %u:%g /state/history.json' -e 'CINESORT_DATA_DIR=/state' \
        -e "PUID=$ALT_UID" -e "PGID=$ALT_GID" -v "$MOVED_OWNED:/state" | tail -1)"

# The operator who changes PUID after the first run: the log already exists,
# owned by the account that created it.
check "an existing history file follows a changed PUID" \
    "$ALT_UID:$ALT_GID" \
    "$(entrypoint 'stat -c %u:%g /state/history.json' -e 'CINESORT_DATA_DIR=/state' \
        -e "PUID=$ALT_UID" -e "PGID=$ALT_GID" -v "$MOVED_STATE:/state" | tail -1)"

check "the config directory is owner-only" "700" \
    "$(entrypoint 'stat -c %a /state/config' -e 'CINESORT_DATA_DIR=/state' -v "$MOVED_STATE:/state" | tail -1)"

# ── other people's files in the volume ───────────────────────────────────

KEPT="$WORKSPACE/kept"
mkdir -p "$KEPT/somebody-elses"
: > "$KEPT/somebody-elses/file.mkv"
own_as "$FOREIGN_UID:$FOREIGN_UID" "$KEPT"

entrypoint 'true' -v "$KEPT:/data" >/dev/null
check "an unrelated file in the volume keeps its ownership" \
    "$FOREIGN_UID:$FOREIGN_UID" \
    "$(stat -c %u:%g "$KEPT/somebody-elses/file.mkv")"
check "an unrelated directory in the volume keeps its ownership" \
    "$FOREIGN_UID:$FOREIGN_UID" \
    "$(stat -c %u:%g "$KEPT/somebody-elses")"

# ── unwritable state ─────────────────────────────────────────────────────

READONLY="$WORKSPACE/readonly"
mkdir -p "$READONLY"

check "a read-only state volume stops the start" "1" \
    "$(status_of 'id' -v "$READONLY:/data:ro")"
contains "a read-only state volume names what it could not create" "could not create" \
    "$(entrypoint 'id' -v "$READONLY:/data:ro")"

# Already initialized, so mkdir succeeds, but nothing can be chowned and
# nothing can be written: a root-squashed NAS share, and the case that used
# to start and then fail at the first rename.
LOCKED="$WORKSPACE/locked"
mkdir -p "$LOCKED/config"
: > "$LOCKED/history.json"
own_as "0:0" "$LOCKED"

check "a state directory the app cannot write stops the start" "1" \
    "$(status_of 'id' -v "$LOCKED:/data:ro")"
contains "a state directory the app cannot write says how to fix it" "not writable by" \
    "$(entrypoint 'id' -v "$LOCKED:/data:ro")"

# ── access token ─────────────────────────────────────────────────────────
#
# C-1: a container cannot tell the host's browser from another container —
# both arrive from bridge addresses — so it must always have a token.

TOKEN_STATE="$WORKSPACE/token"
mkdir -p "$TOKEN_STATE"
FIRST="$(entrypoint 'printf "%s" "$CINESORT_TOKEN"' -v "$TOKEN_STATE:/data")"
FIRST_TOKEN="$(printf '%s\n' "$FIRST" | tail -1)"
check "a token is generated when none is configured" "43" "${#FIRST_TOKEN}"
contains "the first start prints the URL to open" "#token=$FIRST_TOKEN" "$FIRST"
check "the generated token is owner-only" "600" \
    "$(entrypoint 'stat -c %a /data/config/token' -v "$TOKEN_STATE:/data" | tail -1)"

SECOND="$(entrypoint 'printf "%s" "$CINESORT_TOKEN"' -v "$TOKEN_STATE:/data")"
check "the same token is used on the next start" "$FIRST_TOKEN" \
    "$(printf '%s\n' "$SECOND" | tail -1)"
case "$SECOND" in
    *"#token="*) fail "a later start does not print the token again" ;;
    *) pass "a later start does not print the token again" ;;
esac

OWN_STATE="$WORKSPACE/own-token"
mkdir -p "$OWN_STATE"
check "an operator's own CINESORT_TOKEN is used as given" "operator-secret" \
    "$(entrypoint 'printf "%s" "$CINESORT_TOKEN"' -e 'CINESORT_TOKEN=operator-secret' \
        -v "$OWN_STATE:/data" | tail -1)"
check "and no token file is written for it" "absent" \
    "$(entrypoint '[ -e /data/config/token ] && echo present || echo absent' \
        -e 'CINESORT_TOKEN=operator-secret' -v "$OWN_STATE:/data" | tail -1)"

PROXY_STATE="$WORKSPACE/proxy"
mkdir -p "$PROXY_STATE"
check "a proxy deployment that opted out gets no token" "" \
    "$(entrypoint 'printf "%s" "${CINESORT_TOKEN:-}"' -e 'CINESORT_ALLOW_UNAUTHENTICATED=1' \
        -v "$PROXY_STATE:/data" | tail -1 | grep -v '^Access token' || true)"

# ── the application still starts ─────────────────────────────────────────

RUNTIME_STATE="$WORKSPACE/runtime"
mkdir -p "$RUNTIME_STATE"
CONTAINER="cinesort-entrypoint-$$"
docker run -d --rm --name "$CONTAINER" -p 18888:8888 \
    -e "PUID=$ALT_UID" -e "PGID=$ALT_GID" -v "$RUNTIME_STATE:/data" "$IMAGE" >/dev/null
# The health check is probed from INSIDE, as the image's HEALTHCHECK does.
# From the host the request arrives from the bridge gateway, which is not
# loopback, and is refused — that is the C-1 fix, not a failure.
for _ in $(seq 1 30); do
    docker exec "$CONTAINER" curl -fsS http://127.0.0.1:8888/api/health >/dev/null 2>&1 && break
    sleep 1
done
check "the backend answers with the requested ids" "200" \
    "$(docker exec "$CONTAINER" curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8888/api/health)"
check "the health check refuses a caller outside the container" "403" \
    "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:18888/api/health)"
check "the host's browser needs the token" "401" \
    "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:18888/api/prefs)"
RUNTIME_TOKEN="$(docker exec "$CONTAINER" cat /data/config/token 2>/dev/null)"
check "and gets in with it" "200" \
    "$(curl -s -o /dev/null -w '%{http_code}' -H "X-CineSort-Token: $RUNTIME_TOKEN" http://127.0.0.1:18888/api/prefs)"
check "a spoofed Host does not get in without it" "401" \
    "$(curl -s -o /dev/null -w '%{http_code}' -H 'Host: 127.0.0.1' http://127.0.0.1:18888/api/prefs)"
check "the server process runs as the requested account" "$ALT_UID" \
    "$(docker exec "$CONTAINER" id -u cinesort 2>/dev/null)"
docker stop "$CONTAINER" >/dev/null 2>&1

echo
echo "passed: $PASSED  failed: $FAILED"
[ "$FAILED" -eq 0 ]
