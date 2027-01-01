<div align="center">

<img src="app/static/icon-192.png" alt="AutoShorts logo" width="68" height="68">

# AutoShorts

Self-hosted short-form video publisher and scheduler for YouTube, TikTok, Instagram Reels, and Facebook Reels.

[![Quick Start](assets/buttons/quick-start.svg)](#quick-install)
[![Docker](assets/buttons/docker.svg)](#option-a-docker-compose-recommended)
[![Security](assets/buttons/security.svg)](SECURITY.md)
[![Contributing](assets/buttons/contributing.svg)](CONTRIBUTING.md)

</div>

AutoShorts queues, schedules, and uploads short-form videos through official HTTP APIs, backed by a single SQLite database (WAL mode), encrypted credential storage, and a zero-build HTML/CSS/JS interface.

## Architecture

![AutoShorts upload, scheduling, queue worker, and status workflow](docs/workflow.png)

```mermaid
flowchart LR
    UI["Web UI (app/static, vanilla HTML/CSS/JS)"]
    API["FastAPI Server (app/main.py)"]
    Sec["Secrets Vault (app/secrets.py, Fernet)"]
    DB[("SQLite WAL (data/autoshorts.db)")]
    Worker["Queue Worker (app/worker.py)"]
    Series["Series Scheduler (app/series_scheduler.py)"]
    FF["ffmpeg / ffprobe (optional on host)"]
    Gen["External Generator (optional, unbundled)"]
    YT["YouTube Data API v3"]
    TT["TikTok Content Posting API v2"]
    Meta["Meta Graph API + rupload"]

    UI -->|"HTTP + x-autoshorts header"| API
    API --> Sec
    API --> DB
    API --> FF
    Worker --> Sec
    Worker --> DB
    Worker --> FF
    Worker --> YT
    Worker --> TT
    Worker --> Meta
    Series --> DB
    Series -.->|"AUTOSHORTS_GENERATOR_SCRIPT"| Gen
```

## Features

- **Multi-platform publishing queue:** Upload MP4, MOV, WebM, or M4V files once and publish them immediately, at the next configured slot, or at a specific timestamp across multiple connected accounts.
- **Official REST API integrations (no browser automation or platform SDKs):**
  - **YouTube (`app/youtube.py`):** Resumable uploads (continues from the last confirmed byte after interruptions), optional automatic `#Shorts` tag for vertical/square videos, scheduled `publishAt`, thumbnail frame upload, visibility/text updates on published videos (`youtube.force-ssl` scope), and periodic check for deleted videos or changed visibility.
  - **TikTok (`app/tiktok.py`):** Chunked uploads for both Direct Post (`video.publish`) and Draft/Inbox (`video.upload`) modes, `creator_info` validation, optional private fallback (`SELF_ONLY`) for unaudited apps, AI-generated content flag (`is_aigc`), and OAuth paste-URL support when HTTPS redirect URIs are required.
  - **Instagram Reels (`app/instagram.py`, `app/meta.py`):** Facebook Login OAuth import of linked professional Instagram accounts, resumable upload to `rupload.facebook.com`, container polling, `media_publish`, and `share_to_feed`.
  - **Facebook Reels (`app/facebook.py`, `app/meta.py`):** Resumable Page Reels uploads (`start`, `rupload`, `finish`, status polling), 90-second duration check, and optional country targeting (`feed_targeting`).
- **Encrypted secrets at rest (`app/secrets.py`):**
  - Encrypts all OAuth client secrets (`youtube_client_secret`, `tiktok_client_secret`, `meta_app_secret`) and account tokens (`access_token`, `refresh_token`) with Fernet (`AES-128-CBC` + `HMAC-SHA256`).
  - Uses `AUTOSHORTS_MASTER_KEY` when set (raw base64 Fernet key stored as `enc:v1:`, or arbitrary passphrase derived via PBKDF2-HMAC-SHA256 with 600,000 iterations stored as `enc:v2:`); otherwise auto-generates `data/.secret.key` with mode `0600` (`enc:v1:`). Legacy `enc:v1:` SHA-256 passphrase values remain decryptable for backward compatibility.
  - Transparently encrypts legacy plaintext rows on startup and fails clearly without exposing key material if decryption fails.
  - Enforces mode `0700` on `data/`, `data/videos/`, `data/backups/`, and `data/thumbs/` directories and `0600` on `autoshorts.db` (plus `-wal`/`-shm`), `.secret.key`, and all backup files.
  - Redacts accidental secret/token patterns in linear time (`enc:v1:...`, `enc:v2:...` preserving prefix, `Authorization:` schemes such as `Bearer`/`OAuth`/`Basic`/`Token`/`Digest`/`AWS4-HMAC-SHA256`, standalone `Bearer ...`, quoted/unquoted/escaped/unclosed `access_token=...`/`client_secret=...` values, and `code=...`) from logs and HTTP error helpers.
- **Resilient single-threaded queue worker (`app/worker.py`):**
  - Persists all state and upload resume URLs in SQLite WAL mode.
  - Retries transient errors with exponential backoff (1, 2, 4, 8... min, capped at 3 hours).
  - Does not consume retry attempts on connection/timeout errors.
  - Waits 3 hours without consuming attempts on YouTube quota errors.
  - Marks accounts `reauth` on authentication/revocation errors and keeps targets pending until reconnected.
  - Runs daily SQLite backups (keeps the latest 14 in `data/backups/`, mode `0600`) and optional local file cleanup after publishing.
- **Thumbnails and metadata tools:** Extracts JPEG preview/thumbnail frames via `ffmpeg` (`start`, `end`, or specific second), manages reusable caption/hashtag templates, and provides a profile-link helper with optional UTM query parameters.
- **Optional daily series scheduler (`app/series_scheduler.py`, `app/series_config.py`):** Generic recurring scheduler (`kind="daily_series"`) supporting same-day lead time or previous-evening preparation, configurable country/language/timezone/templates, and delegation to any user-supplied script via `AUTOSHORTS_GENERATOR_SCRIPT`.
- **Health check & local protections:** `GET /api/health` reports database status, worker heartbeat, `ffmpeg`/`ffprobe` availability, generator configuration, and secret-encryption status (`secrets_encrypted`, `secrets_key_source`). Middleware validates `Host` headers (IPv4, hostnames, IPv6 literals) and requires `x-autoshorts: 1` on mutating requests.

## Quick Install

### Option A: Docker Compose (recommended)

Includes `ffmpeg`/`ffprobe` and binds strictly to `127.0.0.1` on the host.

```bash
cp .env.example .env
# Optional: set AUTOSHORTS_MASTER_KEY in .env (otherwise data/.secret.key is auto-generated)
docker compose up --build -d
```

Open `http://localhost:8790`. Check health:

```bash
curl -fsS http://127.0.0.1:8790/api/health
```

Stop the service:

```bash
docker compose down
```

### Option B: Manual Python setup

Requires Python 3.12 (or 3.11+) and, optionally, `ffmpeg` / `ffprobe` for video probing and thumbnail extraction.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
set -a && source .env && set +a
.venv/bin/python -m app
```

Open `http://localhost:8790`.

On Linux hosts with systemd, `./install.sh` sets up a user service (`autoshorts.service`) and `./uninstall.sh` removes it without deleting `data/`. The generated unit loads overrides from `.env` via `EnvironmentFile=-<dir>/.env`, and shell exports can also be passed when running `./install.sh`.

## Configuration

See [`.env.example`](.env.example) for all environment variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `AUTOSHORTS_HOST` | `127.0.0.1` | Bind address (`0.0.0.0` inside Docker; Compose maps `127.0.0.1` on host) |
| `AUTOSHORTS_PORT` | `8790` | Listening port |
| `AUTOSHORTS_PUBLIC_URL` | `http://localhost:8790` | Base URL for default OAuth callbacks and allowed `Host` header |
| `AUTOSHORTS_ALLOWED_HOSTS` | empty | Optional comma-separated extra `Host` values for reverse proxies |
| `AUTOSHORTS_DATA` | `./data` | Storage directory for `autoshorts.db`, `.secret.key`, uploaded videos, thumbnails, and backups |
| `AUTOSHORTS_MASTER_KEY` | empty | Optional Fernet key (`enc:v1:`) or passphrase derived via PBKDF2-HMAC-SHA256 600,000 iterations (`enc:v2:`); blank auto-generates `<data>/.secret.key` (`0600`) |
| `AUTOSHORTS_MAX_UPLOAD_MB` | `1024` | Maximum video upload size in MB accepted by `POST /api/posts` |
| `AUTOSHORTS_APP_LINK` | empty | Default URL substituted for `{link}` in series templates |
| `AUTOSHORTS_GENERATOR_SCRIPT` | empty | Optional external script path invoked by the daily series scheduler |
| `AUTOSHORTS_GENERATOR_PYTHON` | current Python | Optional interpreter path for the external generator |
| `AUTOSHORTS_VIDEO_PREFIX` | `daily-short` | Filename prefix expected from the external generator |
| `AUTOSHORTS_VOICE_DIR` | `<data>/voices` | Directory scanned for optional WAV voice references |
| `AUTOSHORTS_DNS_FALLBACK` | `0` | Set to `1` to enable DoH fallback (`1.1.1.1` / `8.8.8.8`) when system DNS fails |

Platform OAuth credentials (YouTube Client ID/Secret, TikTok Client Key/Secret, Meta App ID/Secret) are entered in the web UI under **Ajustes -> Plataformas** and stored encrypted in `data/autoshorts.db`.

## Basic Usage

1. Start AutoShorts and open `http://localhost:8790`.
2. In **Ajustes -> Plataformas**, add OAuth credentials for the platforms you want to use:
   - YouTube Data API v3 (`http://localhost:8790/oauth/youtube/callback`)
   - TikTok Content Posting API v2 (often requires an HTTPS redirect URI; paste the final callback URL in **Cuentas**)
   - Meta Graph API for Instagram/Facebook Pages (business app + professional IG account linked to a Page)
3. Connect one or more accounts under **Cuentas** and assign country/language metadata.
4. Upload one or more videos under **Publicar**, pick target accounts and platform-specific options, and choose **Ahora**, **Siguiente hueco**, or a specific date/time.
5. Monitor uploads, retries, processing status, and history in **Programación** and **Historial**.

Note on the daily series scheduler: AutoShorts does not bundle video generation or voice-cloning models. Unless `AUTOSHORTS_GENERATOR_SCRIPT` points to a compatible generator script, triggering a series run returns an HTTP 400 error explaining how to configure one.

## Code Layout

```text
app/
  __main__.py          Server entrypoint (host/port/optional DNS fallback)
  main.py              FastAPI routes, OAuth callbacks, Host/CSRF middleware, health check
  secrets.py           Fernet encryption at rest, key resolution, log redaction
  db.py                SQLite WAL schema, transparent secret crypto, migrations, 0600 backups
  worker.py            Single-threaded upload queue, retries, polling, maintenance
  common.py            HTTP session helper, error classification, redacted error bodies
  youtube.py           YouTube Data API v3 (resumable upload, edit, thumbnail, check)
  tiktok.py            TikTok Content Posting API v2 (direct & inbox chunked upload)
  meta.py              Meta OAuth, Graph API helpers, rupload streamer
  instagram.py         Instagram Reels publishing flow
  facebook.py          Facebook Page Reels publishing flow
  thumbs.py            ffmpeg JPEG frame extractor with disk cache
  series_config.py     Generic country/language catalog and series validation
  series_scheduler.py  Generic daily series scheduler (external generator script runner)
  netfix.py            Opt-in DNS-over-HTTPS fallback
  static/              Zero-build frontend (HTML, CSS, JS, Geist variable font)
assets/
  buttons/             Self-hosted SVG navigation buttons for README
tests/
  test_core.py         Offline unit, encryption, permission, and ASGI smoke tests
```

## Tests and Verification Status

Verified locally on December 27, 2026:

- **Shell & frontend syntax checks:**
  - `bash -n install.sh uninstall.sh` — passed
  - `node --check app/static/app.js app/static/theme.js` — passed
- **Python 3.12 clean virtualenv (`requirements.txt` including `cryptography==51.0.1`):**
  - `python -B -m compileall -q app tests` — passed
  - `python -B -m unittest discover -v tests` — `Ran 116 tests in 2.806s`, `OK (skipped=1)` (`test_thumbnail_moments_and_frame` skipped because `ffmpeg` is not installed on the host)
- **Docker & Docker Compose (hardened runtime: `--security-opt no-new-privileges:true --cap-drop ALL`):**
  - `docker compose config -q` — passed
  - `docker build` — passed (`python:3.12-slim` with `ffmpeg` and `cryptography` wheel)
  - Hardened container unit tests (`python -B -m unittest discover -v tests`) — `Ran 116 tests in 8.486s`, `OK (skipped=2)` (`test_round2_install_sh_env_file_order` and `test_round4_install_sh_env_precedence_and_quotes` skipped because `install.sh` is not copied into the container image; `ffmpeg` thumbnail extraction passed)
  - Live hardened container smoke test (named `/data` volume, passphrase `AUTOSHORTS_MASTER_KEY`): `GET /api/health` returned `200` (`ok: true`, `db_ok: true`, `worker_alive: true`, `ffmpeg_available: true`, `generator_configured: false`, `secrets_encrypted: true`, `secrets_key_source: "env"`), security headers & strict CSP verified, malformed IPv6 `Host: [invalid` returned `403`, valid `[::1]` returned `200`, `evil.example`, missing CSRF header, and `GET /api/backup` with `Sec-Fetch-Site: cross-site` returned `403`, `/` and `/static/app.js` returned `200`, secret stored as `enc:v2:` with zero plaintext in `autoshorts.db`/WAL, masked in `/api/state` and preserved on whitespace-padded masked submission, container permissions verified (`data=0700`, `videos=0700`, `backups=0700`, `db=0600`).
- **Not verified here:** Live OAuth flows and real uploads against YouTube, TikTok, Instagram, or Facebook (no real credentials or accounts were used in testing).

## Known Limits

- The web interface and API error messages are currently written in Spanish.
- Single-user design with no built-in login or authentication layer.
- Platform API constraints apply: YouTube default daily quota (~6 uploads/day at 10,000 units), unaudited YouTube/TikTok apps may restrict uploads to private visibility, Instagram requires a professional account linked to a Facebook Page, and Facebook Reels are capped at 90 seconds.
- Video generation and voice-cloning assets are not bundled; the optional series scheduler requires supplying your own generator via `AUTOSHORTS_GENERATOR_SCRIPT`.
- Losing `AUTOSHORTS_MASTER_KEY` or `data/.secret.key` makes encrypted credentials in `data/autoshorts.db` unrecoverable.
- AutoShorts does **not** automatically publish without you explicitly configuring OAuth credentials and connecting/enabling accounts.
- `app/main.py` keeps the `_oauth_states` CSRF map in memory, so restarting the process mid-OAuth requires clicking Connect again.

## Privacy and Security

Do not expose AutoShorts directly to the public internet without placing authentication and TLS in front of it. See [`SECURITY.md`](SECURITY.md) for deployment notes.

External network services contacted (only when configured/used) and data sent:

| Provider | When contacted | Data sent |
| --- | --- | --- |
| Google / YouTube (`accounts.google.com`, `oauth2.googleapis.com`, `www.googleapis.com`) | Connecting a YouTube account, syncing, uploading, editing, or checking videos | OAuth credentials/tokens, video file bytes, title, description, tags, category, visibility/scheduling options, thumbnail JPEG |
| TikTok (`www.tiktok.com`, `open.tiktokapis.com`) | Connecting a TikTok account, syncing, uploading, or polling publish status | OAuth credentials/tokens, video file bytes, caption, privacy/comment/duet/stitch/AIGC settings |
| Meta (`www.facebook.com`, `graph.facebook.com`, `rupload.facebook.com`) | Connecting Facebook/Instagram, syncing, uploading Reels, or polling status | OAuth credentials/tokens, video file bytes, caption, title/geo-targeting (Facebook), feed-sharing option (Instagram) |
| Cloudflare / Google DoH (`1.1.1.1`, `8.8.8.8`) | Only if `AUTOSHORTS_DNS_FALLBACK=1` and system DNS lookup fails | DNS query hostname |

No telemetry, analytics, or third-party trackers are included in the application.

## License and Contributing

- Code license: MIT (see [`LICENSE`](LICENSE)).
- Bundled third-party asset: `app/static/geist.woff2` (Geist Variable Font, SIL Open Font License 1.1) — see [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
- Contributions: see [`CONTRIBUTING.md`](CONTRIBUTING.md).

## Contribution and Development Notes

Maintained under `javisdk`. The original source directory did not contain Git history (`.git`), so commit history begins with the clean packaged repository.

Developed with AI-assisted tooling; implementation, integration, tests, and runtime checks were reviewed as part of the project workflow.
