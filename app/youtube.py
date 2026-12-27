"""YouTube Data API v3 vía REST directo (sin SDK de Google: menos dependencias que se rompan).
Subida reanudable: si se corta o se reinicia el PC, continúa desde el último byte confirmado."""
import json
import math
import os
import re
import time
from urllib.parse import urlencode, urlparse

from . import db, thumbs
from .common import AuthError, PermanentError, TIMEOUT, raise_for, session

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/youtube/v3"
UPLOAD = "https://www.googleapis.com/upload/youtube/v3/videos"
EDIT_SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"  # editar vídeos ya publicados (visibilidad, textos)
SCOPES = ("https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly "
          + EDIT_SCOPE)
CHUNK = 8 * 1024 * 1024  # múltiplo de 256 KiB, como exige Google
PUBLISH_AT_MIN_LEAD = 120  # margen mínimo en segundos para programar publishAt en YouTube


def _validate_upload_url(url: str, label: str) -> bool:
    """Parse and validate a YouTube resumable upload URL.

    Raises ``PermanentError`` if malformed; returns ``False`` if scheme, host,
    port, or userinfo are disallowed.
    """
    if not isinstance(url, str) or not url or any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in url):
        raise PermanentError(f"{label}: URL de subida no válida")
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError as exc:
        raise PermanentError(f"{label}: URL de subida no válida") from exc
    host = (parsed.hostname or "").lower()
    return (
        parsed.scheme == "https"
        and bool(host)
        and (host == "googleapis.com" or host.endswith(".googleapis.com"))
        and port in (None, 443)
        and parsed.username is None
        and parsed.password is None
    )


def redirect_uri():
    return db.setting("public_url").rstrip("/") + "/oauth/youtube/callback"


def auth_url(state):
    return AUTH_URL + "?" + urlencode({
        "client_id": db.setting("youtube_client_id"),
        "redirect_uri": redirect_uri(),
        "response_type": "code",
        "scope": SCOPES,
        "access_type": "offline",
        "prompt": "consent select_account",  # fuerza refresh_token y permite elegir otra cuenta/canal
        "include_granted_scopes": "true",
        "state": state,
    })


def _token_request(data):
    data |= {"client_id": db.setting("youtube_client_id"), "client_secret": db.setting("youtube_client_secret")}
    r = session().post(TOKEN_URL, data=data, timeout=TIMEOUT)
    if r.status_code in (400, 401) and "invalid_grant" in r.text:
        raise AuthError("Google revocó o caducó el permiso; reconecta la cuenta")
    raise_for(r, "token Google")
    return r.json()


def connect(code):
    """Canjea el code OAuth, lee el canal y guarda/actualiza la cuenta."""
    tok = _token_request({"code": code, "grant_type": "authorization_code", "redirect_uri": redirect_uri()})
    ch = _channel(tok["access_token"])
    if not ch:
        raise PermanentError("Esta cuenta de Google no tiene canal de YouTube")
    now = time.time()
    existing = db.one("SELECT id, refresh_token FROM accounts WHERE platform='youtube' AND external_id=?", (ch["id"],))
    fields = dict(access_token=tok["access_token"],
                  refresh_token=tok.get("refresh_token") or (existing or {}).get("refresh_token"),
                  token_expires_at=now + tok.get("expires_in", 3600), scopes=tok.get("scope", ""),
                  status="ok", last_error=None, synced_at=now, **_profile_fields(ch))
    if existing:
        db.update("accounts", existing["id"], **fields)
        return existing["id"]
    acc_id = db.x(
        """INSERT INTO accounts(platform, external_id, status, created_at, updated_at)
           VALUES('youtube',?, 'ok', ?, ?)""",
        (ch["id"], now, now),
    )
    db.update("accounts", acc_id, **fields)
    return acc_id


def access_token(acc):
    if acc["access_token"] and acc["token_expires_at"] > time.time() + 300:
        return acc["access_token"]
    if not acc["refresh_token"]:
        raise AuthError("Sin refresh token; reconecta la cuenta")
    tok = _token_request({"refresh_token": acc["refresh_token"], "grant_type": "refresh_token"})
    expires_at = time.time() + tok.get("expires_in", 3600)
    db.update("accounts", acc["id"], access_token=tok["access_token"],
              token_expires_at=expires_at)
    acc["access_token"] = tok["access_token"]
    acc["token_expires_at"] = expires_at
    return tok["access_token"]


