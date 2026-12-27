"""YouTube Data API v3 vía REST directo (sin SDK de Google: menos dependencias que se rompan).
Subida reanudable: si se corta o se reinicia el PC, continúa desde el último byte confirmado."""
import json
import os
import time
from urllib.parse import urlencode

from . import db
from .common import AuthError, PermanentError, TIMEOUT, raise_for, session

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/youtube/v3"
UPLOAD = "https://www.googleapis.com/upload/youtube/v3/videos"
EDIT_SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"  # editar vídeos ya publicados (visibilidad, textos)
SCOPES = ("https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly "
          + EDIT_SCOPE)
CHUNK = 8 * 1024 * 1024  # múltiplo de 256 KiB, como exige Google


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
    return db.x("""INSERT INTO accounts(platform, external_id, name, avatar, stats, access_token, refresh_token,
                   token_expires_at, scopes, status, synced_at, created_at, updated_at)
                   VALUES('youtube',?,?,?,?,?,?,?,?, 'ok', ?, ?, ?)""",
                (ch["id"], fields["name"], fields["avatar"], fields["stats"], fields["access_token"],
                 fields["refresh_token"], fields["token_expires_at"], fields["scopes"], now, now, now))


def access_token(acc):
    if acc["access_token"] and acc["token_expires_at"] > time.time() + 300:
        return acc["access_token"]
    if not acc["refresh_token"]:
        raise AuthError("Sin refresh token; reconecta la cuenta")
    tok = _token_request({"refresh_token": acc["refresh_token"], "grant_type": "refresh_token"})
    db.update("accounts", acc["id"], access_token=tok["access_token"],
              token_expires_at=time.time() + tok.get("expires_in", 3600))
    acc["access_token"] = tok["access_token"]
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


def upload(acc, post, target, progress):
    """Sube el vídeo. Devuelve (video_id, url)."""
    opts = db.loads(post["options"])
    token = access_token(acc)
    path, size = post["video_path"], os.path.getsize(post["video_path"])
    s = session()

    title = (post["title"] or post["original_name"] or "Short").strip()
    vertical = not (post.get("width") and post.get("height") and post["width"] > post["height"])
    if (db.setting("youtube_add_shorts_tag") == "1" and vertical and not opts.get("yt_no_shorts_tag")
            and "#shorts" not in (title + (post["description"] or "")).lower()):
        title = (title[:91] + " #Shorts") if len(title) > 91 else title + " #Shorts"
    tags = [t.strip().lstrip("#") for t in (post["tags"] or "").replace(",", " ").split() if t.strip()]
    hashtags = " ".join("#" + t for t in tags)
    # Etiquetas de búsqueda (no se muestran): frases separadas por comas, sin añadirlas como hashtags.
    tags += [t.strip() for t in (opts.get("yt_tags") or "").split(",") if t.strip()]
    description = "\n\n".join(p for p in [post["description"] or "", hashtags] if p)

    upload_url = target["resume"]
    offset = 0
    if upload_url:  # ¿sesión previa a medio subir?
        offset = _query_offset(s, upload_url, token, size)
        if isinstance(offset, str):  # ya se había completado antes del corte
            db.update("targets", target["id"], resume=None)
            return offset, video_url(offset, post)
        if offset is None:
            upload_url = None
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
        publish_at = float(opts.get("yt_publish_at") or 0)
        if publish_at > time.time() + 120:
            # Programado en YouTube: se sube ya como privado y YouTube lo hace público a esa hora, aunque este PC
            # esté apagado o sin red en ese momento.
            meta["status"]["privacyStatus"] = "private"
            meta["status"]["publishAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(publish_at))
        r = s.post(UPLOAD, params={"uploadType": "resumable", "part": "snippet,status"}, json=meta, timeout=TIMEOUT,
                   headers={"Authorization": f"Bearer {token}", "X-Upload-Content-Length": str(size),
                            "X-Upload-Content-Type": "video/*"})
        raise_for(r, "iniciar subida YouTube")
        upload_url = r.headers["Location"]
        db.update("targets", target["id"], resume=upload_url)
        offset = 0

    with open(path, "rb") as f:
        while True:
            f.seek(offset)
            chunk = f.read(CHUNK)
            end = offset + len(chunk) - 1
            r = s.put(upload_url, data=chunk, timeout=TIMEOUT,
                      headers={"Authorization": f"Bearer {token}", "Content-Range": f"bytes {offset}-{end}/{size}"})
            if r.status_code == 308:
                rng = r.headers.get("Range")
                offset = int(rng.split("-")[1]) + 1 if rng else 0
                progress(offset / size)
                continue
            if r.status_code == 404:  # sesión de subida caducada
                db.update("targets", target["id"], resume=None)
            raise_for(r, "subida YouTube")
            vid = r.json()["id"]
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


def _query_offset(s, url, token, size):
    r = s.put(url, headers={"Authorization": f"Bearer {token}", "Content-Range": f"bytes */{size}"}, timeout=TIMEOUT)
    if r.status_code == 308:
        rng = r.headers.get("Range")
        return int(rng.split("-")[1]) + 1 if rng else 0
    if r.status_code in (200, 201):
        return r.json()["id"]
    return None  # sesión caducada: empezar de cero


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
    with open(image_path, "rb") as f:
        r = session().post(THUMBS, params={"videoId": video_id}, data=f.read(), timeout=TIMEOUT,
                           headers={"Authorization": f"Bearer {access_token(acc)}", "Content-Type": "image/jpeg"})
    if r.status_code in (403, 307) or "verif" in r.text.lower() and r.status_code >= 400:
        raise PermanentError("YouTube no deja poner miniaturas personalizadas hasta verificar el canal por teléfono "
                             "en youtube.com/verify (puede tardar hasta 24 h en activarse)")
    raise_for(r, "miniatura YouTube")


def video_url(video_id, post):
    """Enlace público: /shorts/ para vídeos verticales o cuadrados, /watch para los horizontales."""
    if post.get("width") and post.get("height") and post["width"] > post["height"]:
        return f"https://www.youtube.com/watch?v={video_id}"
    return f"https://youtube.com/shorts/{video_id}"
