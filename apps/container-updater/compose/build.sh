#!/bin/sh
set -eu

test "$(go env GOVERSION)" = go1.27.5

# The exact module graph for the hotfix is recorded after Go verifies the new modules.
if [ "$1" = download ]; then
    go get golang.org/x/net@v0.64.0
    go mod download
    go mod verify
    sha256sum -c /compose-build/go-lock.sha256
    exit
fi
test "$1" = compile
sha256sum -c /compose-build/go-lock.sha256
mkdir -p /out/compose-notices/go /out/compose-notices/modules
go build -mod=readonly -trimpath -buildvcs=false \
    -ldflags '-w -X github.com/docker/compose/v5/internal.Version=v5.8.1' \
    -o /out/docker-compose ./cmd
sha256sum -c /compose-build/go-lock.sha256

# Record and verify the modules linked into the executable.
build_info=/out/compose-notices/build-info.txt
go version -m /out/docker-compose > "$build_info"
test "$(awk 'NR == 1 {print $2}' "$build_info")" = go1.27.5
test "$(awk '$1 == "dep" && $2 == "golang.org/x/net" {print $3}' "$build_info")" = v0.64.0
/out/docker-compose version --short | grep -Ex 'v?5\.8\.1'

cp LICENSE NOTICE go.mod go.sum /out/compose-notices/
cp "$(go env GOROOT)/LICENSE" "$(go env GOROOT)/PATENTS" /out/compose-notices/go/
cp /compose-build/README.md /out/compose-notices/DCC-BUILD.md

# Retain notices for the modules present in the binary, including nested license files.
awk '$1 == "dep" {print $2}' "$build_info" | xargs go list -m -f '{{.Path}} {{.Dir}}' > /tmp/linked-modules
while read -r module directory; do
    test -d "$directory"
    find "$directory" -type f \( -iname 'license*' -o -iname 'notice*' -o \
        -iname 'copying*' -o -iname 'copyright*' -o -iname 'patents*' \) > /tmp/module-notices
    while IFS= read -r notice; do
        destination="/out/compose-notices/modules/$module/${notice#"$directory"/}"
        mkdir -p "${destination%/*}"
        cp "$notice" "$destination"
    done < /tmp/module-notices
done < /tmp/linked-modules
cd /out
sha256sum docker-compose > compose-notices/docker-compose.sha256
