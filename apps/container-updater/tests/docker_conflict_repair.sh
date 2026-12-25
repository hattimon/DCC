#!/bin/sh
# Run only inside a dedicated Docker-in-Docker engine, with the worktree at /qa/src.
# Creates its own LAN, VPN and Compose projects, then drives the candidate image.
set -eu
test -f /qa/isolated-engine
candidate="${1:-dcc-updater-qa:good}"
docker image inspect "$candidate" >/dev/null

ip link add dcclan0 type dummy
ip addr add 192.168.50.10/24 dev dcclan0
ip addr add 192.168.60.10/24 dev dcclan0
ip addr add 192.168.70.10/24 dev dcclan0
ip link set dcclan0 up
ip link add wg0 type dummy
ip addr add 10.66.0.2/24 dev wg0
ip link set wg0 up

docker run -d --name conflict-registry -p 127.0.0.1:5000:5000 registry:3 >/dev/null
app=127.0.0.1:5000/conflict-app:stable
for version in 1 2; do
    docker build -q -t "conflict-app:$version" - >/dev/null <<DOCKERFILE
FROM busybox:1.37
LABEL version="$version"
STOPSIGNAL SIGKILL
CMD ["sleep", "100000"]
DOCKERFILE
done
docker tag conflict-app:1 "$app"
sleep 2
docker push -q "$app" >/dev/null

mkdir -p /srv/lan /srv/tcp /srv/udp /srv/fragile /srv/crash /srv/holder
cat > /srv/lan/docker-compose.yml <<YAML
services:
  web:
    image: $app
    environment: {API_TOKEN: 'abc\$\$def'}
    volumes: ["data:/data"]
    networks: {default: {ipv4_address: 192.168.50.20}}
  worker: {image: $app}
  sidecar: {image: $app, network_mode: "service:web"}
networks: {default: {ipam: {config: [{subnet: 192.168.50.0/24, gateway: 192.168.50.1}]}}}
volumes: {data: {}}
YAML
printf 'services:\n  holder: {image: %s, ports: ["8910:80", "5353:53/udp"]}\n' "$app" > /srv/holder/compose.yaml
printf 'services:\n  app: {image: %s, ports: ["8910:80"]}\n' "$app" > /srv/tcp/compose.yaml
printf 'services:\n  app: {image: %s, ports: ["5353:53/udp"]}\n' "$app" > /srv/udp/compose.yaml
# "fragile" exits as soon as it gets an address outside its original subnet.
cat > /srv/fragile/compose.yaml <<YAML
services:
  app: {image: $app, command: ["sh", "-c", "ip addr | grep -q 192.168.60. && exec sleep 100000"]}
networks: {default: {ipam: {config: [{subnet: 192.168.60.0/24}]}}}
YAML
cat > /srv/crash/compose.yaml <<YAML
services:
  app: {image: $app}
  db: {image: $app}
networks: {default: {ipam: {config: [{subnet: 192.168.70.0/24}]}}}
YAML
for project in holder lan fragile crash; do (cd "/srv/$project"; docker compose up -d --quiet-pull); done
for project in tcp udp; do (cd "/srv/$project"; ! docker compose up -d --quiet-pull); done
docker exec lan-web-1 sh -c 'echo kept > /data/marker'
docker network create --subnet 10.66.0.0/24 vpn-side >/dev/null
docker run -d --name member --network vpn-side --ip 10.66.0.9 --network-alias member-alias "$app" >/dev/null
docker run -d --name bystander -p 127.0.0.1:18000:80 "$app" >/dev/null
docker create --name single -p 8910:80 -v single-data:/data "$app" >/dev/null
! docker start single 2>/dev/null

run() {
    docker run --rm --network host --label com.hattimon.dcc-updater=true -v /var/run/docker.sock:/var/run/docker.sock -v /srv:/srv -v conflict-data:/data \
        -v /qa/src/tests/docker_conflict_repair_smoke.py:/app/smoke.py:ro --entrypoint python "$candidate" -u /app/smoke.py "$1"
}
run repair
! run crash
run recover
docker tag conflict-app:2 "$app"
docker push -q "$app" >/dev/null
docker tag conflict-app:1 "$app"
run update
echo "PASS Docker conflict repair"
