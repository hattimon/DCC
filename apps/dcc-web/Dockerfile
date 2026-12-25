FROM docker:29.10.2-cli@sha256:7033d6e9290fd5ef08d3844decb87257ec87670a62865d5be57f8fa10bbb3a08 AS cli
# Compose is built like in DCC Container Updater: upstream source with a patched Go toolchain.
FROM --platform=$BUILDPLATFORM cgr.dev/chainguard/wolfi-base:latest@sha256:0832f44406b8c9adac5783a829e2cae1daa7a7f32f56e61135f13151995385fc AS compose-toolchain
ENV PATH="/usr/local/go/bin:${PATH}" \
    GOTOOLCHAIN=local \
    GOPROXY=https://proxy.golang.org \
    GOSUMDB=sum.golang.org \
    CGO_ENABLED=0

FROM compose-toolchain AS compose-go-amd64
ADD --checksum=sha256:174b28eaedab04ef98bf14ee72d24122d14f66fcde618c76028b61d9f88fff91 https://go.dev/dl/go1.27.5.linux-amd64.tar.gz /tmp/go.tar.gz

FROM compose-toolchain AS compose-go-arm64
ADD --checksum=sha256:6646f0fca41f88090aef3ebbfc2b93a80b33c329f16f8a140302809eea0ebbdb https://go.dev/dl/go1.27.5.linux-arm64.tar.gz /tmp/go.tar.gz

FROM compose-go-${BUILDARCH} AS compose
ARG TARGETARCH
ENV GOARCH=${TARGETARCH}
WORKDIR /src
ADD --checksum=sha256:186a0cd4ba95a5a9b98f4768d86d3ea29b9e8d96ec09df0eec50f4bf6be8deaf https://codeload.github.com/docker/compose/tar.gz/60046ef6022f64924562cb01806aaee0353ea5a1 /tmp/compose.tar.gz
COPY apps/container-updater/compose/build.sh apps/container-updater/compose/go-lock.sha256 apps/container-updater/compose/README.md /compose-build/
RUN tar -xzf /tmp/go.tar.gz -C /usr/local \
    && tar -xzf /tmp/compose.tar.gz --strip-components=1 \
    && /bin/sh /compose-build/build.sh download
RUN --network=none /bin/sh /compose-build/build.sh compile

# SQLite 3.55.0 has heap overflows in FTS5 (CVE-2026-154739, CVE-2026-154740) and no fixed
# release. DCC does not use FTS5, so this build has the options of the Wolfi package without it.
FROM cgr.dev/chainguard/wolfi-base:latest@sha256:0832f44406b8c9adac5783a829e2cae1daa7a7f32f56e61135f13151995385fc AS sqlite
RUN apk add --no-cache build-base
ADD --checksum=sha256:1d9c4569215c99f8e8e1c4a8aa405a89105de45bb1ce010a6bfba9dfa74049e8 https://www.sqlite.org/2026/sqlite-autoconf-3550000.tar.gz /tmp/sqlite.tar.gz
RUN mkdir /src /out && tar -xzf /tmp/sqlite.tar.gz --strip-components=1 -C /src \
    && gcc -O2 -fPIC -shared -fstack-protector-strong -D_FORTIFY_SOURCE=3 \
        -DSQLITE_THREADSAFE=1 -DSQLITE_ENABLE_FTS4 -DSQLITE_ENABLE_FTS3_PARENTHESIS -DSQLITE_ENABLE_FTS3 \
        -DSQLITE_ENABLE_COLUMN_METADATA -DSQLITE_SECURE_DELETE -DSQLITE_ENABLE_UNLOCK_NOTIFY \
        -DSQLITE_ENABLE_RTREE -DSQLITE_ENABLE_GEOPOLY -DSQLITE_USE_URI -DSQLITE_ENABLE_DBSTAT_VTAB \
        -DSQLITE_MAX_VARIABLE_NUMBER=250000 -DSQLITE_ENABLE_SESSION -DSQLITE_ENABLE_PREUPDATE_HOOK \
        -DSQLITE_ENABLE_MATH_FUNCTIONS -DSQLITE_ENABLE_PERCENTILE \
        -Wl,-soname,libsqlite3.so.0 -Wl,-z,relro -Wl,-z,now -o /out/libsqlite3.so.3.55.0 /src/sqlite3.c -lm \
    && strip --strip-unneeded /out/libsqlite3.so.3.55.0

