#!/usr/bin/env bash
set -euo pipefail

image="$UPDATER_IMAGE"
candidate="candidate-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
verified="$RUNNER_TEMP/verified"
evidence="$RUNNER_TEMP/release-evidence"
version="$(tr -d '\r\n' < apps/container-updater/VERSION)"
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
mkdir -p "$evidence"
grype db update
grype db status -o json > "$evidence/grype-db.json"
export GRYPE_DB_AUTO_UPDATE=false

sources=()
for arch in amd64 arm64; do
    archive="$verified/updater-oci-$arch/updater.oci.tar"
    native="$verified/updater-native-evidence-$arch"
    target="$image:$candidate-$arch"
    mkdir -p "$evidence/$arch"
    child="$(cat "$native/verified-digest.txt")"
    [[ "$child" =~ ^sha256:[0-9a-f]{64}$ ]]
    skopeo inspect --raw "oci-archive:$archive" | cmp "$native/index.json" -
    skopeo copy --all --preserve-digests "oci-archive:$archive" "docker://$target"
    skopeo inspect --raw "docker://$target" | cmp "$native/index.json" -
    source_digest="$(docker buildx imagetools inspect --format '{{.Manifest.Digest}}' "$target")"
    [[ "$source_digest" =~ ^sha256:[0-9a-f]{64}$ ]]
    sources+=("$image@$source_digest")
    skopeo inspect --raw "docker://$image@$child" | cmp "$native/manifest.json" -
    bash tools/ci/audit-image.sh "registry:$image@$child" "linux/$arch" "$evidence/$arch/grype.json"
    jq -e --arg child "$child" '
        .source.target.manifestDigest == $child and
        ([.matches[] | select(.vulnerability.severity == "High" or .vulnerability.severity == "Critical")] | length == 0)
    ' "$evidence/$arch/grype.json"
    cp "$native/verified-digest.txt" "$native/compose-build.txt" "$evidence/$arch/"
done

docker buildx imagetools create --tag "$image:$candidate" "${sources[@]}"
index_digest="$(docker buildx imagetools inspect --format '{{.Manifest.Digest}}' "$image:$candidate")"
[[ "$index_digest" =~ ^sha256:[0-9a-f]{64}$ ]]
printf '%s\n' "$index_digest" > "$evidence/index-digest.txt"
docker buildx imagetools inspect --raw "$image@$index_digest" > "$evidence/index.json"
jq -e '[.manifests[] | select(.platform.os == "linux") | .platform.architecture] | sort == ["amd64","arm64"]' \
    "$evidence/index.json"
for arch in amd64 arm64; do
    child="$(cat "$evidence/$arch/verified-digest.txt")"
    jq -e --arg arch "$arch" --arg child "$child" '
        any(.manifests[]; .platform.os == "linux" and .platform.architecture == $arch and .digest == $child)
    ' "$evidence/index.json"
    attestation="$(jq -er --arg child "$child" '
        .manifests[] | select(.annotations["vnd.docker.reference.type"] == "attestation-manifest"
            and .annotations["vnd.docker.reference.digest"] == $child) | .digest
    ' "$evidence/index.json")"
    [[ "$attestation" =~ ^sha256:[0-9a-f]{64}$ ]]
    skopeo inspect --raw "docker://$image@$attestation" > "$evidence/$arch/attestation.json"
    jq -e '
        [.layers[].annotations["in-toto.io/predicate-type"]] |
        any(.[]; . == "https://spdx.dev/Document") and any(.[]; startswith("https://slsa.dev/provenance/"))
    ' "$evidence/$arch/attestation.json"
done

sha_tag="sha-${GITHUB_SHA:0:7}"
for immutable_tag in "$version" "$sha_tag"; do
    if existing="$(docker buildx imagetools inspect --format '{{.Manifest.Digest}}' "$image:$immutable_tag" 2>"$RUNNER_TEMP/updater-tag-check.log")"; then
        [[ "$existing" == "$index_digest" ]] || {
            echo "Refusing to overwrite existing $image:$immutable_tag at $existing" >&2
            exit 1
        }
    else
        grep -Eqi 'manifest unknown|not found' "$RUNNER_TEMP/updater-tag-check.log" || {
            cat "$RUNNER_TEMP/updater-tag-check.log" >&2
            exit 1
        }
    fi
done

docker buildx imagetools create --tag "$image:$version" --tag "$image:$sha_tag" --tag "$image:latest" "$image@$index_digest"
for tag in "$version" "$sha_tag" latest; do
    [[ "$(docker buildx imagetools inspect --format '{{.Manifest.Digest}}' "$image:$tag")" == "$index_digest" ]]
done

docker logout ghcr.io
for tag in "$version" "$sha_tag" latest; do
    [[ "$(docker buildx imagetools inspect --format '{{.Manifest.Digest}}' "$image:$tag")" == "$index_digest" ]]
done
