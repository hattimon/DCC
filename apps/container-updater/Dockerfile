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

FROM cgr.dev/chainguard/wolfi-base:latest@sha256:cfff18f50a493b2187d38f35387a4ba2c906ecbc9fc80c3434fdb526837ed063
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DCC_UPDATER_DATA=/data \
    DCC_UPDATER_AUTO_UPDATE_ON_START=1 \
    DCC_UPDATER_SELF_UPDATE_ON_START=1

WORKDIR /app
RUN apk upgrade --no-cache \
    && apk add --no-cache ca-certificates python-3.12 py3.12-pip \
    && python3.12 -m venv /usr/local/lib/dcc-updater/venv
ENV PATH="/usr/local/lib/dcc-updater/venv/bin:${PATH}"
COPY requirements.txt ./requirements.txt
RUN python -m pip install --no-cache-dir --disable-pip-version-check --upgrade pip==26.3 \
    && python -m pip install --no-cache-dir --disable-pip-version-check -r requirements.txt
# Keep the runtime outside host project mounts such as /opt.
# Compatibility for older Updater versions that retain the Debian PATH.
RUN mkdir -p /usr/local/bin && printf '%s\n' '#!/bin/sh' 'exec /usr/local/lib/dcc-updater/venv/bin/python "$@"' > /usr/local/bin/python \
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
