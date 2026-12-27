# Contributing

Thank you for your interest in contributing to AutoShorts.

## Development Setup

1. Create a virtual environment and install dependencies:

   ```bash
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```

2. Run the offline test suite (no API keys or network access required):

   ```bash
   .venv/bin/python -B -m unittest discover -v tests
   ```

   If `ffmpeg` is not installed locally, the single frame-extraction test is skipped; it runs in CI
   and inside the Docker image where `ffmpeg` is installed.

## Guidelines

- Never commit real OAuth credentials, access/refresh tokens, `.env` files, `data/`, or personal
  media files.
- Keep platform integrations isolated to `app/youtube.py`, `app/tiktok.py`, `app/meta.py`,
  `app/instagram.py`, and `app/facebook.py`.
- Add offline unit tests in `tests/` for bug fixes and new behavior; mock external HTTP APIs.
- Keep pull requests focused and concise.