def _channel(token):
    r = session().get(f"{API}/channels", params={"part": "snippet,statistics", "mine": "true"},
                      headers={"Authorization": f"Bearer {token}"}, timeout=TIMEOUT)
    raise_for(r, "canal YouTube")
    items = r.json().get("items", [])
    return items[0] if items else None


def _profile_fields(ch):
    sn, st = ch.get("snippet", {}), ch.get("statistics", {})
    return dict(name=sn.get("title"), avatar=sn.get("thumbnails", {}).get("default", {}).get("url"),
                stats=json.dumps({"Suscriptores": st.get("subscriberCount"), "Vídeos": st.get("videoCount"),
                                  "Visualizaciones": st.get("viewCount")}))


def sync(acc):
    ch = _channel(access_token(acc))
    if ch:
        db.update("accounts", acc["id"], synced_at=time.time(), status="ok", last_error=None, **_profile_fields(ch))


def parse_publish_at(opts: dict) -> float:
    """Return a finite positive Unix timestamp for yt_publish_at, or 0.0 if unset/invalid."""
    raw = opts.get("yt_publish_at") if isinstance(opts, dict) else None
    if isinstance(raw, bool) or raw in (None, ""):
        return 0.0
    try:
        ts = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(ts) or ts <= 0:
        return 0.0
    try:
        time.gmtime(ts)
        time.localtime(ts)
    except (OSError, OverflowError, ValueError):
        return 0.0
    return ts


def format_title_description(post, opts=None):
    """Format (title, description, tags) consistently for upload and remote sync."""
    opts = db.loads_dict(post.get("options")) if opts is None else (opts if isinstance(opts, dict) else {})
    title = (post.get("title") or post.get("original_name") or "Short").strip()
    vertical = not (post.get("width") and post.get("height") and post["width"] > post["height"])
    if (db.setting("youtube_add_shorts_tag") == "1" and vertical and not opts.get("yt_no_shorts_tag")
            and "#shorts" not in (title + (post.get("description") or "")).lower()):
        title = (title[:91] + " #Shorts") if len(title) > 91 else title + " #Shorts"
    tags = [t.strip().lstrip("#") for t in (post.get("tags") or "").replace(",", " ").split() if t.strip()]
    hashtags = " ".join("#" + t for t in tags)
    # Etiquetas de búsqueda (no se muestran): frases separadas por comas, sin añadirlas como hashtags.
    raw_yt_tags = opts.get("yt_tags")
    if isinstance(raw_yt_tags, str):
        tags += [t.strip() for t in raw_yt_tags.split(",") if t.strip()]
    description = "\n\n".join(p for p in [post.get("description") or "", hashtags] if p)
    return title, description, tags


