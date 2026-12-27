# Security Policy

## Reporting a Vulnerability

Do not open a public GitHub issue with security vulnerabilities, leaked credentials, or OAuth tokens.
Report vulnerabilities privately via GitHub Private Vulnerability Reporting (Security tab) or directly
to the repository maintainer.

## Security Design Notes

- **Local binding by default:** When run directly (`python -m app`), the server binds to `127.0.0.1`
  on port `8790`. Inside Docker, the container listens on `0.0.0.0:8790` and `docker-compose.yml`
  publishes it only on `127.0.0.1:8790` on the host.
- **Host & CSRF middleware:** Requests with unexpected `Host` headers are rejected (HTTP 403), and
  all non-GET/HEAD requests must include the `x-autoshorts: 1` header.
- **Credential storage:** OAuth client IDs, client secrets, access tokens, and refresh tokens are
  stored in `data/autoshorts.db` (directory mode `0700`, backup files mode `0600`). Do not commit
  `data/` or `.env` files, and note that SQLite contents are **not** encrypted at rest.
- **No built-in user login:** AutoShorts is designed for single-user local or private-network use.
  Do not expose it directly to the public internet without adding authentication and TLS in front
  of it.
- **Masked secrets in API:** `/api/state` masks `youtube_client_secret`, `tiktok_client_secret`,
  and `meta_app_secret` when returning settings to the browser.
- **Opt-in DNS fallback:** The DNS-over-HTTPS fallback (`app/netfix.py`, contacting `1.1.1.1` /
  `8.8.8.8`) is disabled by default and only runs if `AUTOSHORTS_DNS_FALLBACK=1` is set.
