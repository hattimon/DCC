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
ADD --checksum=sha256:21b49979220f5261cbf2c7359c1230d85a3c9d41bf68fb1b1f21c89e7c152aef https://gitlab.alpinelinux.org/alpine/aports/-/archive/43a6d7f3d80d5c76cab02ff2a22acd9fb89592f0/aports-43a6d7f3d80d5c76cab02ff2a22acd9fb89592f0.tar.gz?path=main%2Fbusybox /tmp/busybox-aports.tar.gz
ADD --checksum=sha256:5e930ab5d52d8c8f2be65debb5b453f2078ab1f02d0d5e34c8a3b5ec214c997c https://gitlab.alpinelinux.org/alpine/aports/-/archive/43a6d7f3d80d5c76cab02ff2a22acd9fb89592f0/aports-43a6d7f3d80d5c76cab02ff2a22acd9fb89592f0.tar.gz?path=main%2Fsqlite /tmp/sqlite-aports.tar.gz
COPY runtime/build-apks.sh /tmp/build-apks.sh
RUN --mount=type=tmpfs,target=/root/.abuild \
    apk upgrade --no-cache \
    && apk add --no-cache alpine-sdk=1.1-r1 abuild=3.17.0-r0 gcc=15.2.0-r5 make=4.4.1-r4 \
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
    && for package in busybox-1.37.0-r35 busybox-binsh-1.37.0-r35 ssl_client-1.37.0-r35 sqlite-libs-3.54.1-r1; do \
        grep -Fx "$package" /tmp/runtime-package-versions || exit 1; \
    done \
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
COPY windows ./windows
COPY templates ./templates
COPY static ./static
RUN mkdir -p /data

EXPOSE 8788
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
  CMD /usr/local/lib/dcc-updater/venv/bin/python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8788/health', timeout=2)"

CMD ["/usr/local/lib/dcc-updater/venv/bin/gunicorn", "--workers=1", "--threads=8", "--timeout=0", "--no-control-socket", "--bind=0.0.0.0:8788", "--access-logfile=-", "--error-logfile=-", "web:app"]