def upload(acc, post, target, progress):
    """Sube el vídeo. Devuelve (video_id, url)."""
    opts = db.loads_dict(post["options"])
    token = access_token(acc)
    safe_path = db.safe_child_path(db.VIDEOS_DIR, post["video_path"])
    if not safe_path or not safe_path.is_file():
        raise PermanentError("El archivo de vídeo no existe o está fuera del directorio permitido")
    path, size = str(safe_path), safe_path.stat().st_size
    if size <= 0:
        raise PermanentError("El archivo de vídeo está vacío")
    s = session()

    title, description, tags = format_title_description(post, opts)

    upload_url = target["resume"]
    offset = 0
    if upload_url:  # ¿sesión previa a medio subir?
        try:
            offset = _query_offset(s, upload_url, token, size)
        except PermanentError:
            db.update("targets", target["id"], resume=None)
            offset = None
        if isinstance(offset, str):  # ya se había completado antes del corte
            db.update("targets", target["id"], resume=None)
            return offset, video_url(offset, post)
        if offset is None or (size > 0 and offset >= size):
            db.update("targets", target["id"], resume=None)
            upload_url = None
            offset = 0
    if not upload_url:
        meta = {
            "snippet": {"title": title[:100], "description": description[:5000], "tags": _fit_tags(tags),
                        "categoryId": opts.get("yt_category", "22")},
            "status": {"privacyStatus": opts.get("yt_privacy", "public"),
                       "selfDeclaredMadeForKids": bool(opts.get("yt_kids", False)),
                       "embeddable": True},
        }
        if opts.get("language"):  # ayuda a YouTube a recomendarlo a quien habla ese idioma
            meta["snippet"] |= {"defaultLanguage": opts["language"], "defaultAudioLanguage": opts["language"]}
        # Aviso de «contenido alterado o sintético»: se declara siempre de forma explícita (por defecto, no).
        meta["status"]["containsSyntheticMedia"] = bool(opts.get("yt_synthetic"))
        publish_at = parse_publish_at(opts)
        if publish_at > time.time() + PUBLISH_AT_MIN_LEAD:
            # Programado en YouTube: se sube ya como privado y YouTube lo hace público a esa hora, aunque este PC
            # esté apagado o sin red en ese momento.
            meta["status"]["privacyStatus"] = "private"
            meta["status"]["publishAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(publish_at))
        r = s.post(UPLOAD, params={"uploadType": "resumable", "part": "snippet,status"}, json=meta, timeout=TIMEOUT,
                   allow_redirects=False,
                   headers={"Authorization": f"Bearer {token}", "X-Upload-Content-Length": str(size),
                            "X-Upload-Content-Type": "video/*"})
        raise_for(r, "iniciar subida YouTube")
        if not (200 <= r.status_code < 300):
            raise RuntimeError(f"iniciar subida YouTube: HTTP inesperado {r.status_code}")
        upload_url = r.headers.get("Location")
        if not upload_url:
            raise RuntimeError("iniciar subida YouTube: falta la cabecera Location")
        if not _validate_upload_url(upload_url, "YouTube"):
            raise PermanentError("YouTube devolvió una URL de subida no segura")
        db.update("targets", target["id"], resume=upload_url)
        offset = 0

    stalled = 0
    with open(path, "rb") as f:
        while True:
            token = access_token(acc)
            f.seek(offset)
            chunk = f.read(CHUNK)
            if not chunk and offset < size:
                raise RuntimeError("subida YouTube: el archivo de vídeo está truncado")
            end = offset + len(chunk) - 1
            r = s.put(upload_url, data=chunk, timeout=TIMEOUT, allow_redirects=False,
                      headers={"Authorization": f"Bearer {token}", "Content-Range": f"bytes {offset}-{end}/{size}"})
            if r.status_code == 308:
                new_offset = _parse_range_offset(r.headers.get("Range"), size)
                if new_offset <= offset or (size > 0 and new_offset >= size):
                    stalled += 1
                    if stalled >= 3:
                        raise RuntimeError("subida YouTube: la subida no avanza tras varios intentos (HTTP 308)")
                else:
                    stalled = 0
                    offset = new_offset
                progress(offset / size if size > 0 else 0.0)
                continue
            if r.status_code == 404:  # sesión de subida caducada: reintentar desde byte 0
                db.update("targets", target["id"], resume=None)
                raise RuntimeError("Subida YouTube: sesión de subida caducada (HTTP 404); se reintentará desde cero")
            raise_for(r, "subida YouTube")
            if not (200 <= r.status_code < 300):
                raise RuntimeError(f"subida YouTube: HTTP inesperado {r.status_code}")
            try:
                body = r.json()
            except ValueError as exc:
                raise RuntimeError("subida YouTube: respuesta JSON no válida") from exc
            vid = body.get("id") if isinstance(body, dict) else None
            if not vid:
                raise RuntimeError("subida YouTube: respuesta sin id de vídeo")
            db.update("targets", target["id"], resume=None)
            return vid, video_url(vid, post)


def _fit_tags(tags):
    """YouTube limita las etiquetas a 500 caracteres en total (las que llevan espacios cuentan las comillas)."""
    out, total = [], 0
    for t in dict.fromkeys(tags):
        cost = len(t) + (2 if " " in t else 0) + (1 if out else 0)
        if total + cost > 500:
            break
        out.append(t)
        total += cost
    return out


def _parse_range_offset(rng: str | None, size: int | None = None) -> int:
    if not rng:
        return 0
    m = re.match(r"^\s*bytes=0-(\d+)\s*$", rng)
    if not m:
        return 0
    end = int(m.group(1))
    if size is not None and end >= size:
        return 0
    return end + 1


def _query_offset(s, url, token, size):
    if not _validate_upload_url(url, "URL de reanudación de YouTube"):
        return None
    r = s.put(url, headers={"Authorization": f"Bearer {token}", "Content-Range": f"bytes */{size}"},
              timeout=TIMEOUT, allow_redirects=False)
    if r.status_code == 308:
        offset = _parse_range_offset(r.headers.get("Range"), size)
        if size > 0 and offset >= size:
            return None
        return offset
    if 200 <= r.status_code < 300:
        try:
            body = r.json()
        except ValueError as exc:
            raise RuntimeError("estado subida YouTube: respuesta JSON no válida") from exc
        vid = body.get("id") if isinstance(body, dict) else None
        if not vid:
            raise RuntimeError("estado subida YouTube: respuesta sin id de vídeo")
        return vid
    if r.status_code in (404, 410):
        return None  # sesión caducada: empezar de cero
    raise_for(r, "estado subida YouTube")
    return None


def can_edit(acc):
    return EDIT_SCOPE in (acc.get("scopes") or "")


def update_video(acc, video_id, privacy=None, title=None, description=None):
    """Cambia visibilidad y/o textos de un vídeo ya publicado. Devuelve la visibilidad final."""
    if not can_edit(acc):
        raise PermanentError("Falta el permiso de edición: reconecta el canal en Cuentas para poder cambiar vídeos "
                             "ya publicados desde AutoShorts")
    token = access_token(acc)
    s = session()
    h = {"Authorization": f"Bearer {token}"}
    r = s.get(f"{API}/videos", params={"part": "snippet,status", "id": video_id}, headers=h, timeout=TIMEOUT)
    raise_for(r, "leer vídeo YouTube")
    items = r.json().get("items") or []
    if not items:
        raise PermanentError("El vídeo ya no existe en YouTube (¿se borró desde la app o Studio?)")
    v = items[0]
    sn, st = v["snippet"], v["status"]
    parts = []
    body = {"id": video_id}
    if title is not None or description is not None:
        snippet = {k: sn[k] for k in ("title", "description", "categoryId", "tags", "defaultLanguage",
                                      "defaultAudioLanguage") if k in sn}
        if title is not None:
            snippet["title"] = title[:100]
        if description is not None:
            snippet["description"] = description[:5000]
        body["snippet"] = snippet
        parts.append("snippet")
    if privacy is not None:
        if privacy not in ("public", "unlisted", "private"):
            raise PermanentError("Visibilidad no válida")
        # status se reemplaza entero: se conservan los campos que ya tenía
        body["status"] = {k: st[k] for k in ("embeddable", "license", "publicStatsViewable",
                                             "selfDeclaredMadeForKids", "containsSyntheticMedia") if k in st}
        body["status"]["privacyStatus"] = privacy
        parts.append("status")
    if not parts:
        return st.get("privacyStatus")
    r = s.put(f"{API}/videos", params={"part": ",".join(parts)}, json=body, headers=h, timeout=TIMEOUT)
    raise_for(r, "actualizar vídeo YouTube")
    return r.json().get("status", {}).get("privacyStatus", privacy or st.get("privacyStatus"))


def existing(acc, video_ids):
    """De una lista de ids, devuelve {id: visibilidad} de los que siguen en YouTube (1 unidad de cuota por 50)."""
    out, token = {}, access_token(acc)
    for i in range(0, len(video_ids), 50):
        r = session().get(f"{API}/videos", params={"part": "status", "id": ",".join(video_ids[i:i + 50])},
                          headers={"Authorization": f"Bearer {token}"}, timeout=TIMEOUT)
        raise_for(r, "comprobar vídeos YouTube")
        out |= {it["id"]: it["status"]["privacyStatus"] for it in r.json().get("items", [])}
    return out


THUMBS = "https://www.googleapis.com/upload/youtube/v3/thumbnails/set"


def set_thumbnail(acc, video_id, image_path):
    """Sube la miniatura. YouTube exige el canal verificado por teléfono (youtube.com/verify)."""
    safe_img = db.safe_child_path(thumbs.CACHE, image_path)
    if not safe_img or not safe_img.is_file():
        raise PermanentError("Ruta de miniatura no válida o inexistente")
    with open(safe_img, "rb") as f:
        r = session().post(THUMBS, params={"videoId": video_id}, data=f.read(), timeout=TIMEOUT,
                           allow_redirects=False,
                           headers={"Authorization": f"Bearer {access_token(acc)}", "Content-Type": "image/jpeg"})
    if r.status_code == 307 or (r.status_code >= 400 and "verif" in r.text.lower()):
        raise PermanentError("YouTube no deja poner miniaturas personalizadas hasta verificar el canal por teléfono "
                             "en youtube.com/verify (puede tardar hasta 24 h en activarse)")
    raise_for(r, "miniatura YouTube")


def video_url(video_id, post):
    """Enlace público: /shorts/ para vídeos verticales o cuadrados, /watch para los horizontales."""
    if post.get("width") and post.get("height") and post["width"] > post["height"]:
        return f"https://www.youtube.com/watch?v={video_id}"
    return f"https://youtube.com/shorts/{video_id}"
