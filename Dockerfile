# --- Stage 1: build frontend ---
FROM node:22-alpine AS frontend
WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build            # tsc -b && vite build -> /frontend/dist

# --- Stage 2: shared Python base ---
FROM python:3.11-slim AS base
# Copy pinned uv binary from official image to avoid pip bootstrapping
COPY --from=ghcr.io/astral-sh/uv:0.9.5@sha256:f459f6f73a8c4ef5d69f4e6fbbdb8af751d6fa40ec34b39a1ab469acd6e289b7 /uv /usr/local/bin/uv

WORKDIR /app/backend
ENV UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PATH="/app/backend/.venv/bin:$PATH" \
    IMAGEN_DATA_DIR=/data

# Install deps first (leverage layer cache): package=false, uv sync only installs deps into .venv
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --frozen --no-dev

# Copy backend source + frontend build output (preserve relative layout expected by main.py)
COPY backend/ ./
COPY --from=frontend /frontend/dist /app/frontend/dist

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health').status==200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

# --- Stage 3: cloud runtime (Litestream + cloud deps + non-root drop) ---
FROM base AS cloud
ARG TARGETARCH
ENV LITESTREAM_VERSION=0.5.22 \
    IMAGEN_MODE=cloud
# Hand freed image buffers back to the system. Without these glibc keeps them,
# and a second 4K generation runs into the 512 MB limit of a small instance.
ENV MALLOC_ARENA_MAX=2 \
    MALLOC_MMAP_THRESHOLD_=131072 \
    MALLOC_TRIM_THRESHOLD_=131072

RUN uv sync --frozen --no-dev --group cloud

RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl; \
    arch="${TARGETARCH:-}"; \
    if [ -z "$arch" ]; then \
        case "$(uname -m)" in \
            x86_64|amd64) arch="amd64" ;; \
            aarch64|arm64) arch="arm64" ;; \
            *) echo "Unsupported architecture: $(uname -m)" >&2; exit 1 ;; \
        esac; \
    fi; \
    case "$arch" in \
        amd64) \
            ls_arch="x86_64"; \
            ls_sha256="6e2fc603fd43f5d25ec6a2f713223f49b3538e3993c2846423b72f2791b445a2" ;; \
        arm64) \
            ls_arch="arm64"; \
            ls_sha256="de56caec7099680adaf9984104215d2a9e7505f7fe66a2b53b134fdd024c6ac2" ;; \
        *) echo "Unsupported TARGETARCH: $arch" >&2; exit 1 ;; \
    esac; \
    tarball="litestream-${LITESTREAM_VERSION}-linux-${ls_arch}.tar.gz"; \
    curl -fsSL -o "/tmp/${tarball}" "https://github.com/benbjohnson/litestream/releases/download/v${LITESTREAM_VERSION}/${tarball}"; \
    echo "${ls_sha256}  /tmp/${tarball}" | sha256sum -c -; \
    tar -xzf "/tmp/${tarball}" -C /usr/local/bin litestream; \
    chmod 0755 /usr/local/bin/litestream; \
    rm -f "/tmp/${tarball}"; \
    apt-get purge -y --auto-remove curl; \
    rm -rf /var/lib/apt/lists/*

RUN groupadd --gid 1000 imagen \
    && useradd --uid 1000 --gid 1000 --home-dir /app --shell /usr/sbin/nologin --no-create-home imagen \
    && mkdir -p /data \
    && chown -R imagen:imagen /data

# Boot checks ownership of mounted /data if running as root, drops to `imagen`,
# prepares/restores SQLite, then execs Litestream wrapping uvicorn.
CMD ["python", "-m", "app.cloud_boot"]

# --- Stage 4: default runtime (must remain last for `docker build .`) ---
FROM base AS runtime
