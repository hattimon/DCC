#!/bin/sh
set -eu

export REPODEST=/runtime-apk-repo
export SRCDEST=/var/cache/distfiles
mkdir -p "$REPODEST" "$SRCDEST" /aports/main /out/keys /out/sources

revision=43a6d7f3d80d5c76cab02ff2a22acd9fb89592f0
git init -q /tmp/aports-git
git -C /tmp/aports-git remote add origin https://github.com/alpinelinux/aports.git
git -C /tmp/aports-git fetch --no-tags --depth=1 --filter=blob:none origin "$revision"
test "$(git -C /tmp/aports-git rev-parse FETCH_HEAD)" = "$revision"
git -C /tmp/aports-git sparse-checkout set --cone main/busybox main/sqlite
git -C /tmp/aports-git -c core.autocrlf=false checkout --detach FETCH_HEAD

cd /tmp
for port in busybox sqlite; do
    git -C /tmp/aports-git -c core.autocrlf=false -c core.eol=lf -c tar.umask=0022 \
        archive --format=tar --output="/tmp/$port-aports.tar" "$revision" "main/$port"
done
sha256sum -c /tmp/aports-lock.sha256

# SQLite through 3.55.0 has heap overflows in FTS5 (CVE-2026-154739, CVE-2026-154740)
# and no fixed release. DCC does not use FTS5, so this build leaves it out.
fts5_recipe() {
    sed -i -e 's/^pkgrel=1$/pkgrel=2/' -e 's/--enable-fts5 /--disable-fts5 /' APKBUILD
    grep -Fxq pkgrel=2 APKBUILD
    grep -Fq -- '--disable-fts5 ' APKBUILD
    ! grep -Fq -- '--enable-fts5' APKBUILD
}

# The temporary signing key lives on a builder-only tmpfs.
abuild-keygen -a -n
cp /root/.abuild/*.rsa.pub /etc/apk/keys/
for port in busybox sqlite; do
    tar -xf "/tmp/$port-aports.tar" -C /aports
    gzip -n -c "/tmp/$port-aports.tar" > "/out/sources/$port-aports.tar.gz"
    (
        cd "/aports/main/$port"
        [ "$port" != sqlite ] || fts5_recipe
        abuild -F -r
    )
done

repo="$REPODEST/main/$(apk --print-arch)"
for name in busybox busybox-binsh ssl_client; do
    cp "$repo/$name-1.37.0-r35.apk" /out/
done
cp "$repo/sqlite-libs-3.54.1-r2.apk" /out/
cp /etc/apk/keys/* /out/keys/
cp "$SRCDEST/busybox-1.37.0.tar.bz2" /out/sources/
tar -xOf "$SRCDEST/busybox-1.37.0.tar.bz2" busybox-1.37.0/LICENSE > /out/sources/BusyBox-LICENSE