FROM cgr.dev/chainguard/wolfi-base:latest@sha256:0832f44406b8c9adac5783a829e2cae1daa7a7f32f56e61135f13151995385fc
LABEL io.dcc.web.remote-maintenance="1"
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/home/dcc DCC_WEB_DATA=/data DCC_WEB_CONTAINER_NAME=dcc-web
RUN apk upgrade --no-cache \
    && apk add --no-cache ca-certificates openssh-client setpriv shadow docker-cli-buildx python-3.12 py3.12-pip \
    && useradd --create-home --uid 10001 dcc \
    && mkdir /data \
    && chown dcc:dcc /data \
    && mkdir -p /usr/local/lib/dcc-web /usr/local/share/dcc-web \
    && python3.12 -m venv /usr/local/lib/dcc-web/venv
ENV PATH="/usr/local/lib/dcc-web/venv/bin:${PATH}"
COPY --from=cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=compose /out/docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose
COPY --from=compose /out/compose-notices/ /usr/local/share/doc/docker-compose/
# Replaces the file of sqlite-libs 3.55.0-r0. Drop this when Wolfi ships a fixed SQLite.
COPY --from=sqlite /out/libsqlite3.so.3.55.0 /usr/lib/libsqlite3.so.3.55.0
RUN apk info -v 2>/dev/null | grep -Fx sqlite-libs-3.55.0-r0 \
    && python -c "import sqlite3; o=[r[0] for r in sqlite3.connect(':memory:').execute('PRAGMA compile_options')]; assert sqlite3.sqlite_version=='3.55.0' and 'ENABLE_FTS4' in o and 'ENABLE_FTS5' not in o, o"
WORKDIR /usr/local/share/dcc-web
COPY apps/dcc-web/requirements.txt /tmp/dcc-web-requirements.txt
RUN python -m pip install --no-cache-dir --disable-pip-version-check --upgrade pip==26.3 \
    && python -m pip install --no-cache-dir --disable-pip-version-check -r /tmp/dcc-web-requirements.txt
# Compatibility for older Updater versions that retain the Debian PATH.
RUN printf '%s\n' '#!/bin/sh' 'exec /usr/local/lib/dcc-web/venv/bin/python "$@"' > /usr/local/bin/python \
    && chmod 0755 /usr/local/bin/python
COPY dcc_catalog.py dcc-catalog.json ./
COPY catalog/media ./catalog/media
COPY apps/container-updater/image_identity.py apps/container-updater/updater.py apps/container-updater/compose_config.py apps/container-updater/scheduler.py ./apps/container-updater/
COPY apps/container-updater/conflicts ./apps/container-updater/conflicts
COPY apps/container-updater/static/conflicts.js apps/container-updater/static/conflicts.css ./apps/container-updater/static/
COPY apps/dcc-remote-access/supervise.sh ./apps/dcc-remote-access/supervise.sh
COPY apps/dcc-web ./apps/dcc-web
# Compatibility for existing Container Updater 1.1.x remote-maintenance exec path
# when /opt is not shadowed by a host mount.
RUN mkdir -p /opt/dcc/apps \
    && ln -s /usr/local/share/dcc-web/apps/dcc-web /opt/dcc/apps/dcc-web
COPY --chmod=0755 apps/dcc-web/container-entrypoint.sh /usr/local/bin/dcc-web-entrypoint
WORKDIR /usr/local/share/dcc-web/apps/dcc-web
EXPOSE 8789
HEALTHCHECK --interval=30s --timeout=5s CMD ["/usr/local/bin/dcc-web-entrypoint","python","-c","import urllib.request; urllib.request.urlopen('http://127.0.0.1:8789/api/health',timeout=3)"]
ENTRYPOINT ["/usr/local/bin/dcc-web-entrypoint"]
CMD ["--host","0.0.0.0","--allow-lan","--data","/data"]
