#!/bin/sh
# Run only inside a dedicated Docker-in-Docker engine, with the worktree at /qa/src.
set -eu
test -f /qa/isolated-engine
cd /qa/src
image=ghcr.io/hattimon/dcc-container-updater
local_registry=localhost:443

for input in registry:3 "$image:1.1.9" "$image:1.1.10" "$image:1.1.11" caddy:2 ghcr.io/hattimon/dcc-web:0.3.8 ghcr.io/hattimon/dcc-web:0.3.9; do
    docker image inspect "$input" >/dev/null
done
mkdir -p /qa/host-opt /qa/host-root
docker build --pull -t dcc-updater-qa:good .
docker build -t dcc-updater-qa:good-next - <<'DOCKERFILE'
FROM dcc-updater-qa:good
LABEL com.hattimon.dcc-qa-revision="helper-retry"
DOCKERFILE
docker build -t dcc-updater-qa:broken - <<'DOCKERFILE'
FROM dcc-updater-qa:good
CMD ["/bin/sh", "-ec", "sleep 4; exit 97"]
DOCKERFILE

if ! docker container inspect dcc-qa-registry >/dev/null 2>&1; then
    openssl req -x509 -nodes -days 2 -newkey rsa:2048 -subj /CN=ghcr.io \
        -addext 'subjectAltName=DNS:ghcr.io,DNS:localhost,IP:127.0.0.1' \
        -keyout /qa/tls.key -out /qa/tls.crt 2>/dev/null
    for host in ghcr.io "$local_registry"; do
        mkdir -p "/etc/docker/certs.d/$host"
        cp /qa/tls.crt "/etc/docker/certs.d/$host/ca.crt"
    done
    docker run -d --name dcc-qa-registry --network host \
        -e REGISTRY_HTTP_ADDR=0.0.0.0:443 \
        -e REGISTRY_HTTP_TLS_CERTIFICATE=/tls.crt -e REGISTRY_HTTP_TLS_KEY=/tls.key \
        -v /qa/tls.crt:/tls.crt:ro -v /qa/tls.key:/tls.key:ro registry:3
    printf '\n127.0.0.1 ghcr.io\n' >> /etc/hosts
fi
test "$(getent hosts ghcr.io | awk 'NR==1 {print $1}')" = 127.0.0.1

for stage in good good-next broken; do
    docker tag "dcc-updater-qa:$stage" "$local_registry/hattimon/dcc-container-updater:$stage"
    docker push "$local_registry/hattimon/dcc-container-updater:$stage"
done
docker tag dcc-updater-qa:good "$local_registry/hattimon/dcc-identity-fixture:stable"
docker push "$local_registry/hattimon/dcc-identity-fixture:stable"
docker tag dcc-updater-qa:broken "$local_registry/hattimon/dcc-identity-fixture:changed"
docker push "$local_registry/hattimon/dcc-identity-fixture:changed"

docker run --name dcc-qa-driver --network host --add-host ghcr.io:127.0.0.1 \
    -v /var/run/docker.sock:/var/run/docker.sock -v /qa:/qa:ro \
    -e REQUESTS_CA_BUNDLE=/qa/tls.crt --entrypoint /bin/sh dcc-updater-qa:good -ec '
        python -u /qa/src/tests/docker_self_update_smoke.py
        python -u /qa/src/tests/docker_web_https_smoke.py \
            --old-image ghcr.io/hattimon/dcc-web:0.3.8 \
            --target-image ghcr.io/hattimon/dcc-web:0.3.9 --expected-version 0.3.9 \
            --local-images --verify-data-rollback
    '
