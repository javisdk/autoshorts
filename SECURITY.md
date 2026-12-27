# Security Policy

## Reporting a Vulnerability

Do not open a public GitHub issue with security vulnerabilities, leaked credentials, or OAuth tokens.
Report vulnerabilities privately via GitHub Private Vulnerability Reporting (Security tab) or directly
to the repository maintainer.

## Security Design Notes

- **Local binding by default:** When run directly (`python -m app`), the server binds to `127.0.0.1`
  on port `8790`. Inside Docker, the container listens on `0.0.0.0:8790` and `docker-compose.yml`
  publishes it only on `127.0.0.1:8790` on the host.
- **Host & CSRF middleware:** Requests with unexpected `Host` headers (parsed properly for IPv4,
  hostnames, and IPv6 literals) are rejected with HTTP `403`, and all non-GET/HEAD requests must
  include the `x-autoshorts: 1` header.
- **Encryption at rest (`app/secrets.py`):** OAuth client secrets (`youtube_client_secret`,
  `tiktok_client_secret`, `meta_app_secret`) and account tokens (`access_token`, `refresh_token`)
  are encrypted with authenticated Fernet encryption (`AES-128-CBC` + `HMAC-SHA256`) before writing
  to `data/autoshorts.db`.
  - Key source priority: `AUTOSHORTS_MASTER_KEY` environment variable (raw base64 Fernet key stored
    with `enc:v1:`, or an arbitrary passphrase derived via PBKDF2-HMAC-SHA256 with 600,000 iterations
    and a fixed domain-separated salt stored with `enc:v2:`), or an auto-generated key stored at
    `<AUTOSHORTS_DATA>/.secret.key` (`enc:v1:`). Legacy `enc:v1:` SHA-256 passphrase ciphertexts
    remain decryptable for backward compatibility.
  - Existing legacy plaintext rows in SQLite are automatically encrypted on startup.
  - Decryption failures (e.g., wrong master key or missing key file) fail clearly without leaking
    key material or plaintext.
- **Strict file & directory permissions:** On startup, after secret updates, and after creating
  backups, AutoShorts enforces mode `0700` on `data/`, `data/videos/`, `data/backups/`, and
  `data/thumbs/`, and mode `0600` on `autoshorts.db` (plus `-wal`/`-shm` when present),
  `.secret.key`, and all backup files in `data/backups/`.
- **No plaintext exposure in API or logs:** `/api/state` masks all secret fields and never returns
  account tokens; `db.log()` and HTTP error helpers redact `enc:v1:` / `enc:v2:` tokens (preserving
  the version prefix), `Authorization: Bearer/OAuth/Basic` headers (plus standalone `Bearer`
  tokens), quoted/unquoted secret key-value pairs, and `code=` OAuth query values.
- **No built-in user login:** AutoShorts is designed for single-user local or private-network use.
  Do not expose it directly to the public internet without adding authentication and TLS in front
  of it.
- **Opt-in DNS fallback:** The DNS-over-HTTPS fallback (`app/netfix.py`, contacting `1.1.1.1` /
  `8.8.8.8`) is disabled by default and only runs if `AUTOSHORTS_DNS_FALLBACK=1` is set.
- **Key backup warning:** If you lose `AUTOSHORTS_MASTER_KEY` or `data/.secret.key`, encrypted
  credentials and tokens in `data/autoshorts.db` cannot be recovered and must be re-entered/reconnected.
