"""Meta (Facebook Login + Graph API) compartido por Instagram y Facebook.
Un solo inicio de sesión trae todas las páginas de Facebook que gestionas y las cuentas de Instagram
profesionales vinculadas a ellas. Se guarda el token de página, que no caduca si sale de un token
de usuario de larga duración, así que no hay que reconectar cada 60 días."""
import json
import re
import time
from urllib.parse import parse_qs, urlencode, urlparse

from . import db, secrets as app_secrets
from .common import AuthError, PermanentError, TIMEOUT, session

SCOPES = ",".join([
    "pages_show_list", "pages_read_engagement", "pages_manage_posts", "business_management",
    "instagram_basic", "instagram_content_publish",
])
AUTH_CODES = {190, 102, 10, 200}          # token caducado/revocado o permiso retirado
RETRY_CODES = {1, 2, 4, 17, 32, 341, 613, 80001}  # temporales y límites de uso


def version():
    val = db.setting("meta_graph_version").strip() or "v26.0"
    return val if re.fullmatch(r"v\d+\.\d+", val) else "v26.0"


def graph(path=""):
    return f"https://graph.facebook.com/{version()}{path}"


def redirect_uri():
    return db.setting("meta_redirect_uri").strip() or db.setting("public_url").rstrip("/") + "/oauth/meta/callback"


def auth_url(state):
    return f"https://www.facebook.com/{version()}/dialog/oauth?" + urlencode({
        "client_id": db.setting("meta_app_id"),
        "redirect_uri": redirect_uri(),
        "state": state,
        "scope": SCOPES,
        "response_type": "code",
        "auth_type": "rerequest",  # vuelve a pedir permisos que se desmarcaron la otra vez
    })


def parse_pasted_url(url):
    try:
        qs = parse_qs(urlparse(url.strip()).query)
    except ValueError:
        return None, None
    return (qs.get("code") or [None])[0], (qs.get("state") or [None])[0]


def check(resp, what):
    """Convierte los errores de Graph API en AuthError / PermanentError / reintentable."""
    if 300 <= resp.status_code < 400:
        raise RuntimeError(f"Redirección inesperada ({resp.status_code}) en {what}")
    try:
        body = resp.json()
    except ValueError:
        if resp.status_code >= 500 or resp.status_code == 429:
            raise RuntimeError(f"{what}: HTTP {resp.status_code}")
        if resp.status_code >= 400:
            raise PermanentError(f"{what}: HTTP {resp.status_code} {app_secrets.redact(resp.text[:300])}")
        return {}
    err = body.get("error") if isinstance(body, dict) else None
    if not err and resp.status_code < 400:
        return body
    err = err if isinstance(err, dict) else ({"message": str(err)} if err else {})
    raw_msg = err.get("message") or resp.text[:300]
    code, msg = err.get("code"), f"{what}: {app_secrets.redact(raw_msg)} (código {err.get('code')})"
    if code in AUTH_CODES or resp.status_code == 401 or err.get("type") == "OAuthException" and code == 190:
        raise AuthError(msg)
    if code in RETRY_CODES or resp.status_code >= 500 or resp.status_code == 429 or err.get("is_transient"):
        raise RuntimeError(msg)
    raise PermanentError(msg)


def get(path, token, what, **params):
    r = session().get(graph(path), params=params, headers={"Authorization": f"Bearer {token}"}, timeout=TIMEOUT)
    return check(r, what)


def post(path, token, what, **data):
    r = session().post(graph(path), data=data, headers={"Authorization": f"Bearer {token}"}, timeout=TIMEOUT)
    return check(r, what)


def rupload(url, token, path, offset, progress, what):
    """Sube el archivo a rupload.facebook.com desde `offset` (Reels de Facebook e Instagram)."""
    if not isinstance(url, str) or not url or any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in url):
        raise PermanentError(f"{what}: URL de subida no válida")
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError as exc:
        raise PermanentError(f"{what}: URL de subida no válida") from exc
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or host != "rupload.facebook.com"
        or port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise PermanentError(f"{what}: URL de subida insegura")
    safe_path = db.safe_child_path(db.VIDEOS_DIR, path)
    if not safe_path or not safe_path.is_file():
        raise PermanentError(f"{what}: archivo de vídeo no válido o inexistente")
    size = safe_path.stat().st_size
    if size <= 0:
        raise PermanentError(f"{what}: el archivo de vídeo está vacío")

    def body():
        with open(safe_path, "rb") as f:
            f.seek(offset)
            sent = offset
            while chunk := f.read(4 * 1024 * 1024):
                sent += len(chunk)
                progress(sent / size)
                yield chunk
    r = session().post(url, data=body(), timeout=(15, 600), allow_redirects=False, headers={
        "Authorization": f"OAuth {token}", "offset": str(offset), "file_size": str(size),
        "Content-Type": "application/octet-stream"})
    return check(r, what)


