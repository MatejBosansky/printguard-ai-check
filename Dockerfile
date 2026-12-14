# PrintGuard AI Check: a small Python service plus the Claude Code CLI.
FROM python:3.12-slim

# The service runs as this user; install.sh passes the owner of the data folder.
ARG UID=1000
ARG GID=1000
# Claude Code version for the native installer; empty installs the latest release.
ARG CLAUDE_CODE_VERSION=

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl tini tzdata \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir "numpy>=2,<3" "pillow>=11,<13" \
 && groupadd -o -g "${GID}" app \
 && useradd -o -m -u "${UID}" -g "${GID}" -s /bin/bash app \
 && mkdir -p /data \
 && chown app:app /data

USER app
ENV HOME=/home/app \
    PATH=/home/app/.local/bin:$PATH \
    DISABLE_AUTOUPDATER=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
RUN curl -fsSL https://claude.ai/install.sh | bash -s ${CLAUDE_CODE_VERSION} \
 && claude --version

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DATA_DIR=/data \
    PORT=8080
WORKDIR /opt/printguard-ai-check
COPY --chown=app:app app ./app

EXPOSE 8080
VOLUME ["/data"]
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=4)" || exit 1

# tini reaps the processes Claude Code leaves behind and passes SIGTERM on.
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python3", "-m", "app"]
