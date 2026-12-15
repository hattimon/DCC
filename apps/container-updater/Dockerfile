FROM docker/compose-bin:v5.8.1@sha256:37ba7d58d1177e10aa5a1bd0053aab6b8c4e09f20f24f5f27b5684bd430164cb AS compose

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
COPY --from=compose /docker-compose /usr/local/bin/docker-compose

COPY VERSION updater.py web.py self_update.py image_identity.py i18n.py scheduler.py reports.py notifications.py registry_access.py compose_config.py compose_manager.py cinema_windows.py file_storage.py ./
COPY windows ./windows
COPY templates ./templates
COPY static ./static
RUN mkdir -p /data

EXPOSE 8788
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
  CMD /usr/local/lib/dcc-updater/venv/bin/python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8788/health', timeout=2)"

CMD ["/usr/local/lib/dcc-updater/venv/bin/gunicorn", "--workers=1", "--threads=8", "--timeout=0", "--no-control-socket", "--bind=0.0.0.0:8788", "--access-logfile=-", "--error-logfile=-", "web:app"]
