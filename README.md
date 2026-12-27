# AutoShorts

AutoShorts is a self-hosted web app that queues, schedules, and uploads short-form videos to YouTube, TikTok, Instagram Reels, and Facebook Reels through their official HTTP APIs, backed by a single SQLite database and a zero-build HTML/CSS/JS interface.

## Architecture

```mermaid
flowchart LR
    UI["Web UI (app/static, vanilla HTML/CSS/JS)"]
    API["FastAPI Server (app/main.py)"]
    DB[("SQLite WAL (data/autoshorts.db)")]
    Worker["Queue Worker (app/worker.py)"]
    Series["Series Scheduler (app/series_scheduler.py)"]
    FF["ffmpeg / ffprobe (optional on host)"]
    Gen["External Generator (optional, unbundled)"]
    YT["YouTube Data API v3"]
    TT["TikTok Content Posting API v2"]
    Meta["Meta Graph API + rupload"]
    ESIOS["ESIOS PVPC API (optional ES preset)"]

    UI -->|"HTTP + x-autoshorts header"| API
    API --> DB
    API --> FF
    Worker --> DB
    Worker --> FF
    Worker --> YT
    Worker --> TT
    Worker --> Meta
    Series --> DB
    Series -.->|"AUTOSHORTS_GENERATOR_SCRIPT"| Gen
    Series -.->|"ES price prefetch"| ESIOS
```

## Features

- **Multi-platform publishing queue:** Upload MP4, MOV, WebM, or M4V files once and publish them immediately, at the next configured slot, or at a specific timestamp across multiple connected accounts.
- **Official REST API integrations (no browser automation or platform SDKs):**
  - **YouTube (`app/youtube.py`):** Resumable uploads (continues from the last confirmed byte after interruptions), optional automatic `#Shorts` tag for vertical/square videos, scheduled `publishAt`, thumbnail frame upload, visibility/text updates on published videos (`youtube.force-ssl` scope), and periodic check for deleted videos or changed visibility.
  - **TikTok (`app/tiktok.py`):** Chunked uploads for both Direct Post (`video.publish`) and Draft/Inbox (`video.upload`) modes, `creator_info` validation, optional private fallback (`SELF_ONLY`) for unaudited apps, AI-generated content flag (`is_aigc`), and OAuth paste-URL support when HTTPS redirect URIs are required.
  - **Instagram Reels (`app/instagram.py`, `app/meta.py`):** Facebook Login OAuth import of linked professional Instagram accounts, resumable upload to `rupload.facebook.com`, container polling, `media_publish`, and `share_to_feed`.
  - **Facebook Reels (`app/facebook.py`, `app/meta.py`):** Resumable Page Reels uploads (`start`, `rupload`, `finish`, status polling), 90-second duration check, and optional country targeting (`feed_targeting`).
- **Resilient single-threaded queue worker (`app/worker.py`):**
  - Persists all state and upload resume URLs in SQLite WAL mode.
  - Retries transient errors with exponential backoff (1, 2, 4, 8... min, capped at 3 hours).
  - Does not consume retry attempts on connection/timeout errors.
  - Waits 3 hours without consuming attempts on YouTube quota errors.
  - Marks accounts `reauth` on authentication/revocation errors and keeps targets pending until reconnected.
  - Runs daily SQLite backups (keeps the latest 14 in `data/backups/`) and optional local file cleanup after publishing.
