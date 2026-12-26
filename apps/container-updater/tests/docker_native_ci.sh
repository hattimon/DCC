#!/usr/bin/env bash
# Run only on GitHub-hosted CI, against fresh, isolated test engines.
set -euo pipefail

[[ "${GITHUB_ACTIONS:-}" == true ]]
evidence="$RUNNER_TEMP/native-evidence"
dind=docker:29.4.1-dind@sha256:c77e5d7912f9b137cc67051fdc2991d8f5ae22c55ddf532bb836dcb693a04940

exercise_store() (
    local store="$1" snapshotter="$2" qa="dcc-updater-native-$1"
    docker run -d --privileged --name "$qa" "$dind" \
        dockerd --host=unix:///var/run/docker.sock --feature "containerd-snapshotter=$snapshotter"
    trap 'docker stop "$qa" >/dev/null' EXIT
    for attempt in {1..20}; do
        if docker exec "$qa" docker info >/dev/null 2>&1; then break; fi
        if [[ "$attempt" == 20 ]]; then docker logs "$qa"; exit 1; fi
        sleep 2
    done
    driver="$(docker exec "$qa" docker info --format '{{json .DriverStatus}}')"
    printf 'Docker store: %s (%s)\n' "$store" "$driver"
    if [[ "$snapshotter" == true ]]; then
        [[ "$driver" == *io.containerd.snapshotter.v1* ]]
    else
        [[ "$driver" != *io.containerd.snapshotter.v1* ]]
    fi

    if [[ "$snapshotter" == true ]]; then
        # Containerd imports OCI indexes and identifies this image by its index digest.
        docker exec -i "$qa" docker image load < "$RUNNER_TEMP/updater.oci.tar"
        expected="sha256:$(sha256sum "$evidence/index.json" | awk '{print $1}')"
        actual="$(docker exec "$qa" docker image inspect --format '{{with .Descriptor}}{{.Digest}}{{end}}' dcc-container-updater:ci)"
        docker exec "$qa" docker tag dcc-container-updater:ci dcc-updater-qa:good
    else
        docker exec -i "$qa" docker image load < "$RUNNER_TEMP/updater.docker.tar"
        expected="$(cat "$evidence/config-digest.txt")"
        actual="$(docker exec "$qa" docker image inspect --format '{{.Id}}' dcc-updater-qa:good)"
    fi
    printf 'Loaded candidate identity: %s (expected %s)\n' "$actual" "$expected"
    [[ "$actual" == "$expected" ]]
    docker exec "$qa" sh -ec 'mkdir -p /qa/src; touch /qa/isolated-engine'
    docker cp apps/container-updater/. "$qa:/qa/src"
    for image in registry:3 busybox:1.37 caddy:2 ghcr.io/hattimon/dcc-container-updater:{1.1.9,1.1.10,1.1.11,1.1.12,1.2.0} ghcr.io/hattimon/dcc-web:{0.3.8,0.3.9}; do
        docker exec "$qa" docker pull "$image"
    done
    # Conflict repair first, on the still empty engine; then hand over a clean one.
    docker exec "$qa" sh /qa/src/tests/docker_conflict_repair.sh
    docker exec "$qa" sh -ec 'docker rm -f $(docker ps -aq); docker network prune -f; docker volume prune -af; ip link del dcclan0; ip link del wg0; rm -rf /srv/*' >/dev/null
    docker exec -e DCC_PREBUILT_CANDIDATE=1 "$qa" sh /qa/src/tests/docker_self_update_bootstrap.sh
)

case "$1" in
    classic) snapshotter=false ;;
    containerd) snapshotter=true ;;
    *) exit 2 ;;
esac
exercise_store "$1" "$snapshotter" 2>&1 | tee "$evidence/docker-$1.log"
