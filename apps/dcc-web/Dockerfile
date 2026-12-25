FROM docker:29.10.2-cli@sha256:7033d6e9290fd5ef08d3844decb87257ec87670a62865d5be57f8fa10bbb3a08 AS cli
FROM docker/compose-bin:v5.8.1@sha256:37ba7d58d1177e10aa5a1bd0053aab6b8c4e09f20f24f5f27b5684bd430164cb AS compose
FROM cgr.dev/chainguard/wolfi-base:latest@sha256:cfff18f50a493b2187d38f35387a4ba2c906ecbc9fc80c3434fdb526837ed063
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
COPY --from=compose /docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose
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