- **Thumbnails and metadata tools:** Extracts JPEG preview/thumbnail frames via `ffmpeg` (`start`, `end`, or specific second), manages reusable caption/hashtag templates, and provides a profile-link helper with optional UTM query parameters.
- **Optional daily series scheduler (`app/series_scheduler.py`, `app/series_config.py`):** Schedules recurring daily runs (same-day lead time or previous-evening mode for Spain's electricity-price feed) and delegates rendering to an external command defined by `AUTOSHORTS_GENERATOR_SCRIPT`.
- **Health check & basic local protections:** `GET /api/health` reports database status, worker heartbeat, `ffmpeg`/`ffprobe` availability, and generator configuration. Middleware restricts `Host` headers and requires `x-autoshorts: 1` on mutating requests.

## Quick Install

### Option A: Docker Compose (recommended)

Includes `ffmpeg`/`ffprobe` and binds strictly to `127.0.0.1` on the host.

```bash
cp .env.example .env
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

On Linux hosts with systemd, `./install.sh` sets up a user service (`autoshorts.service`) and `./uninstall.sh` removes it without deleting `data/`. Export any `AUTOSHORTS_HOST` / `AUTOSHORTS_PORT` overrides from `.env` in your shell before running `./install.sh`.

## Configuration

See [`.env.example`](.env.example) for all environment variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `AUTOSHORTS_HOST` | `127.0.0.1` | Bind address (`0.0.0.0` inside Docker; Compose maps `127.0.0.1` on host) |
| `AUTOSHORTS_PORT` | `8790` | Listening port |
| `AUTOSHORTS_PUBLIC_URL` | `http://localhost:8790` | Base URL for default OAuth callbacks and allowed `Host` header |
| `AUTOSHORTS_ALLOWED_HOSTS` | empty | Optional comma-separated extra `Host` values for reverse proxies |
| `AUTOSHORTS_DATA` | `./data` | Storage directory for `autoshorts.db`, uploaded videos, thumbnails, and backups |
| `AUTOSHORTS_APP_LINK` | empty | Default URL substituted for `{link}` in series templates |
| `AUTOSHORTS_GENERATOR_SCRIPT` | empty | Optional external script path invoked by the daily series scheduler |
| `AUTOSHORTS_GENERATOR_PYTHON` | current Python | Optional interpreter path for the external generator |
| `AUTOSHORTS_VIDEO_PREFIX` | `daily-short` | Filename prefix expected from the external generator |
| `AUTOSHORTS_VOICE_DIR` | `<data>/voices` | Directory scanned for optional WAV voice references |
| `AUTOSHORTS_DNS_FALLBACK` | `0` | Set to `1` to enable DoH fallback (`1.1.1.1` / `8.8.8.8`) when system DNS fails |

Platform OAuth credentials (YouTube Client ID/Secret, TikTok Client Key/Secret, Meta App ID/Secret) are entered in the web UI under **Ajustes -> Plataformas** and stored locally in `data/autoshorts.db`.

## Basic Usage

1. Start AutoShorts and open `http://localhost:8790`.
2. In **Ajustes -> Plataformas**, add OAuth credentials for the platforms you want to use:
   - YouTube Data API v3 (`http://localhost:8790/oauth/youtube/callback`)
   - TikTok Content Posting API v2 (often requires an HTTPS redirect URI; paste the final callback URL in **Cuentas**)
   - Meta Graph API for Instagram/Facebook Pages (business app + professional IG account linked to a Page)
3. Connect one or more accounts under **Cuentas** and assign country/language metadata.
4. Upload one or more videos under **Publicar**, pick target accounts and platform-specific options, and choose **Ahora**, **Siguiente hueco**, or a specific date/time.
5. Monitor uploads, retries, processing status, and history in **Programación** and **Historial**.

Note on the daily series scheduler: AutoShorts does not bundle video generation or voice-cloning models. Unless `AUTOSHORTS_GENERATOR_SCRIPT` points to a compatible generator script, triggering a series returns an error explaining how to configure one.

## Code Layout

```text
app/
  __main__.py          Server entrypoint (host/port/optional DNS fallback)
  main.py              FastAPI routes, OAuth callbacks, Host/CSRF middleware, health check
  db.py                SQLite WAL schema, defaults, migrations, daily backups
  worker.py            Single-threaded upload queue, retries, polling, maintenance
  common.py            HTTP session helper and error classification
  youtube.py           YouTube Data API v3 (resumable upload, edit, thumbnail, check)
  tiktok.py            TikTok Content Posting API v2 (direct & inbox chunked upload)
  meta.py              Meta OAuth, Graph API helpers, rupload streamer
  instagram.py         Instagram Reels publishing flow
  facebook.py          Facebook Page Reels publishing flow
  thumbs.py            ffmpeg JPEG frame extractor with disk cache
  series_config.py     Country/language catalog and series validation
  series_scheduler.py  Recurring series scheduler and optional ESIOS price prefetch
  netfix.py            Opt-in DNS-over-HTTPS fallback
  static/              Zero-build frontend (HTML, CSS, JS, Geist variable font)
tests/
  test_core.py         Offline unit and ASGI smoke tests (mocked providers)
```

## Tests and Verification Status

Verified locally on December 27, 2026:

- **Python 3.12 clean virtualenv (`requirements.txt`):**
  - `python -m compileall -q app tests` — passed
  - `python -B -m unittest discover -v tests` — `Ran 24 tests in 0.389s`, `OK (skipped=1)` (`test_thumbnail_moments_and_frame` skipped because `ffmpeg` is not installed on the host)
  - Live server smoke test (`python -m app` with temp `AUTOSHORTS_DATA`): `GET /api/health` returned `200` (`ok: true`, `db_ok: true`, `worker_alive: true`, `ffmpeg_available: false`, `generator_configured: false`), `GET /` returned `200`, bad `Host` returned `403`, mutating `POST` without `x-autoshorts: 1` returned `403`.
- **Docker & Docker Compose:**
  - `docker compose config` — passed
  - `docker build -t autoshorts:smoke .` — passed (`python:3.12-slim` with `ffmpeg`)
  - `docker run --rm autoshorts:smoke python -B -m unittest discover -v tests` — `Ran 24 tests in 0.438s`, `OK` (all 24 passed, including `ffmpeg` thumbnail extraction)
  - Container smoke test: `GET /api/health` returned `200` with `ffmpeg_available: true`, `GET /` returned `200`, bad `Host` and missing CSRF header both returned `403`, Docker `HEALTHCHECK` reached `healthy`.
- **Not verified here:** Live OAuth flows and real uploads against YouTube, TikTok, Instagram, or Facebook (no real credentials or accounts were used in testing). GitHub Actions CI (`.github/workflows/ci.yml`) has not yet been executed on GitHub.

## Known Limits

- The web interface and API error messages are currently written in Spanish.
- Single-user design with no built-in login or authentication layer.
- OAuth credentials and tokens in `data/autoshorts.db` are stored unencrypted on disk (directory permissions are set to `0700`, backup files to `0600`).
- Platform API constraints apply: YouTube default daily quota (~6 uploads/day at 10,000 units), unaudited YouTube/TikTok apps may restrict uploads to private visibility, Instagram requires a professional account linked to a Facebook Page, and Facebook Reels are capped at 90 seconds.
- Video generation and voice-cloning assets are not bundled; the optional series scheduler requires supplying your own generator via `AUTOSHORTS_GENERATOR_SCRIPT`.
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
| Red Eléctrica ESIOS (`api.esios.ree.es`) | Only when an enabled `ES` daily electricity-price series is running | HTTP GET for the date's public PVPC price JSON (`User-Agent: autoshorts/1.0`) |
| Cloudflare / Google DoH (`1.1.1.1`, `8.8.8.8`) | Only if `AUTOSHORTS_DNS_FALLBACK=1` and system DNS lookup fails | DNS query hostname |

No telemetry, analytics, or third-party trackers are included in the application.

## License and Contributing

- Code license: MIT (see [`LICENSE`](LICENSE)).
- Bundled third-party asset: `app/static/geist.woff2` (Geist Variable Font, SIL Open Font License 1.1) — see [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
- Contributions: see [`CONTRIBUTING.md`](CONTRIBUTING.md).

## Contribution and Development Notes

Maintained under `javisdk`. The original source directory did not contain Git history (`.git`), so commit history begins with the clean packaged repository.

Developed with AI-assisted tooling; implementation, integration, tests, and runtime checks were reviewed as part of the project workflow.
