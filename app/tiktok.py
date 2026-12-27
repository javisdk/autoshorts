"""TikTok Content Posting API v2 (oficial). Dos modos:
  - direct: publica directamente (scope video.publish)
  - inbox:  manda el vídeo como borrador a la bandeja de TikTok (scope video.upload); terminas en el móvil.
Apps sin auditar solo pueden publicar en privado (SELF_ONLY); ver README."""
import json
import os
import time
from urllib.parse import parse_qs, urlencode, urlparse

from . import db, secrets as app_secrets
from .common import AuthError, PermanentError, TIMEOUT, raise_for, session

AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
API = "https://open.tiktokapis.com/v2"
MB = 1024 * 1024

AUTH_CODES = {"access_token_invalid", "scope_not_authorized", "token_not_authorized_for_specified_scope"}
RETRY_CODES = {"rate_limit_exceeded", "spam_risk_too_many_posts", "spam_risk_too_many_pending_share", "internal_error"}


def redirect_uri():
    return db.setting("tiktok_redirect_uri").strip() or db.setting("public_url").rstrip("/") + "/oauth/tiktok/callback"


def auth_url(state):
    return AUTH_URL + "?" + urlencode({
        "client_key": db.setting("tiktok_client_key"),
        "scope": db.setting("tiktok_scopes"),
        "response_type": "code",
        "redirect_uri": redirect_uri(),
        "state": state,
        "disable_auto_auth": 1,  # deja elegir otra cuenta en vez de reutilizar la sesión abierta
    })


def parse_pasted_url(url):
    """Para cuando el redirect URI no es este localhost: el usuario pega la URL a la que llegó."""
    try:
        qs = parse_qs(urlparse(url.strip()).query)
    except ValueError:
        return None, None
    return (qs.get("code") or [None])[0], (qs.get("state") or [None])[0]


def _check(resp, what):
    if 300 <= resp.status_code < 400:
        raise RuntimeError(f"Redirección inesperada ({resp.status_code}) en {what}")
    try:
        body = resp.json()
    except ValueError:
        raise_for(resp, what)
        raise RuntimeError(f"{what}: respuesta no JSON")
    if not isinstance(body, dict):
        if resp.status_code >= 500 or resp.status_code == 429:
            raise RuntimeError(f"{what}: HTTP {resp.status_code}")
        if resp.status_code >= 400:
            raise PermanentError(f"{what}: HTTP {resp.status_code} {app_secrets.redact(resp.text[:300])}")
        raise RuntimeError(f"{what}: respuesta JSON inesperada")
    err = body.get("error") or {}
    code = err.get("code", "ok") if isinstance(err, dict) else err
    if code in ("ok", "", None) and resp.status_code < 400:
        return body.get("data", body)
    raw_msg = err.get('message', '') if isinstance(err, dict) else body.get('error_description', '')
    msg = f"{what}: {code} {app_secrets.redact(raw_msg)}"
    if code in AUTH_CODES or resp.status_code == 401 or code == "invalid_grant":
        raise AuthError(msg)
    if code in RETRY_CODES or resp.status_code >= 500 or resp.status_code == 429:
        raise RuntimeError(msg)
    raise PermanentError(msg)


def _token_request(data):
    data |= {"client_key": db.setting("tiktok_client_key"), "client_secret": db.setting("tiktok_client_secret")}
    r = session().post(f"{API}/oauth/token/", data=data, timeout=TIMEOUT,
                       headers={"Content-Type": "application/x-www-form-urlencoded"})
    return _check(r, "token TikTok")


def _save_tokens(acc_id, tok):
    now = time.time()
    expires_at = now + tok.get("expires_in", 86400)
    refresh_expires_at = now + tok.get("refresh_expires_in", 365 * 86400)
    fields = dict(
        access_token=tok["access_token"],
        refresh_token=tok["refresh_token"],
        token_expires_at=expires_at,
        refresh_expires_at=refresh_expires_at,
        status="ok",
        last_error=None,
    )
    scope = tok.get("scope")
    if scope:
        fields["scopes"] = scope
    db.update("accounts", acc_id, **fields)
    return expires_at, refresh_expires_at, scope


