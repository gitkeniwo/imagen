# Deploying Imagen Cloud Library

Imagen Cloud Mode runs the same FastAPI + React backend inside a single small Linux container:

- **Original images** live in a private S3-compatible object bucket (`images/<sha256>.<ext>`).
- **Metadata, history, drafts, series, auth, and WebP thumbnails** live in SQLite on a persistent container disk (`/data`), continuously replicated to S3 by **Litestream 0.5**.
- **Access control** uses **WebAuthn passkeys** in the browser (plus a single-use recovery code) and **Bearer access tokens** for the macOS app gateway or API scripts.

## Use Cases & Scope

Imagen Cloud Library is designed for a **single user** who wants one always-online library accessible from any browser and (via local gateway) from the macOS desktop app.

### What it does
- Full writable library: browse, search, upload, import, tag, favorite, organize series, manage drafts, and download originals or ZIP archives.
- Optional image generation via Gemini API and/or Vertex AI (configured through environment variables).
- Automatic continuous SQLite replication (Litestream), pre-upgrade SQLite snapshots, and 14-day delayed S3 object deletion on purge.

### What it does NOT do
- **No multi-user accounts or sharing**: every passkey and token belongs to the same single-owner library.
- **No multi-instance / horizontal scaling**: SQLite + Litestream require a single writer (see [Why You Must Run Only 1 Instance](#why-you-must-run-only-1-instance)).
- **No bidirectional sync or offline editing**: browsers and the Mac app work against the live cloud API.
- **No public or presigned bucket URLs**: every original image is streamed through the authenticated backend so revoking a session or token takes effect immediately.

---

## Requirements

1. **Container host**: any Docker / OCI host with **at least 512 MB RAM and 512 MB swap** (see [Memory & Resource Guidance](#memory--resource-guidance)).
2. **Persistent volume**: a durable block volume mounted at `/data` (at least ~1 GB, or larger for huge libraries of 384 px WebP thumbnails and SQLite WAL files).
3. **HTTPS domain you control**: e.g. `https://imagen.example.com`, terminated by a reverse proxy or platform TLS edge in front of the container's HTTP port (`8000`).
   - Your reverse proxy **must preserve the external `Host` header** matching `IMAGEN_PUBLIC_URL` (for example `Host: imagen.example.com`). Imagen rejects mismatched `Host` headers with `403 bad_host` (except `GET/HEAD /api/health`, which is exempt for internal platform health probes).
4. **One private S3-compatible bucket** (e.g. Cloudflare R2, AWS S3, Backblaze B2, MinIO, Garage):
   - Block all public access.
   - Issue an access key scoped to this bucket with object read, write, list, and delete permissions.
5. **Optional second private bucket for backups**:
   - By default, Imagen stores both original images (`images/`) and database backups (`litestream/`, `pre-upgrade/`) in the same bucket under separate key prefixes so you only have to manage one bucket and one set of keys.
   - If you want backups isolated from media (for example to protect against accidentally emptying the media bucket), configure all six `IMAGEN_BACKUP_S3_*` variables for a separate backup bucket.

> [!WARNING]
> **Do NOT configure bucket-wide lifecycle / auto-expiration rules when sharing a bucket.**
> Original images (`images/`) and backups (`litestream/`, `pre-upgrade/`) live in the same bucket by default. A lifecycle rule that expires "objects older than N days" can permanently delete your original images! Even on a dedicated backup bucket, do not set an expiration shorter than Litestream's 7-day retention (`168h`), and let Litestream and Imagen's built-in 14-day delayed-delete cleaner manage object lifetimes.

---

## Environment Variables

All cloud configuration comes from environment variables. Missing required variables, invalid URLs, or partial `IMAGEN_BACKUP_S3_*` configuration cause startup to fail immediately without printing secret values.

| Variable | Required | Default | Description |
|---|---|---|---|
| `IMAGEN_MODE` | Yes | `cloud` (in `--target cloud`) | Set to `cloud` to enable cloud mode. Already baked into the `cloud` Docker target. |
| `IMAGEN_PUBLIC_URL` | Yes | — | Sole external URL, e.g. `https://imagen.example.com`. Must use `https://` (unless `IMAGEN_CLOUD_DEV=1`) with no path, query, fragment, or credentials. Host check, Origin check, and WebAuthn passkey RP ID are derived from it. |
| `IMAGEN_BOOT` | Empty disk only | — | Required when `/data/app.db` does not exist yet: `new` (initialize empty library) or `restore` (restore from Litestream backup). Ignored once `app.db` exists; **remove after first boot/restore**. |
| `IMAGEN_SETUP_CODE` | First-time setup | — | One-time setup secret (`>= 16` characters) required when `IMAGEN_BOOT=new` or when 0 passkeys exist. Permanently invalidated once setup finishes; **remove after setup**. |
| `IMAGEN_S3_ENDPOINT` | Yes | — | S3-compatible endpoint URL (`https://...` or `http://...` without credentials/query/fragment), e.g. `https://ACCOUNT_ID.r2.cloudflarestorage.com`. |
| `IMAGEN_S3_REGION` | No | `auto` | S3 region name (`auto` for R2; e.g. `us-east-1` for AWS S3). |
| `IMAGEN_S3_BUCKET` | Yes | — | Private media bucket name, e.g. `imagen-media`. Locked into SQLite (`media_bucket`) on first boot; changing endpoint or bucket later refuses to start. |
| `IMAGEN_S3_PATH_STYLE` | No | `true` | Boolean (`1`/`0`, `true`/`false`, `yes`/`no`). Uses path-style S3 addressing when `true`; set `false` for virtual-hosted-style endpoints. |
| `IMAGEN_S3_ACCESS_KEY_ID` | Yes | — | Access key ID for the media bucket. |
| `IMAGEN_S3_SECRET_ACCESS_KEY` | Yes | — | Secret access key for the media bucket. |
| `IMAGEN_BACKUP_S3_ENDPOINT` | No | (uses media bucket) | Separate backup bucket endpoint. **All 6 `IMAGEN_BACKUP_S3_*` variables must be set together, or all 6 omitted.** |
| `IMAGEN_BACKUP_S3_REGION` | No | — | Separate backup bucket region (must be non-empty if `IMAGEN_BACKUP_S3_*` is used). |
| `IMAGEN_BACKUP_S3_BUCKET` | No | — | Separate backup bucket name. |
| `IMAGEN_BACKUP_S3_PATH_STYLE` | No | — | Separate backup bucket path-style boolean (`1`/`0`, `true`/`false`, `yes`/`no`). |
| `IMAGEN_BACKUP_S3_ACCESS_KEY_ID` | No | — | Access key ID for the backup bucket. |
| `IMAGEN_BACKUP_S3_SECRET_ACCESS_KEY` | No | — | Secret access key for the backup bucket. |
| `IMAGEN_DATA_DIR` | No | `/data` (in Docker) | Directory holding `app.db`, WAL files, and local WebP thumbnails (`thumbs/`). |
| `IMAGEN_SERVE_WEB` | No | `1` | `1` serves the web UI and API; `0` serves the API only. Keep `1` at least until passkey setup and token creation are finished. |
| `IMAGEN_CLIENT_IP_HEADER` | No | — | Header name (letters, digits, hyphens) used to identify client IP for auth rate limiting. If unset, the direct socket IP is used. **See security note below.** |
| `IMAGEN_GEMINI_API_KEY` | No | — | Optional Google AI Studio API key. In cloud mode, Gemini keys are read from the environment only (read-only in the UI). |
| `IMAGEN_GOOGLE_CREDENTIALS_JSON` | No | — | Optional single-line GCP Service Account JSON for Vertex AI. Written to a `0600` file on `/dev/shm` at boot, exposed via `GOOGLE_APPLICATION_CREDENTIALS`, and removed from the environment. |
| `IMAGEN_BIND_HOST` | No | `0.0.0.0` (`127.0.0.1` in dev) | Bind address passed to `uvicorn`. |
| `IMAGEN_PORT` | No | `8000` | Listening port (`1`–`65535`) passed to `uvicorn`. |
| `IMAGEN_CLOUD_DEV` | Dev/test only | — | Set `1` only for local HTTP testing (`http://localhost:<port>` or `http://127.0.0.1:<port>`). Refuses non-loopback bind hosts. **Never use in production.** |
| `IMAGEN_DISABLE_LITESTREAM` | Dev/test only | — | Set `1` (only effective with `IMAGEN_CLOUD_DEV=1`) to run `uvicorn` directly without Litestream. |
| `IMAGEN_LITESTREAM_SYNC_INTERVAL` | No | `10s` | How long a write may wait before it is uploaded. |
| `IMAGEN_LITESTREAM_L0_CHECK_INTERVAL` | No | `1h` | How often old L0 files are cleaned up. Each check lists the bucket. |
| `IMAGEN_LITESTREAM_COMPACTION` | No | `5m,1h,6h` | Compaction intervals, at most 8. Each may list the bucket. |

### Note on `IMAGEN_CLIENT_IP_HEADER`

Cloud mode rate-limits authentication attempts per IP (5 failures lock an IP for 60 s, escalating up to 15 minutes; setup and recovery endpoints also enforce a global limit of 50 failures/hour).

- **ONLY** set `IMAGEN_CLIENT_IP_HEADER` to a header that your reverse proxy or hosting edge **overwrites with a single verified client IP** (such as `X-Real-IP` when set by Nginx/Caddy, or a single-IP edge header).
- **NEVER** point it at an append-only or client-spoofable header (such as raw `X-Forwarded-For` unless your proxy strips incoming values and replaces it with a single IP). Even though Imagen takes the first comma-separated token, an append-only proxy leaves client-supplied leading entries intact, allowing an attacker to spoof arbitrary IPs and bypass per-IP rate limiting.

---

## Building and Running the Container

### 1. Build the cloud image

The repository `Dockerfile` has a dedicated `cloud` target (distinct from the default `runtime` target) that bundles the cloud Python dependencies (`boto3`, `webauthn`), Litestream `0.5.22` (SHA-256 verified), and a non-root `imagen` user:

```bash
docker build --target cloud -t imagen:cloud .
```

You can also skip the build and use the prebuilt image (`linux/amd64` only; on arm64, build it yourself as above):

```bash
docker pull ghcr.io/gitkeniwo/imagen:latest-cloud
```

Then use that name wherever this guide says `imagen:cloud`. `latest-cloud` moves with `main` and with releases, so pin a release tag (`X.Y.Z-cloud` or `X.Y-cloud`, published from 0.4.1 on) for a deployment you want to upgrade deliberately.

### 2. Prepare `.env`

Copy `.env.example` to `.env`, lock down its permissions, and fill in your values:

```bash
cp .env.example .env
chmod 600 .env
```

For the **very first start** on an empty disk, include `IMAGEN_BOOT=new` and a strong `IMAGEN_SETUP_CODE` (at least 16 characters, e.g. `openssl rand -base64 24`):

```env
IMAGEN_MODE=cloud
IMAGEN_PUBLIC_URL=https://imagen.example.com

IMAGEN_BOOT=new
IMAGEN_SETUP_CODE=replace-with-output-of-openssl-rand

IMAGEN_S3_ENDPOINT=https://ACCOUNT_ID.r2.cloudflarestorage.com
IMAGEN_S3_REGION=auto
IMAGEN_S3_BUCKET=imagen-media
IMAGEN_S3_PATH_STYLE=true
IMAGEN_S3_ACCESS_KEY_ID=your-access-key-id
IMAGEN_S3_SECRET_ACCESS_KEY=your-secret-access-key
```

### 3. Run the container

Mount a persistent Docker volume (or host directory) at `/data`, enforce memory/swap limits, and bind to loopback if a reverse proxy on the same host terminates HTTPS:

```bash
docker run -d \
  --name imagen \
  --restart unless-stopped \
  --memory=512m \
  --memory-swap=1g \
  -p 127.0.0.1:8000:8000 \
  -v imagen-data:/data \
  --env-file .env \
  imagen:cloud
```

> At startup, `cloud_boot` adjusts ownership of `/data` if needed, drops from root to the `imagen` user (`uid 1000`), prepares or restores SQLite, and `exec`s Litestream wrapping `uvicorn`.

---

## First-Time Setup

1. Ensure the container is healthy (`curl -fsS http://127.0.0.1:8000/api/health` returns `{"ok":true}`).
2. Open `https://imagen.example.com/setup` in your browser and enter your `IMAGEN_SETUP_CODE`. This opens a 15-minute setup session.
3. **Register at least 2 passkeys** (for example, one device passkey such as Touch ID / Face ID / Windows Hello, plus a synced passkey or hardware security key as backup).
4. **Generate and save your single-use recovery code** in a password manager or offline safe place. It is shown only once and is your sole fallback if all passkeys become unavailable or if you change domains.
5. Complete setup in the UI. Once finished, `IMAGEN_SETUP_CODE` is permanently disabled in the database.
6. **Immediately remove `IMAGEN_BOOT` and `IMAGEN_SETUP_CODE`** from `.env` (or your platform's environment variables) and recreate the container so a wiped disk never accidentally attempts to re-initialize:

```bash
# Edit .env to comment out or remove IMAGEN_BOOT and IMAGEN_SETUP_CODE, then:
docker stop imagen && docker rm imagen
docker run -d \
  --name imagen \
  --restart unless-stopped \
  --memory=512m \
  --memory-swap=1g \
  -p 127.0.0.1:8000:8000 \
  -v imagen-data:/data \
  --env-file .env \
  imagen:cloud
```

---

## Choosing & Changing Domains

### Choose a domain you control long-term

Use your own domain or subdomain (such as `https://imagen.example.com`) rather than a temporary hosting-provider subdomain. WebAuthn passkeys are cryptographically bound to the hostname (`RP ID`) derived from `IMAGEN_PUBLIC_URL`: **if the domain changes, every existing passkey stops working**.

`IMAGEN_PUBLIC_URL` is the single source of truth for your instance's domain and is shown read-only in the UI.

### How to change domains safely

Changing domains does **not** affect your SQLite database, S3 images, or API access tokens—only browser passkeys are invalidated. Follow these steps in order:

1. **Verify your recovery code first** (before changing DNS or `IMAGEN_PUBLIC_URL`). If you previously used your recovery code or aren't sure where it is, sign in on the old domain, open **Settings › Cloud access**, regenerate a new recovery code, and save it.
2. **Update DNS and `IMAGEN_PUBLIC_URL`**: point the new domain (e.g. `https://photos.example.com`) to your reverse proxy, update `IMAGEN_PUBLIC_URL` in `.env` / platform config, and recreate/redeploy the container.
3. **Sign in with your recovery code** on the new domain. (Each recovery code is single-use and opens a recovery session.)
4. **Register new passkeys and regenerate the recovery code**:
   - Register at least 2 passkeys bound to the new domain.
   - Delete the stale old-domain passkeys in **Settings › Cloud access**.
   - Regenerate and save a fresh recovery code.
5. **Reconnect the Mac desktop app** (if you use it) with the new URL and your existing access token. Because `library_id` does not change, the Mac app updates the existing cloud library entry in place without duplicating it.

---

## Why There Is No CORS Setting

Imagen cloud mode never emits `Access-Control-Allow-*` headers and provides no CORS configuration:

- **Web browser UI**: served same-origin directly from `IMAGEN_PUBLIC_URL`.
- **Mac desktop app**: talks to its own local loopback gateway (`127.0.0.1`), which forwards API calls server-to-server over HTTPS with your Bearer token.
- **Scripts / CLI tools**: HTTP clients using `Authorization: Bearer <token>` are not subject to browser CORS rules.

Disabling CORS completely prevents third-party websites from making credentialed cross-origin requests to your library.

---

## Optional Image Generation Credentials

Imagen cloud mode **starts and works normally without any AI provider credentials**:

- Without `IMAGEN_GEMINI_API_KEY` or `IMAGEN_GOOGLE_CREDENTIALS_JSON`, you can still browse, search, upload, import, tag, favorite, organize series, edit drafts, and download images. The Generate action is disabled in the UI, and `/api/generate` returns a `400` unconfigured error without consuming your daily quota.
- To enable **Gemini API**: set `IMAGEN_GEMINI_API_KEY` in the container environment and restart. (In cloud mode, Gemini keys are environment-only and cannot be edited in the UI.)
- To enable **Vertex AI**: set `IMAGEN_GOOGLE_CREDENTIALS_JSON` to the single-line contents of a GCP service account JSON key with the `Vertex AI User` role, restart the container, and configure your GCP Project ID and Location in **Settings › Providers**. At startup, Imagen writes the JSON to a `0600` file on `/dev/shm`, sets `GOOGLE_APPLICATION_CREDENTIALS`, and removes `IMAGEN_GOOGLE_CREDENTIALS_JSON` from the environment.

No library migration is needed when adding or removing generation credentials later.

---

## Backup, Restore, Upgrade, and Rollback

### Continuous Backup (Litestream 0.5)

- `cloud_boot` launches `litestream replicate` supervising `uvicorn` (`--timeout-graceful-shutdown 20`). If Litestream exits, the container exits so it never silently runs without backups.
- Litestream replicates SQLite WAL changes continuously to `litestream/` in the backup bucket with a **24-hour snapshot interval** (`snapshot.interval: 24h`) and **7-day retention** (`snapshot.retention: 168h`). No Litestream metrics port is exposed.
- The intervals are longer than Litestream's own defaults because every check lists the bucket, even when nothing changed, and some stores (Backblaze B2, for one) bill those calls. Shorter values give finer recovery points at the cost of more requests.
- **14-day delayed object deletion**: purging an image removes its SQLite rows and queues the S3 key in `pending_object_deletes` for 14 days before a daily background job (max 500 objects/run) deletes it from S3. This ensures backups from the last 7–14 days still have matching S3 objects.
- **Backup status**: checked on demand in **Settings › Storage** (cached 30 s). If no database writes occurred since the last replicated file, status reports "up to date" rather than warning on timestamp age.

### Restoring from Backup (`IMAGEN_BOOT=restore`)

1. Start from an **empty `/data` volume** (or move the damaged `app.db*` files aside; if `/data/app.db` already exists, `IMAGEN_BOOT=restore` is ignored).
2. Set `IMAGEN_BOOT=restore` (and remove `IMAGEN_BOOT=new` if present) and start the container.
3. On boot, Imagen:
   - Runs `litestream restore -if-replica-exists` into a temporary file.
   - Verifies `PRAGMA integrity_check` and confirms `user_version <= SCHEMA_VERSION`.
   - **Clears `auth_sessions` and `auth_tokens`** so previously revoked sessions or tokens from older backups cannot be resurrected.
   - Atomically moves the restored database into `/data/app.db`.
   - If no replica exists or any check fails, startup aborts without creating an empty database.
4. Once healthy, **remove `IMAGEN_BOOT=restore`** from your environment and recreate the container.
5. **Post-restore checklist**:
   - Check **Settings › Cloud access** and remove any passkeys that were deleted *after* the backup timestamp.
   - Re-issue any Bearer access tokens needed by the Mac app or scripts (all tokens are cleared during restore).

### Upgrades & Pre-Upgrade Automatic Backup

When you pull or build a newer Imagen cloud image:

1. Deploy the new image with `IMAGEN_BOOT` unset.
2. If the database's `PRAGMA user_version` is older than the application's `SCHEMA_VERSION`, `cloud_boot` automatically takes a consistent online SQLite backup, runs `PRAGMA integrity_check`, and uploads it to `pre-upgrade/app-YYYYMMDD-HHMMSS.db` in your backup bucket (keeping the newest 7 pre-upgrade snapshots).
3. If the pre-upgrade upload fails, Imagen **aborts migration and startup** cleanly rather than migrating without a backup.

### Rollback

- **No schema change**: simply deploy the previous container image tag against your existing `/data` volume.
- **If the upgrade bumped `SCHEMA_VERSION`**: an older container refuses to start if `user_version > SCHEMA_VERSION`. Stop the container, restore the `pre-upgrade/app-*.db` snapshot taken just before the upgrade (or restore Litestream to a timestamp prior to the upgrade) onto a clean `/data/app.db`, and start the previous container image.

---

## Why You Must Run Only 1 Instance

SQLite is a single-writer file database on `/data`, and Litestream assumes exclusive ownership of a single writer's WAL stream. Running two or more containers at the same time—even pointing at the same S3 bucket—can cause:

- Conflicting Litestream generation timelines in the `litestream/` prefix.
- Divergent or corrupted SQLite state, `daily_usage` counts, and `pending_object_deletes` rows.
- Out-of-sync local `/data/thumbs/` caches.

Always configure your container orchestrator or host with **exactly 1 replica/instance** (`replicas: 1`, `--ha=false`, no autoscaling, and deploy strategies that stop the old container before starting the new one if sharing a volume).

---

## Security Checklist

- [ ] **Private S3 bucket(s)**: block public access; scope credentials to the exact bucket(s).
- [ ] **No bucket-wide auto-expiration rules**: do not add lifecycle expiration rules to a shared media/backup bucket.
- [ ] **Own HTTPS domain**: set `IMAGEN_PUBLIC_URL=https://...` to a domain you control; preserve the `Host` header in your reverse proxy.
- [ ] **Clean up first-boot vars**: remove `IMAGEN_BOOT` and `IMAGEN_SETUP_CODE` immediately after initial setup or restore.
- [ ] **Multiple passkeys + offline recovery code**: register at least 2 passkeys and store the recovery code outside the server.
- [ ] **Safe client IP header**: set `IMAGEN_CLIENT_IP_HEADER` only to a proxy-overwritten single-IP header (never raw `X-Forwarded-For`).
- [ ] **Production flags**: never set `IMAGEN_CLOUD_DEV=1` or `IMAGEN_DISABLE_LITESTREAM=1` in production.
- [ ] **Secret hygiene**: keep `.env` at `0600` and never commit `.env` or credential JSON files to version control.

---

## Memory & Resource Guidance

- **Minimum recommended**: **512 MB RAM + 512 MB swap** (`--memory=512m --memory-swap=1g` in Docker).
- **Why**: Python/FastAPI, `boto3`, Litestream, and Pillow decoding/transcoding of large images share container memory. Cloud mode runs **1** generation at a time (up to **20** queued in memory, default **100**/day UTC), serializes Pillow image decode/transcode via an in-process lock, and limits uploads to **50 MB per file**, **200 MB per request**, and **50,000,000 pixels** per image. A single 4K generation peaks at roughly 420 MB, so without swap there is little headroom on a strict 512 MB RAM limit.

---

## Local Testing Without TLS (Development Only)

Because `IMAGEN_CLOUD_DEV=1` requires binding a loopback host (`127.0.0.1`), run it directly on the host rather than behind `docker run -p` (a container's `127.0.0.1` is isolated from host port forwarding). To verify cloud mode locally against an S3 mock server (such as `moto_server`):

```bash
# Terminal 1: start a local S3-compatible mock and create the bucket
cd backend
uv run --group dev --group cloud moto_server -p 47951
# In another shell: create the bucket `imagen-media` via AWS CLI or boto3

# Terminal 2: boot Imagen in cloud dev mode using an isolated temp directory
cd backend
IMAGEN_DATA_DIR=/tmp/imagen-verify \
IMAGEN_MODE=cloud \
IMAGEN_CLOUD_DEV=1 \
IMAGEN_DISABLE_LITESTREAM=1 \
IMAGEN_PUBLIC_URL=http://127.0.0.1:47950 \
IMAGEN_PORT=47950 \
IMAGEN_BOOT=new \
IMAGEN_SETUP_CODE=dev-setup-code-at-least-16-chars \
IMAGEN_S3_ENDPOINT=http://127.0.0.1:47951 \
IMAGEN_S3_REGION=us-east-1 \
IMAGEN_S3_BUCKET=imagen-media \
IMAGEN_S3_PATH_STYLE=true \
IMAGEN_S3_ACCESS_KEY_ID=test \
IMAGEN_S3_SECRET_ACCESS_KEY=test \
  uv run --group cloud python -m app.cloud_boot
```

Then open `http://127.0.0.1:47950/setup` in your browser (or verify `/api/health` and `/api/auth/state`). Remove `/tmp/imagen-verify` when finished.
