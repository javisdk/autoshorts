"""API + interfaz web. Arranque: python -m app  (escucha solo en 127.0.0.1)."""
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlparse

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import db, meta, secrets as app_secrets, series_config, series_scheduler, thumbs, tiktok, worker, youtube
from .common import AuthError, PermanentError

STATIC = Path(__file__).parent / "static"
PORT = int(os.environ.get("AUTOSHORTS_PORT", 8790))
MAX_UPLOAD_BYTES = max(1, int(os.environ.get("AUTOSHORTS_MAX_UPLOAD_MB", "1024"))) * 1024 * 1024
OAUTH_STATE_TTL = 1800
OAUTH_MAX_STATES = 128
SECRET_KEYS = app_secrets.SECRET_SETTING_KEYS
OAUTH = {"youtube": (youtube, "youtube_client_id"), "tiktok": (tiktok, "tiktok_client_key"), "meta": (meta, "meta_app_id")}
VIDEO_EXT = {".mp4", ".mov", ".webm", ".m4v"}
_META_VERSION_RE = re.compile(r"^v\d+\.\d+$")
_BAD_HOST_CHARS = set(" \t\r\n/\\?#@")
_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: https:; media-src 'self' blob:; font-src 'self'; "
        "connect-src 'self'; object-src 'none'; base-uri 'self'; "
        "form-action 'self'; frame-ancestors 'none'"
    ),
}
_oauth_states = {}  # state -> (platform, ts)
_oauth_lock = threading.Lock()
_stop = threading.Event()


@asynccontextmanager
async def lifespan(_app):
    db.init()
    worker.start(_stop)
    series_scheduler.start(_stop)
    yield
    _stop.set()
    worker.WAKE.set()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


def _allowed_hosts():
    extra = {h.strip().lower() for h in os.environ.get("AUTOSHORTS_ALLOWED_HOSTS", "").split(",") if h.strip()}
    pub = urlparse(db.setting("public_url")).hostname
    return {"localhost", "127.0.0.1", *extra, *({pub.lower()} if pub else set())}


def _apply_security_headers(response):
    for key, value in _SECURITY_HEADERS.items():
        response.headers.setdefault(key, value)
    return response


@app.middleware("http")
async def local_only(request: Request, call_next):
    """Protege contra webs maliciosas que intenten usar este localhost (DNS rebinding / CSRF)."""
    raw_host = (request.headers.get("host") or "").strip()
    if not raw_host or any(ch in _BAD_HOST_CHARS or ord(ch) < 32 for ch in raw_host):
        return _apply_security_headers(JSONResponse({"detail": "host no permitido"}, 403))
    host = (urlparse(f"//{raw_host}").hostname or "").lower()
    if host not in _allowed_hosts():
        return _apply_security_headers(JSONResponse({"detail": "host no permitido"}, 403))
    if request.method not in ("GET", "HEAD") and request.headers.get("x-autoshorts") != "1":
        return _apply_security_headers(JSONResponse({"detail": "falta cabecera"}, 403))
    response = await call_next(request)
    return _apply_security_headers(response)


@app.get("/", response_class=HTMLResponse)
def index():
    return (STATIC / "index.html").read_text(encoding="utf-8")


# ---------- estado general ----------

@app.get("/api/state")
def state():
    now = time.time()
    s = db.get_settings()
    for k in SECRET_KEYS:
        s[k] = "••••••••" if s.get(k) else ""
    counts = db.one("""SELECT
        SUM(status IN ('pending','running','processing')) AS pending,
        SUM(status='error') AS errors,
        SUM(status='done' AND updated_at > ?) AS done_week FROM targets""", (now - 7 * 86400,))
    return {
        "settings": s,
        "accounts": accounts(),
        "worker": {"alive": now - worker.STATE["heartbeat"] < 60, "current": worker.STATE["current"],
                   "progress": worker.PROGRESS},
        "counts": {k: v or 0 for k, v in counts.items()},
        "redirects": {"youtube": youtube.redirect_uri(), "tiktok": tiktok.redirect_uri(), "meta": meta.redirect_uri()},
        "series": [_series_summary(r) for r in db.q("SELECT * FROM series ORDER BY id")],
        "disk_free_gb": round(shutil.disk_usage(db.DATA_DIR).free / 1e9, 1),
        "next_slots": next_slots(5),
        "generator_configured": series_scheduler.is_generator_configured(),
        "secrets": app_secrets.status(db.DATA_DIR),
    }


