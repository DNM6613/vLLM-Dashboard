FROM node:22-slim AS frontend-builder

# Audit 2026-10-22 INF-5: opt-in npm registry mirror. Empty (the default)
# keeps the official registry — identical to the previous build; intranet
# hosts can pass --build-arg NPM_REGISTRY=https://... to speed up npm ci.
ARG NPM_REGISTRY=""

# Audit 2026-11-04 D-41: build-time bundle fingerprint. vite `define`
# bakes VDB_BUILD_HASH into the JS bundle (see main.tsx), so the deploy
# verify step can prove the deployed frontend matches the deployed source
# without depending on an i18n string (the old 'Server Config' grep broke
# on any i18n rename). server_deploy.py passes --build-arg VDB_BUILD_HASH
# = sha256 of the shipped tar.
ARG VDB_BUILD_HASH=""
ENV VDB_BUILD_HASH="$VDB_BUILD_HASH"

WORKDIR /build

COPY frontend/package.json frontend/package-lock.json* ./
RUN if [ -n "$NPM_REGISTRY" ]; then npm ci --registry "$NPM_REGISTRY"; else npm ci; fi

COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim AS runtime

# Audit 2026-10-22 INF-5: opt-in pip index mirror (same semantics as the
# NPM_REGISTRY build-arg above).
ARG PIP_INDEX_URL=""

# Audit 2026-11-04 D-41: carry the build fingerprint in the runtime image
# env — the deploy verify step reads it back with `docker inspect` and
# greps it out of the deployed bundle (image and bundle must agree).
ARG VDB_BUILD_HASH=""
ENV VDB_BUILD_HASH="$VDB_BUILD_HASH"

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ipmitool \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m -s /bin/bash appuser

COPY requirements-lock.txt .
# Audit 2026-10-23 E-5: --require-hashes makes pip verify every downloaded
# artifact against the per-file sha256 pins in the lock — a registry (or
# mirror) serving a tampered or renamed wheel fails the build instead of
# installing silently. Every lock entry carries --hash= (the regeneration
# command emits them), so hash mode accepts the whole file; a missing hash
# is a hard error.
RUN if [ -n "$PIP_INDEX_URL" ]; then \
        pip install --no-cache-dir --require-hashes -i "$PIP_INDEX_URL" -r requirements-lock.txt; \
    else \
        pip install --no-cache-dir --require-hashes -r requirements-lock.txt; \
    fi

COPY backend/ ./backend/

COPY --from=frontend-builder /build/dist ./static

RUN mkdir -p /app/data && chown appuser:appuser /app/data

ENV API_HOST=0.0.0.0
ENV API_PORT=5174
ENV STATIC_DIR=/app/static
# Audit 2026-10-30: pin the container timezone to Asia/Shanghai. The backend
# records naive local datetimes (last_started_at, created_at, benchmark.at …)
# and the frontend renders them as-is in the user's local time — with the
# default UTC container every timestamp showed 8h behind the user's clock.
# tzdata ships in python:3.12-slim, so TZ alone is enough (no apt install).
ENV TZ=Asia/Shanghai
EXPOSE 5174

USER appuser

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD python -c "import os,httpx;k=os.environ.get('VLLM_DASHBOARD_API_KEY') or os.environ.get('API_KEY') or '';p=os.environ.get('API_PORT') or '5174';httpx.get(f'http://localhost:{p}/health',headers={'X-API-Key':k} if k else {}).raise_for_status()"

CMD ["python", "-m", "backend.main"]
