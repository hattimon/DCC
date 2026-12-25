FROM cgr.dev/chainguard/wolfi-base:latest@sha256:cfff18f50a493b2187d38f35387a4ba2c906ecbc9fc80c3434fdb526837ed063 AS compose-toolchain
ENV PATH="/usr/local/go/bin:${PATH}" \
    GOTOOLCHAIN=local \
    GOPROXY=https://proxy.golang.org \
    GOSUMDB=sum.golang.org \
    CGO_ENABLED=0

FROM compose-toolchain AS compose-go-amd64
ADD --checksum=sha256:174b28eaedab04ef98bf14ee72d24122d14f66fcde618c76028b61d9f88fff91 https://go.dev/dl/go1.27.5.linux-amd64.tar.gz /tmp/go.tar.gz

FROM compose-toolchain AS compose-go-arm64
ADD --checksum=sha256:6646f0fca41f88090aef3ebbfc2b93a80b33c329f16f8a140302809eea0ebbdb https://go.dev/dl/go1.27.5.linux-arm64.tar.gz /tmp/go.tar.gz

FROM compose-go-${TARGETARCH} AS compose
WORKDIR /src
ADD --checksum=sha256:186a0cd4ba95a5a9b98f4768d86d3ea29b9e8d96ec09df0eec50f4bf6be8deaf https://codeload.github.com/docker/compose/tar.gz/60046ef6022f64924562cb01806aaee0353ea5a1 /tmp/compose.tar.gz
COPY compose/build.sh compose/go-lock.sha256 compose/README.md /compose-build/
RUN tar -xzf /tmp/go.tar.gz -C /usr/local \
    && tar -xzf /tmp/compose.tar.gz --strip-components=1 \
    && /bin/sh /compose-build/build.sh download
RUN --network=none /bin/sh /compose-build/build.sh compile

FROM docker.io/library/python:3.12.16-alpine3.24@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89 AS python-runtime

FROM python-runtime AS runtime-apks
ADD --chmod=0644 --checksum=sha256:3311dff32e746499f4df0d5df04d7eb396382d7e108bb9250e7b519b837043a4 https://distfiles.alpinelinux.org/distfiles/v3.24/busybox-1.37.0.tar.bz2 /var/cache/distfiles/busybox-1.37.0.tar.bz2
ADD --chmod=0644 --checksum=sha256:926ef8d3eab93fbf6e06011901273eec076b25594a4e1cdadd50c987f4f6d64e https://distfiles.alpinelinux.org/distfiles/v3.24/sqlite-autoconf-3540100.tar.gz /var/cache/distfiles/sqlite-autoconf-3540100.tar.gz
ADD --chmod=0644 --checksum=sha256:387e7f6cad4797b17848c07d453dc6606917bb356a6cfe5a3abafd38c240c71b https://distfiles.alpinelinux.org/distfiles/v3.24/sqlite-src-3540100.zip /var/cache/distfiles/sqlite-src-3540100.zip
COPY runtime/build-apks.sh runtime/aports-lock.sha256 /tmp/
RUN --mount=type=tmpfs,target=/root/.abuild \
    apk upgrade --no-cache \
    && apk add --no-cache alpine-sdk=1.1-r1 abuild=3.17.0-r0 gcc=15.2.0-r5 make=4.4.1-r4 \
    && apk update \
    && /bin/sh /tmp/build-apks.sh

FROM python-runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DCC_UPDATER_DATA=/data \
    DCC_UPDATER_AUTO_UPDATE_ON_START=1 \
    DCC_UPDATER_SELF_UPDATE_ON_START=1

WORKDIR /app
RUN --mount=from=runtime-apks,source=/out,target=/tmp/runtime-apks \
    apk upgrade --no-cache \
    && apk add --no-cache --keys-dir /tmp/runtime-apks/keys /tmp/runtime-apks/*.apk \
    && apk info -v > /tmp/runtime-package-versions \
    && for package in busybox-1.37.0-r35 busybox-binsh-1.37.0-r35 ssl_client-1.37.0-r35 sqlite-libs-3.54.1-r2; do \
        grep -Fx "$package" /tmp/runtime-package-versions || exit 1; \
    done \
    && python3.12 -c "import sqlite3; o=[r[0] for r in sqlite3.connect(':memory:').execute('PRAGMA compile_options')]; assert 'ENABLE_FTS4' in o and 'ENABLE_FTS5' not in o, o" \
    && python3.12 -m venv /usr/local/lib/dcc-updater/venv
COPY --from=runtime-apks /out/sources/ /usr/local/share/doc/dcc-updater-runtime/
COPY runtime/README.md /usr/local/share/doc/dcc-updater-runtime/DCC-BUILD.md
ENV PATH="/usr/local/lib/dcc-updater/venv/bin:${PATH}"
COPY requirements.txt ./requirements.txt
RUN python -m pip install --no-cache-dir --disable-pip-version-check --upgrade pip==26.3 \
    && python -m pip install --no-cache-dir --disable-pip-version-check -r requirements.txt
# Keep the runtime outside host project mounts such as /opt.
# Compatibility for older Updater versions that retain the Debian PATH.
RUN rm -f /usr/local/bin/python && printf '%s\n' '#!/bin/sh' 'exec /usr/local/lib/dcc-updater/venv/bin/python "$@"' > /usr/local/bin/python \
    && chmod 0755 /usr/local/bin/python \
    && ln -s /usr/local/lib/dcc-updater/venv/bin/gunicorn /usr/local/bin/gunicorn
COPY --from=compose /out/docker-compose /usr/local/bin/docker-compose
COPY --from=compose /out/compose-notices/ /usr/local/share/doc/docker-compose/

COPY VERSION updater.py web.py self_update.py image_identity.py i18n.py scheduler.py reports.py notifications.py registry_access.py compose_config.py compose_manager.py cinema_windows.py file_storage.py ./
COPY conflicts ./conflicts
COPY windows ./windows
COPY templates ./templates
COPY static ./static
RUN mkdir -p /data

EXPOSE 8788
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
  CMD /usr/local/lib/dcc-updater/venv/bin/python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8788/health', timeout=2)"

CMD ["/usr/local/lib/dcc-updater/venv/bin/gunicorn", "--workers=1", "--threads=8", "--timeout=0", "--no-control-socket", "--bind=0.0.0.0:8788", "--access-logfile=-", "--error-logfile=-", "web:app"]