def connect(code):
    tok = _token_request({"code": code, "grant_type": "authorization_code", "redirect_uri": redirect_uri()})
    now = time.time()
    existing = db.one("SELECT id FROM accounts WHERE platform='tiktok' AND external_id=?", (tok["open_id"],))
    acc_id = existing["id"] if existing else db.x(
        "INSERT INTO accounts(platform, external_id, created_at, updated_at) VALUES('tiktok',?,?,?)",
        (tok["open_id"], now, now))
    _save_tokens(acc_id, tok)
    try:
        sync(db.one("SELECT * FROM accounts WHERE id=?", (acc_id,)))
    except Exception as e:  # la cuenta queda conectada aunque falle el perfil
        db.log("warn", f"TikTok conectado pero no se pudo leer el perfil: {e}", account_id=acc_id)
    return acc_id


def access_token(acc):
    if acc["access_token"] and acc["token_expires_at"] > time.time() + 300:
        return acc["access_token"]
    return refresh(acc)


def refresh(acc):
    if not acc["refresh_token"] or (acc["refresh_expires_at"] and acc["refresh_expires_at"] < time.time()):
        raise AuthError("El permiso de TikTok caducó; reconecta la cuenta")
    tok = _token_request({"refresh_token": acc["refresh_token"], "grant_type": "refresh_token"})
    expires_at, refresh_expires_at, scope = _save_tokens(acc["id"], tok)
    acc["access_token"] = tok["access_token"]
    acc["refresh_token"] = tok["refresh_token"]
    acc["token_expires_at"] = expires_at
    acc["refresh_expires_at"] = refresh_expires_at
    if scope:
        acc["scopes"] = scope
    return tok["access_token"]


def _post(token, path, payload, what):
    r = session().post(f"{API}{path}", json=payload, timeout=TIMEOUT,
                       headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"})
    return _check(r, what)


def sync(acc):
    token = access_token(acc)
    scopes = acc.get("scopes") or ""
    fields = ["open_id", "avatar_url", "display_name"]
    if "user.info.profile" in scopes:
        fields += ["username", "profile_deep_link"]
    if "user.info.stats" in scopes:
        fields += ["follower_count", "following_count", "likes_count", "video_count"]
    r = session().get(f"{API}/user/info/", params={"fields": ",".join(fields)}, timeout=TIMEOUT,
                      headers={"Authorization": f"Bearer {token}"})
    u = _check(r, "perfil TikTok").get("user", {})
    stats = {k: u.get(v) for k, v in [("Seguidores", "follower_count"), ("Siguiendo", "following_count"),
                                      ("Me gusta", "likes_count"), ("Vídeos", "video_count")] if v in u}
    if "video.publish" in scopes:
        try:
            ci = creator_info(token)
            if ci.get("max_video_post_duration_sec") is not None:
                stats["Duración máx."] = f"{ci['max_video_post_duration_sec']} s"
        except Exception:
            pass
    db.update("accounts", acc["id"], name=u.get("display_name"), nickname=u.get("username"),
              avatar=u.get("avatar_url"), stats=json.dumps(stats), synced_at=time.time(), status="ok",
              last_error=None)


def creator_info(token):
    return _post(token, "/post/publish/creator_info/query/", {}, "creator_info TikTok")


def chunk_plan(size):
    """Reglas TikTok: trozos de 5-64 MB (el último puede llegar a 128 MB); <64 MB va en un solo trozo."""
    if size <= 64 * MB:
        return size, 1
    chunk = 10 * MB
    return chunk, size // chunk


def upload(acc, post, target, progress):
    """Inicia la publicación y sube el archivo. Devuelve publish_id; el estado final se consulta con status()."""
    opts = db.loads_dict(post["options"])
    token = access_token(acc)
    safe_path = db.safe_child_path(db.VIDEOS_DIR, post["video_path"])
    if not safe_path or not safe_path.is_file():
        raise PermanentError("El archivo de vídeo no existe o está fuera del directorio permitido")
    path, size = str(safe_path), safe_path.stat().st_size
    if size <= 0:
        raise PermanentError("El archivo de vídeo está vacío")
    chunk, count = chunk_plan(size)
    source = {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk, "total_chunk_count": count}

    caption = post["tiktok_caption"] or _default_caption(post)
    if opts.get("tt_mode", "direct") == "inbox":
        data = _post(token, "/post/publish/inbox/video/init/", {"source_info": source}, "iniciar borrador TikTok")
    else:
        ci = creator_info(token)
        privacy = opts.get("tt_privacy", "PUBLIC_TO_EVERYONE")
        allowed = ci.get("privacy_level_options") or []
        if allowed and privacy not in allowed:
            if db.setting("tiktok_private_fallback") == "1" and "SELF_ONLY" in allowed and privacy != "SELF_ONLY":
                db.log("warn", f"Privacidad {privacy} no permitida para esta cuenta de TikTok; se usa SELF_ONLY",
                       post["id"], acc["id"])
                privacy = "SELF_ONLY"
            else:
                raise PermanentError(f"Privacidad {privacy} no permitida para esta cuenta (opciones: {allowed})")
        if post["duration"] and ci.get("max_video_post_duration_sec") and post["duration"] > ci["max_video_post_duration_sec"]:
            raise PermanentError(f"Vídeo demasiado largo para esta cuenta (máx. {ci['max_video_post_duration_sec']} s)")
        try:
            cover_ms = int(opts.get("tt_cover_ms", 1000))
        except (TypeError, ValueError):
            cover_ms = 1000
        info = {"title": caption[:2200], "privacy_level": privacy,
                "disable_comment": bool(opts.get("tt_no_comment")) or bool(ci.get("comment_disabled")),
                "disable_duet": bool(opts.get("tt_no_duet")) or bool(ci.get("duet_disabled")),
                "disable_stitch": bool(opts.get("tt_no_stitch")) or bool(ci.get("stitch_disabled")),
                "video_cover_timestamp_ms": cover_ms}
        if opts.get("tt_ai"):
            info["is_aigc"] = True
        try:
            data = _post(token, "/post/publish/video/init/", {"post_info": info, "source_info": source},
                         "iniciar publicación TikTok")
        except PermanentError as e:
            if "unaudited_client" in str(e) and privacy != "SELF_ONLY" and db.setting("tiktok_private_fallback") == "1":
                db.log("warn", "App TikTok sin auditar: se publica como privado (SELF_ONLY)",
                       post["id"], acc["id"])
                info["privacy_level"] = "SELF_ONLY"
                data = _post(token, "/post/publish/video/init/", {"post_info": info, "source_info": source},
                             "iniciar publicación TikTok")
            else:
                raise

    upload_url = data["upload_url"]
    if (
        not isinstance(upload_url, str)
        or not upload_url
        or any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in upload_url)
    ):
        raise PermanentError("TikTok devolvió una URL de subida no válida")
    try:
        parsed_upload = urlparse(upload_url)
        upload_port = parsed_upload.port
    except ValueError as exc:
        raise PermanentError("TikTok devolvió una URL de subida no válida") from exc
    upload_host = (parsed_upload.hostname or "").lower()
    if (
        parsed_upload.scheme != "https"
        or not upload_host
        or upload_port not in (None, 443)
        or parsed_upload.username is not None
        or parsed_upload.password is not None
    ):
        raise PermanentError("TikTok devolvió una URL de subida no segura")
    s = session()
    with open(path, "rb") as f:
        for i in range(count):
            start = i * chunk
            end = size - 1 if i == count - 1 else start + chunk - 1
            f.seek(start)
            body = f.read(end - start + 1)
            if len(body) != (end - start + 1):
                raise RuntimeError("subida TikTok: el archivo de vídeo está truncado")
            r = s.put(upload_url, data=body, timeout=TIMEOUT, allow_redirects=False, headers={
                "Content-Type": _mime(path), "Content-Length": str(len(body)),
                "Content-Range": f"bytes {start}-{end}/{size}"})
            raise_for(r, f"subida TikTok trozo {i + 1}/{count}")
            progress((end + 1) / size)
    return data["publish_id"]


