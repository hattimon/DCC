#!/bin/sh
set -eu

export REPODEST=/runtime-apk-repo
export SRCDEST=/var/cache/distfiles
mkdir -p "$REPODEST" "$SRCDEST" /aports/main /out/keys /out/sources

# The temporary signing key lives on a builder-only tmpfs.
abuild-keygen -a -n -i
for port in busybox sqlite; do
    tar -xzf "/tmp/$port-aports.tar.gz" -C /aports --strip-components=1
    (
        cd "/aports/main/$port"
        abuild -F -r
    )
done

repo="$REPODEST/main/$(apk --print-arch)"
for name in busybox busybox-binsh ssl_client; do
    cp "$repo/$name-1.37.0-r35.apk" /out/
done
cp "$repo/sqlite-libs-3.54.1-r1.apk" /out/
cp /etc/apk/keys/* /out/keys/
cp /tmp/busybox-aports.tar.gz /tmp/sqlite-aports.tar.gz "$SRCDEST/busybox-1.37.0.tar.bz2" /out/sources/
tar -xOf "$SRCDEST/busybox-1.37.0.tar.bz2" busybox-1.37.0/LICENSE > /out/sources/BusyBox-LICENSE