@app.get("/api/health")
def health():
    try:
        db.one("SELECT 1 AS ok")
        db_ok = True
    except Exception:
        db_ok = False
    return {
        "ok": db_ok,
        "db_ok": db_ok,
        "worker_alive": time.time() - worker.STATE["heartbeat"] < 60,
        "ffmpeg_available": bool(shutil.which("ffmpeg") and shutil.which("ffprobe")),
        "generator_configured": series_scheduler.is_generator_configured(),
        "secrets_encrypted": True,
        "secrets_key_source": app_secrets.key_source(),
    }


# ---------- cuentas ----------

def accounts():
    rows = db.q("""SELECT id, platform, external_id, name, nickname, avatar, enabled, status, last_error, stats,
                   synced_at, token_expires_at, refresh_expires_at, scopes, created_at, country, language, extra
                   FROM accounts ORDER BY country, platform, created_at""")
    for r in rows:
        r["stats"] = db.loads(r["stats"])
        r["extra"] = db.loads(r["extra"])
    return rows


def _issue_oauth_state(platform: str) -> str:
    now = time.time()
    state = secrets.token_urlsafe(24)
    with _oauth_lock:
        expired = [k for k, (_, ts) in _oauth_states.items() if now - ts > OAUTH_STATE_TTL]
        for k in expired:
            _oauth_states.pop(k, None)
        while len(_oauth_states) >= OAUTH_MAX_STATES:
            oldest = min(_oauth_states, key=lambda k: _oauth_states[k][1])
            _oauth_states.pop(oldest, None)
        _oauth_states[state] = (platform, now)
    return state


def _consume_oauth_state(platform: str, state: str) -> bool:
    if not state:
        return False
    now = time.time()
    with _oauth_lock:
        matched_key = None
        for key in list(_oauth_states):
            if hmac.compare_digest(key, state):
                matched_key = key
        if matched_key is None:
            return False
        plat, ts = _oauth_states.pop(matched_key)
        return plat == platform and (now - ts) <= OAUTH_STATE_TTL


@app.get("/connect/{platform}")
def connect(platform: str):
    if platform in ("instagram", "facebook"):
        platform = "meta"  # un único inicio de sesión de Meta trae ambas
    mod, key = OAUTH.get(platform, (None, None))
    if not mod:
        raise HTTPException(404)
    if not db.setting(key):
        return RedirectResponse("/#ajustes?falta=" + platform)
    return RedirectResponse(mod.auth_url(_issue_oauth_state(platform)))


def _finish_oauth(platform, code, state, error=None):
    if not _consume_oauth_state(platform, state or ""):
        return "Enlace de autorización caducado o no válido; vuelve a pulsar Conectar"
    if error:
        return f"{platform} canceló o denegó el permiso: {error}"
    try:
        ids = OAUTH[platform][0].connect(code)
        for acc_id in ids if isinstance(ids, list) else [ids]:
            acc = db.one("SELECT platform, name FROM accounts WHERE id=?", (acc_id,))
            db.log("info", f"Cuenta {acc['platform']} conectada: {acc['name']}", account_id=acc_id)
        worker.WAKE.set()  # por si había envíos esperando reconexión
        return None
    except Exception as e:
        db.log("error", f"Error conectando {platform}: {e}")
        return str(e)


def _oauth_redirect(err):
    return RedirectResponse("/#cuentas" + (f"?error={quote(str(err)[:300], safe='')}" if err else "?ok=1"))


@app.get("/oauth/youtube/callback")
def yt_callback(code: str = "", state: str = "", error: str = ""):
    return _oauth_redirect(_finish_oauth("youtube", code, state, error))


@app.get("/oauth/tiktok/callback")
def tt_callback(code: str = "", state: str = "", error: str = "", error_description: str = ""):
    return _oauth_redirect(_finish_oauth("tiktok", code, state, error and f"{error} {error_description}"))


@app.get("/oauth/meta/callback")
def meta_callback(code: str = "", state: str = "", error: str = "", error_description: str = ""):
    return _oauth_redirect(_finish_oauth("meta", code, state, error and f"{error} {error_description}"))


