# Third-Party Notices

This repository redistributes the following third-party asset:

## Geist Variable Font (`app/static/geist.woff2`)

- **Copyright:** Copyright 2024 The Geist Project Authors (https://github.com/vercel/geist-font)
- **Version:** 1.900
- **Authors:** Basement.studio, Vercel, Andrés Briganti, Guido Ferreyra, Mateo Zaragoza
- **License:** SIL Open Font License, Version 1.1 ([`app/static/OFL.txt`](app/static/OFL.txt), https://openfontlicense.org)

## Platform Brand Icons (`app/static/index.html`)

- **Geometry source:** Simple Icons (https://github.com/simple-icons/simple-icons), CC0-1.0
- **Included marks:** YouTube, TikTok, Instagram, and Facebook
- **Trademarks:** All product names, logos, and brands are property of their respective owners and are used solely to identify the supported platform integrations.

Runtime Python packages listed in `requirements.txt` (including FastAPI, Starlette, Pydantic,
Uvicorn, and Requests) are installed from PyPI under their respective open-source licenses and
are not vendored in this repository.

Optional system dependency: FFmpeg (`ffmpeg` / `ffprobe`) is invoked as an external CLI binary
for video probing and thumbnail frame extraction and is not bundled in the source repository.