def _token(params, what):
    data = {**params, "client_id": db.setting("meta_app_id"), "client_secret": db.setting("meta_app_secret")}
    r = session().post(graph("/oauth/access_token"), data=data, timeout=TIMEOUT)
    return check(r, what)


def connect(code):
    """Canjea el code, pasa a token de larga duración e importa páginas e Instagram. Devuelve los ids."""
    short = _token({"code": code, "redirect_uri": redirect_uri()}, "token Meta")["access_token"]
    long = _token({"grant_type": "fb_exchange_token", "fb_exchange_token": short}, "token Meta larga duración")
    user_token = long["access_token"]
    fields = ("id,name,access_token,picture{url},followers_count,fan_count,"
              "instagram_business_account{id,username,name,profile_picture_url,followers_count,media_count}")
    pages = get("/me/accounts", user_token, "páginas de Facebook", fields=fields, limit=100).get("data", [])
    if not pages:
        raise PermanentError("Esta cuenta de Facebook no gestiona ninguna página (o no marcaste ninguna al dar permiso)")
    ids = []
    for page in pages:
        ids.append(_upsert("facebook", page["id"], page["access_token"], _page_fields(page), {}))
        ig = page.get("instagram_business_account")
        if ig:  # Instagram se publica con el token de su página
            ids.append(_upsert("instagram", ig["id"], page["access_token"], _ig_fields(ig), {"page_id": page["id"]}))
    return ids


def _upsert(platform, external_id, token, profile, extra):
    now = time.time()
    fields = dict(access_token=token, token_expires_at=0, status="ok", last_error=None, synced_at=now,
                  scopes=SCOPES, **profile)
    existing = db.one("SELECT id, extra FROM accounts WHERE platform=? AND external_id=?", (platform, external_id))
    if existing:
        db.update("accounts", existing["id"], extra=json.dumps(db.loads_dict(existing["extra"]) | extra), **fields)
        return existing["id"]
    acc_id = db.x("INSERT INTO accounts(platform, external_id, created_at, updated_at, extra) VALUES(?,?,?,?,?)",
                  (platform, external_id, now, now, json.dumps(extra)))
    db.update("accounts", acc_id, **fields)
    return acc_id


def _page_fields(p):
    return dict(name=p.get("name"), avatar=(p.get("picture") or {}).get("data", {}).get("url"),
                stats=json.dumps({"Seguidores": p.get("followers_count"), "Me gusta": p.get("fan_count")}))


def _ig_fields(u):
    return dict(name=u.get("name") or u.get("username"), nickname=u.get("username"), avatar=u.get("profile_picture_url"),
                stats=json.dumps({"Seguidores": u.get("followers_count"), "Publicaciones": u.get("media_count")}))


def sync(acc):
    if acc["platform"] == "facebook":
        p = get(f"/{acc['external_id']}", acc["access_token"], "página de Facebook",
                fields="name,picture{url},followers_count,fan_count")
        fields = _page_fields(p)
    else:
        u = get(f"/{acc['external_id']}", acc["access_token"], "perfil de Instagram",
                fields="username,name,profile_picture_url,followers_count,media_count")
        fields = _ig_fields(u)
    db.update("accounts", acc["id"], synced_at=time.time(), status="ok", last_error=None, **fields)


def caption(post, platform):
    """Texto para Reels: el específico de la plataforma, si no el de TikTok, si no título + hashtags."""
    text = post.get(f"{platform}_caption") or post.get("tiktok_caption")
    if text:
        return text.strip()
    tags = " ".join("#" + t.strip().lstrip("#") for t in (post["tags"] or "").replace(",", " ").split() if t.strip())
    title = re.sub(r"\s*#shorts\b", "", post["title"] or "", flags=re.I).strip()  # #Shorts solo tiene sentido en YouTube
    return "\n\n".join(p for p in [title, post["description"] or "", tags] if p)
