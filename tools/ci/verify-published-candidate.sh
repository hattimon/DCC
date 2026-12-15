#!/usr/bin/env bash
set -euo pipefail

component="$1"
digest="$2"
version="$3"
reports="$4"
case "$component" in
  web) image=ghcr.io/hattimon/dcc-web ;;
  updater) image=ghcr.io/hattimon/dcc-container-updater ;;
  *) exit 2 ;;
esac
[[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
mkdir -p "$reports"
docker buildx imagetools inspect --raw "$image@$digest" > "$reports/index.json"
jq -e '[.manifests[] | select(.platform.os == "linux") | .platform.architecture] | sort == ["amd64", "arm64"]' "$reports/index.json"

for arch in amd64 arm64; do
  platform="linux/$arch"
  child="$(jq -er --arg arch "$arch" '.manifests[] | select(.platform.os == "linux" and .platform.architecture == $arch) | .digest' "$reports/index.json")"
  [[ "$child" =~ ^sha256:[0-9a-f]{64}$ ]]
  mkdir -p "$reports/$arch"
  echo "Verifying $image@$child ($platform), index $digest"
  bash tools/ci/audit-image.sh "registry:$image@$child" "$platform" "$reports/$arch/grype.json"
  docker pull --platform "$platform" "$image@$child"
  docker tag "$image@$child" "dcc-candidate-$component"
  [[ "$(docker image inspect --format '{{ index .Config.Labels "org.opencontainers.image.version" }}' "dcc-candidate-$component")" == "$version" ]]
  [[ "$(docker image inspect --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}' "dcc-candidate-$component")" == "$GITHUB_SHA" ]]
  DCC_PREBUILT_CANDIDATE=1 bash tools/ci/smoke-image-candidates.sh "$platform" "$reports/$arch" "$component"
  printf '%s\n' "$child" > "$reports/$arch/verified-digest.txt"
done
