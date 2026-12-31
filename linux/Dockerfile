# syntax=docker/dockerfile:1

FROM node:22-bookworm-slim AS frontend-build
ARG NPM_REGISTRY=https://mirrors.cloud.tencent.com/npm/
WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm config set registry ${NPM_REGISTRY} && npm ci --ignore-scripts
COPY frontend/ .
RUN npm run build

FROM python:3.12-slim-bookworm

ARG PIP_INDEX_URL=https://mirrors.cloud.tencent.com/pypi/simple
ARG PIP_TRUSTED_HOST=mirrors.cloud.tencent.com
ARG PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_INDEX_URL=${PIP_INDEX_URL} \
    PIP_TRUSTED_HOST=${PIP_TRUSTED_HOST} \
    PLAYWRIGHT_DOWNLOAD_HOST=${PLAYWRIGHT_DOWNLOAD_HOST} \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

COPY requirements.txt /app/requirements.txt
COPY auth-dist/ /app/auth-dist/

# Playwright installs Chromium together with the Linux libraries and fonts it
# needs. Keeping the Playwright package and browser installation in one layer
# prevents a package/browser revision mismatch.
RUN python -m pip install --upgrade pip \
    && python -m pip install -r /app/requirements.txt \
    && python -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin app \
    && mkdir -p /data \
    && chown -R app:app /data /home/app \
    && chmod -R a+rX /ms-playwright

COPY --chown=app:app . /app
COPY --from=frontend-build --chown=app:app /frontend/dist /app/web/dist

USER app

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD ["python", "-c", "import json, os, urllib.request; port=os.getenv('SGCC_PORT', '8765'); r=urllib.request.urlopen(f'http://127.0.0.1:{port}/api/health', timeout=3); p=json.load(r); assert r.status == 200 and p.get('ok') is True"]

CMD ["python", "-m", "app.main"]
