import os

import uvicorn

from . import netfix
from .main import PORT, app

if __name__ == "__main__":
    if os.environ.get("AUTOSHORTS_DNS_FALLBACK", "").strip().lower() in ("1", "true", "yes"):
        netfix.install()
    host = os.environ.get("AUTOSHORTS_HOST", "127.0.0.1")
    uvicorn.run(app, host=host, port=PORT, log_level="warning", timeout_keep_alive=30)