@app.post("/api/{platform}/paste")
async def oauth_paste(platform: str, request: Request):
    """Para cuando el redirect URI no es este localhost: el usuario pega la URL a la que llegó."""
    if platform not in ("tiktok", "meta"):
        raise HTTPException(404)
    code, state = tiktok.parse_pasted_url((await request.json()).get("url", ""))
    if not code:
        raise HTTPException(400, "La URL no contiene ?code=")
    err = _finish_oauth(platform, code, state)
    if err:
        raise HTTPException(400, err)
    return {"ok": True}


@app.patch("/api/accounts/{acc_id}")
async def patch_account(acc_id: int, request: Request):
    body = await request.json()
    fields = {k: body[k] for k in ("enabled", "name", "country", "language") if k in body}
    if fields.get("country") and fields["country"].upper() not in series_config.COUNTRIES:
        raise HTTPException(400, "País no disponible")
    if "country" in fields:
        fields["country"] = fields["country"].upper()
    db.update("accounts", acc_id, **fields)
    worker.WAKE.set()
    return {"ok": True}


@app.post("/api/accounts/{acc_id}/sync")
def sync_account(acc_id: int):
    acc = db.one("SELECT * FROM accounts WHERE id=?", (acc_id,))
    if not acc:
        raise HTTPException(404)
    if acc["status"] == "reauth":
        db.update("accounts", acc_id, status="ok")  # probar de nuevo; si falla vuelve a 'reauth'
        acc["status"] = "ok"
    ok = worker.sync_account(acc)
    if ok:
        worker.WAKE.set()
    return {"ok": ok, "account": db.one("SELECT status,last_error FROM accounts WHERE id=?", (acc_id,))}


@app.delete("/api/accounts/{acc_id}")
def delete_account(acc_id: int):
    db.x("DELETE FROM accounts WHERE id=?", (acc_id,))
    return {"ok": True}


# ---------- publicaciones ----------

def next_slots(n, exclude=()):
    times = sorted({t.strip() for t in (db.setting("slots") or "").split(",") if ":" in t})
    if not times:
        return []
    taken = {round(r["scheduled_at"] / 60) for r in db.q(
        "SELECT scheduled_at FROM posts WHERE scheduled_at > ?", (time.time(),))} | {round(e / 60) for e in exclude}
    out, day = [], datetime.now().replace(second=0, microsecond=0)
    for d in range(400):
        for hm in times:
            h, m = (int(v) for v in hm.split(":"))
            ts = (day + timedelta(days=d)).replace(hour=h, minute=m).timestamp()
            if ts > time.time() + 60 and round(ts / 60) not in taken:
                out.append(ts)
                if len(out) >= n:
                    return out
    return out


def probe(path):
    """Duración y resolución con ffprobe si está instalado; si no, se omite."""
    try:
        resolved = str(Path(path).resolve())
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                              "stream=width,height:format=duration", "-of", "json", resolved],
                             capture_output=True, text=True, timeout=60).stdout
        d = json.loads(out)
        st = (d.get("streams") or [{}])[0]
        return float(d.get("format", {}).get("duration") or 0) or None, st.get("width"), st.get("height")
    except Exception:
        return None, None, None


def _posts(where, args, order):
    posts = db.q(f"SELECT * FROM posts {where} ORDER BY {order} LIMIT 300", args)
    if not posts:
        return []
    ids = [p["id"] for p in posts]
    targets = db.q(f"""SELECT t.*, a.platform, a.name AS account_name, a.avatar, a.status AS account_status,
                       a.enabled AS account_enabled FROM targets t JOIN accounts a ON a.id=t.account_id
                       WHERE t.post_id IN ({','.join('?' * len(ids))}) ORDER BY a.platform""", ids)
    by_post = {}
    for t in targets:
        t["progress"] = worker.PROGRESS.get(t["id"])
        t.pop("resume", None)
        by_post.setdefault(t["post_id"], []).append(t)
    for p in posts:
        p["options"] = db.loads(p["options"])
        p["targets"] = by_post.get(p["id"], [])
        p["video_exists"] = os.path.exists(p["video_path"])
    return posts