def status(acc, publish_id):
    """Devuelve (terminado, url, nota). Lanza excepción si TikTok marcó fallo."""
    d = _post(access_token(acc), "/post/publish/status/fetch/", {"publish_id": publish_id}, "estado TikTok")
    st = d.get("status")
    if st == "FAILED":
        raise PermanentError(f"TikTok rechazó el vídeo: {d.get('fail_reason')}")
    if st == "SEND_TO_USER_INBOX":
        return True, None, "Enviado a la bandeja de TikTok: ábrelo en la app para publicarlo"
    if st == "PUBLISH_COMPLETE":
        ids = d.get("publicaly_available_post_id") or []  # (sic) así lo escribe TikTok
        url = f"https://www.tiktok.com/@{acc.get('nickname') or '_'}/video/{ids[0]}" if ids else None
        return True, url, None if ids else "Publicado (privado o en revisión)"
    return False, None, st


def _default_caption(post):
    tags = " ".join("#" + t.strip().lstrip("#") for t in (post["tags"] or "").replace(",", " ").split() if t.strip())
    return " ".join(p for p in [post["title"] or "", tags] if p)


def _mime(path):
    ext = os.path.splitext(path)[1].lower()
    return {".mov": "video/quicktime", ".webm": "video/webm"}.get(ext, "video/mp4")
