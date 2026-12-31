#!/usr/bin/env bash
# Check an existing image or a disposable build. No registry writes.
set -euo pipefail
log=$(mktemp "${TMPDIR:-/tmp}/cinesort-smoke.XXXXXXXX")
echo "Image smoke log: $log"
id=
built=
cleanup() {
    local rc=$?
    set +e
    if [[ -n $id ]]; then
        # Only retain startup and health status. Raw logs may include login details.
        docker logs "$id" 2>&1 | grep -E 'Application startup complete|/api/health HTTP' >>"$log"
        docker rm -fv "$id" >/dev/null || rc=1
        if docker container inspect "$id" >/dev/null 2>&1; then rc=1; fi
    fi
    if [[ -n $built ]]; then docker image rm "$built" >/dev/null || rc=1; fi
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM
if [[ ${1:-} == --build ]]; then
    image="cinesort:smoke-${log##*.}"
    docker build --platform "linux/$2" --build-arg "PYTHON_VERSION=$3" -t "$image" .
    built=$image
    platform=(--platform "linux/$2")
else
    image=${1:?image required}
    platform=()
fi
version=$(python3 -c 'import json; print(json.load(open("package.json"))["version"])')
id=$(docker create "${platform[@]}" --tmpfs /data:rw --label "cinesort.smoke=${log##*.}" "$image")
docker start "$id" >/dev/null
for _ in {1..120}; do
    if docker exec "$id" curl --max-time 3 -fsS http://127.0.0.1:8888/api/health 2>/dev/null |
        python3 -c 'import json,sys; sys.exit(json.load(sys.stdin).get("status") != "ok")' 2>/dev/null; then
        echo "Healthy" >>"$log"
        actual=$(timeout 180 docker exec --user cinesort "$id" python -m app.cli --version)
        echo "$actual" >>"$log"
        [[ "$actual" == "CineSort $version" ]]
        echo "Healthy $actual"
        exit 0
    fi
    [[ $(docker inspect -f '{{.State.Running}}' "$id") == true ]] || break
    sleep 1
done
echo 'Backend failed startup or health check' | tee -a "$log" >&2
exit 1