@app.get("/api/posts")
def list_posts(view: str = "queue"):
    if view == "history":
        return _posts("""WHERE NOT EXISTS (SELECT 1 FROM targets t WHERE t.post_id=posts.id
                         AND t.status IN ('pending','running','processing'))""", (), "scheduled_at DESC")
    return _posts("""WHERE EXISTS (SELECT 1 FROM targets t WHERE t.post_id=posts.id
                     AND t.status IN ('pending','running','processing'))""", (), "scheduled_at ASC")


@app.get("/api/calendar")
def calendar(start: float, end: float):
    return _posts("WHERE scheduled_at BETWEEN ? AND ?", (start, end), "scheduled_at ASC")


@app.post("/api/posts")
def create_post(file: UploadFile = File(...), title: str = Form(""), description: str = Form(""),
                tags: str = Form(""), tiktok_caption: str = Form(""), instagram_caption: str = Form(""),
                facebook_caption: str = Form(""), account_ids: str = Form(...),
                schedule_mode: str = Form("now"), scheduled_at: float = Form(0), options: str = Form("{}")):
    try:
        ids = sorted({int(i) for i in account_ids.split(",") if i.strip()})
    except ValueError as exc:
        raise HTTPException(400, "Cuentas no válidas") from exc
    if not ids:
        raise HTTPException(400, "Elige al menos una cuenta")
    found_accs = db.q(f"SELECT id, platform FROM accounts WHERE id IN ({','.join('?' * len(ids))})", ids)
    if len(found_accs) != len(ids):
        raise HTTPException(400, "Alguna de las cuentas elegidas no existe")
    safe_name = Path(file.filename or "video").name[:255]
    ext = Path(safe_name).suffix.lower()
    if ext not in VIDEO_EXT:
        raise HTTPException(400, f"Formato no soportado ({ext}); usa {', '.join(sorted(VIDEO_EXT))}")
    db.VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(db.VIDEOS_DIR, 0o700)
    dest = db.VIDEOS_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}{ext}"
    size = 0
    try:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(dest, flags, 0o600)
        with os.fdopen(fd, "wb") as out:
            while chunk := file.file.read(4 * 1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(413, f"El vídeo supera el límite máximo ({MAX_UPLOAD_BYTES // (1024 * 1024)} MB)")
                out.write(chunk)
        when = {"now": time.time(), "at": scheduled_at}.get(schedule_mode)
        if schedule_mode == "slot":
            slots = next_slots(1)
            when = slots[0] if slots else time.time()
        duration, w, h = probe(dest)
        now = time.time()
        post_id = db.x("""INSERT INTO posts(video_path, original_name, size, duration, width, height, title, description,
                          tags, tiktok_caption, instagram_caption, facebook_caption, options, scheduled_at, created_at)
                          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (str(dest), safe_name, size, duration, w, h, title.strip(), description.strip(),
                        tags.strip(), tiktok_caption.strip(), instagram_caption.strip(), facebook_caption.strip(),
                        json.dumps(db.loads(options)), when or now, now))
        for acc_id in ids:
            db.x("INSERT INTO targets(post_id, account_id, status, updated_at) VALUES(?,?, 'pending', ?)",
                 (post_id, acc_id, now))
    except Exception:
        try:
            dest.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    db.log("info", f"Encolado «{title or safe_name}» para {len(ids)} cuenta(s) el "
                   f"{datetime.fromtimestamp(when or now):%d/%m %H:%M}", post_id)
    worker.WAKE.set()
    warn = []
    if duration and duration > 180:
        warn.append("Dura más de 3 min: YouTube no lo tratará como Short")
    if w and h and w > h:
        warn.append("El vídeo es horizontal: los Shorts deben ser verticales o cuadrados")
    plats = {r["platform"] for r in found_accs}
    if duration and duration > 90 and plats & {"facebook", "instagram"}:
        warn.append("Dura más de 90 s: Facebook lo rechazará e Instagram no lo mostrará como Reel corto")
    return {"id": post_id, "scheduled_at": when, "warnings": warn}


@app.patch("/api/posts/{post_id}")
async def patch_post(post_id: int, request: Request):
    body = await request.json()
    fields = {k: body[k] for k in ("title", "description", "tags", "tiktok_caption", "instagram_caption",
                                   "facebook_caption", "scheduled_at") if k in body}
    if "options" in body:
        fields["options"] = json.dumps(body["options"])
    db.update("posts", post_id, **fields)
    worker.WAKE.set()
    return {"ok": True}


@app.post("/api/posts/{post_id}/now")
def post_now(post_id: int):
    db.update("posts", post_id, scheduled_at=time.time())
    db.x("UPDATE targets SET next_try_at=0 WHERE post_id=? AND status='pending'", (post_id,))
    worker.WAKE.set()
    return {"ok": True}


@app.delete("/api/posts/{post_id}")
def delete_post(post_id: int, keep_file: bool = False):
    p = db.one("SELECT * FROM posts WHERE id=?", (post_id,))
    if not p:
        raise HTTPException(404)
    if db.one("SELECT 1 FROM targets WHERE post_id=? AND status='running'", (post_id,)):
        raise HTTPException(409, "Se está subiendo ahora mismo; espera a que termine")
    db.x("DELETE FROM posts WHERE id=?", (post_id,))
    if not keep_file:
        safe_path = db.safe_child_path(db.VIDEOS_DIR, p["video_path"])
        if safe_path and safe_path.is_file():
            safe_path.unlink()
    return {"ok": True}


@app.post("/api/targets/{target_id}/remote")
async def update_remote(target_id: int, request: Request):
    """Cambia en la plataforma un vídeo ya publicado: visibilidad y/o título y descripción (de momento YouTube)."""
    body = await request.json()
    t = db.one("SELECT * FROM targets WHERE id=?", (target_id,))
    if not t or t["status"] != "done" or not t["remote_id"]:
        raise HTTPException(400, "Este envío aún no está publicado")
    acc = db.one("SELECT * FROM accounts WHERE id=?", (t["account_id"],))
    if acc["platform"] != "youtube":
        raise HTTPException(400, f"Editar vídeos publicados aún no está disponible para {acc['platform']}")
    post = db.one("SELECT * FROM posts WHERE id=?", (t["post_id"],))
    texts = body.get("sync_text")
    try:
        privacy = youtube.update_video(acc, t["remote_id"], privacy=body.get("privacy"),
                                       title=post["title"] if texts else None,
                                       description=post["description"] if texts else None)
    except (PermanentError, AuthError, RuntimeError) as e:
        raise HTTPException(400, str(e)) from e
    opts = db.loads(post["options"]) | {"yt_privacy": privacy}
    db.update("posts", post["id"], options=json.dumps(opts))
    db.log("info", f"YouTube actualizado ({privacy}{', textos' if texts else ''}): {t['url']}", post["id"], acc["id"])
    return {"ok": True, "privacy": privacy}


@app.get("/api/posts/{post_id}/frame")
def post_frame(post_id: int, at: str = "end", w: int = 480):
    """Fotograma del vídeo para elegir miniatura (at = end | start | segundos)."""
    p = db.one("SELECT video_path, duration FROM posts WHERE id=?", (post_id,))
    safe_path = db.safe_child_path(db.VIDEOS_DIR, p["video_path"]) if p else None
    if not safe_path or not safe_path.is_file():
        raise HTTPException(404, "El vídeo local ya no existe")
    try:
        return FileResponse(thumbs.frame(safe_path, at, p["duration"], width=min(max(w, 160), 1280)),
                            media_type="image/jpeg")
    except (ValueError, subprocess.SubprocessError) as e:
        raise HTTPException(400, f"No se pudo sacar ese fotograma: {e}") from e


@app.post("/api/posts/{post_id}/thumbnail")
async def post_thumbnail(post_id: int, request: Request):
    """Guarda el momento de la miniatura y, si ya está publicado en YouTube, la cambia allí."""
    at = str((await request.json()).get("at", "end"))
    p = db.one("SELECT * FROM posts WHERE id=?", (post_id,))
    if not p:
        raise HTTPException(404)
    try:
        thumbs.resolve(at, p["duration"])
    except ValueError as e:
        raise HTTPException(400, "Momento no válido") from e
    db.update("posts", post_id, options=json.dumps(db.loads(p["options"]) | {"thumb_at": at}))
    done = db.q("""SELECT t.id FROM targets t JOIN accounts a ON a.id=t.account_id
                   WHERE t.post_id=? AND t.status='done' AND a.platform='youtube' AND t.remote_id IS NOT NULL""",
                (post_id,))
    results = [worker.apply_thumbnail(r["id"]) for r in done]
    if done and not all(results):
        err = db.one("SELECT error FROM targets WHERE id=?", (done[0]["id"],))["error"]
        raise HTTPException(400, err or "No se pudo aplicar la miniatura")
    return {"ok": True, "applied": len(done)}


@app.post("/api/targets/{target_id}/retry")
def retry_target(target_id: int):
    db.update("targets", target_id, status="pending", attempts=0, next_try_at=0, error=None)
    worker.WAKE.set()
    return {"ok": True}


@app.post("/api/targets/{target_id}/cancel")
def cancel_target(target_id: int):
    db.x("UPDATE targets SET status='cancelled' WHERE id=? AND status IN ('pending','error')", (target_id,))
    return {"ok": True}


@app.get("/video/{post_id}")
def video(post_id: int):
    p = db.one("SELECT video_path FROM posts WHERE id=?", (post_id,))
    safe_path = db.safe_child_path(db.VIDEOS_DIR, p["video_path"]) if p else None
    if not safe_path or not safe_path.is_file():
        raise HTTPException(404)
    return FileResponse(safe_path)


# ---------- plantillas, ajustes, registro, copia ----------

@app.get("/api/templates")
def templates():
    return db.q("SELECT * FROM templates ORDER BY name")


@app.post("/api/templates")
async def save_template(request: Request):
    b = await request.json()
    vals = (b.get("name", "Plantilla"), b.get("title", ""), b.get("description", ""), b.get("tags", ""),
            b.get("tiktok_caption", ""))
    if b.get("id"):
        db.x("UPDATE templates SET name=?, title=?, description=?, tags=?, tiktok_caption=? WHERE id=?",
             (*vals, b["id"]))
        return {"id": b["id"]}
    return {"id": db.x("INSERT INTO templates(name,title,description,tags,tiktok_caption) VALUES(?,?,?,?,?)", vals)}


@app.delete("/api/templates/{tpl_id}")
def delete_template(tpl_id: int):
    db.x("DELETE FROM templates WHERE id=?", (tpl_id,))
    return {"ok": True}


@app.post("/api/settings")
async def save_settings(request: Request):
    body = await request.json()
    for k in SECRET_KEYS:  # el valor enmascarado significa "sin cambios"
        val = body.get(k)
        if isinstance(val, str) and val.startswith("••"):
            body.pop(k)
        elif val is None:
            body.pop(k, None)
    clean = {k: (v.strip() if isinstance(v, str) else v) for k, v in body.items()}
    if "meta_graph_version" in clean and clean["meta_graph_version"]:
        if not _META_VERSION_RE.match(str(clean["meta_graph_version"])):
            raise HTTPException(400, "Versión de Graph API no válida (usa formato v26.0)")
    for url_key, allow_empty in (("public_url", False), ("app_link", True)):
        if url_key in clean:
            raw = str(clean[url_key] or "")
            if not raw and allow_empty:
                continue
            parsed = urlparse(raw)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise HTTPException(400, f"URL no válida para {url_key} (usa http:// o https://)")
    db.set_settings(clean)
    return {"ok": True}


@app.get("/api/series/references")
def series_references():
    return series_config.list_references()


# ---------- automatizaciones (series) ----------

def _series_summary(row):
    r = series_config.series_row(row)
    r["running"] = r["id"] in series_scheduler.RUNNING or r["status"] == "running"
    r["next_publish_at"] = series_scheduler.next_publish(r) if r["enabled"] else None
    r.pop("content")
    return r


@app.get("/api/catalog")
def catalog():
    return series_config.catalog()


@app.get("/api/series")
def list_series():
    return [series_config.series_row(r) for r in db.q("SELECT * FROM series ORDER BY id")]


@app.get("/api/series/{series_id}")
def get_series(series_id: int):
    s = series_scheduler.get(series_id)
    if not s:
        raise HTTPException(404)
    return s


@app.post("/api/series")
async def create_series(request: Request):
    body = await request.json()
    src = series_scheduler.get(int(body["copy_from"])) if body.get("copy_from") else None
    base = {k: src[k] for k in ("country", "language", "timezone", "publish_time", "prepare_minutes", "weekdays",
                                "options", "content")} if src else {}
    try:
        clean = series_config.validate_series({**base, **body, "enabled": 0, "account_ids": body.get("account_ids", [])})
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(400, str(exc)) from exc
    now = time.time()
    cols = {**clean, "kind": "daily_series", "status": "paused", "message": "Lista para configurar.",
            "created_at": now, "updated_at": now}
    sid = db.x(f"INSERT INTO series({','.join(cols)}) VALUES({','.join('?' * len(cols))})", tuple(cols.values()))
    return series_scheduler.get(sid)


@app.patch("/api/series/{series_id}")
async def patch_series(series_id: int, request: Request):
    current = series_scheduler.get(series_id)
    if not current:
        raise HTTPException(404)
    try:
        clean = series_config.validate_series(await request.json(), current)
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(400, str(exc)) from exc
    if clean["enabled"] and not current["enabled"]:
        clean |= {"status": "waiting", "message": "Activa: se preparará antes de la próxima hora de publicación."}
    elif not clean["enabled"] and current["enabled"]:
        clean |= {"status": "paused", "message": "Pausada."}
    db.update("series", series_id, **clean)
    return series_scheduler.get(series_id)


@app.delete("/api/series/{series_id}")
def delete_series(series_id: int):
    if series_id in series_scheduler.RUNNING:
        raise HTTPException(409, "Se está generando ahora mismo; espera a que termine")
    db.x("DELETE FROM series WHERE id=?", (series_id,))
    return {"ok": True}


@app.post("/api/series/{series_id}/run")
def run_series(series_id: int, queue: bool = False, test: bool = False):
    """Ejecuta el generador externo para hoy: vista previa (queue=false), publicar a la hora configurada
    (queue=true) o prueba privada en YouTube (test=true)."""
    s = series_scheduler.get(series_id)
    if not s:
        raise HTTPException(404)
    if not series_scheduler.is_generator_configured():
        raise HTTPException(
            400,
            "No hay generador externo configurado. Define AUTOSHORTS_GENERATOR_SCRIPT "
            "para usar la generación automática o sube vídeos manualmente desde Publicar.",
        )
    if not series_scheduler.start_run(series_id, _stop, queue, test):
        raise HTTPException(409, "Ya se está generando")
    return {"ok": True}


@app.get("/api/series/{series_id}/video")
def series_video(series_id: int):
    s = series_scheduler.get(series_id)
    prefix = series_scheduler.VIDEO_PREFIX
    out_dir = series_scheduler.output_dir(s) if s else None
    vids = sorted(out_dir.glob(f"{prefix}-*[0-9].mp4")) if out_dir else []
    safe_vid = db.safe_child_path(out_dir, vids[-1]) if vids and out_dir else None
    if not safe_vid or not safe_vid.is_file():
        raise HTTPException(404, "Todavía no hay vídeo generado")
    return FileResponse(safe_vid)


@app.get("/api/series/{series_id}/sheet")
def series_sheet(series_id: int):
    s = series_scheduler.get(series_id)
    prefix = series_scheduler.VIDEO_PREFIX
    out_dir = series_scheduler.output_dir(s) if s else None
    sheets = sorted(out_dir.glob(f"{prefix}-*-youtube.txt")) if out_dir else []
    if not sheets or not out_dir:
        return {}
    safe_sheet = db.safe_child_path(out_dir, sheets[-1])
    if not safe_sheet or not safe_sheet.is_file():
        return {}
    guion = db.safe_child_path(out_dir, safe_sheet.with_name(safe_sheet.name.replace("-youtube.txt", "-guion.txt")))
    date_part = safe_sheet.name[len(prefix) + 1:len(prefix) + 11]
    return {**series_scheduler.read_sheet(safe_sheet), "date": date_part,
            "script": guion.read_text(encoding="utf-8") if guion and guion.is_file() else ""}


@app.get("/api/logs")
def logs(limit: int = 300, level: str = ""):
    limit = min(max(int(limit), 1), 1000)
    if level:
        return db.q("SELECT * FROM logs WHERE level=? ORDER BY id DESC LIMIT ?", (level, limit))
    return db.q("SELECT * FROM logs ORDER BY id DESC LIMIT ?", (limit,))


@app.get("/api/backup")
def download_backup():
    db.backup()
    latest = sorted(db.BACKUP_DIR.glob("autoshorts-*.db"))[-1]
    safe_latest = db.safe_child_path(db.BACKUP_DIR, latest)
    if not safe_latest or not safe_latest.is_file():
        raise HTTPException(404)
    return FileResponse(safe_latest, filename=safe_latest.name)
