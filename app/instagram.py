"""Instagram Reels (Instagram Graph API con Facebook Login).
Flujo: contenedor REELS con subida reanudable -> bytes a rupload.facebook.com -> esperar a que
Instagram lo procese -> media_publish. La cuenta debe ser profesional y estar vinculada a una página.
Límites: hasta 15 min (Reels de 3-90 s para que salgan en la pestaña Reels) y 50 publicaciones por API al día."""
import json

from . import db, meta
from .common import PermanentError

sync = meta.sync


def upload(acc, post, target, progress):
    """Crea el contenedor y sube el archivo. Devuelve el id del contenedor; status() lo publica al estar listo."""
    opts = db.loads_dict(post["options"])
    token, ig = acc["access_token"], acc["external_id"]
    safe_path = db.safe_child_path(db.VIDEOS_DIR, post["video_path"])
    if not safe_path or not safe_path.is_file():
        raise PermanentError("subida Reel de Instagram: archivo de vídeo no válido o inexistente")
    size = safe_path.stat().st_size
    if size <= 0:
        raise PermanentError("subida Reel de Instagram: el archivo de vídeo está vacío")

    resume = db.loads_dict(target["resume"])
    offset = 0
    if resume.get("id"):
        try:
            st = meta.get(f"/{resume['id']}", token, "estado subida Instagram", fields="video_status")
            offset = int(((st.get("video_status") or {}).get("uploading_phase") or {}).get("bytes_transferred") or 0)
        except PermanentError:
            resume = {}
    if not resume.get("id"):
        resume = meta.post(f"/{ig}/media", token, "crear Reel de Instagram", media_type="REELS",
                           upload_type="resumable", caption=meta.caption(post, "instagram")[:2200],
                           share_to_feed="true" if opts.get("ig_share_to_feed", True) else "false")
        db.update("targets", target["id"], resume=json.dumps(resume))
        offset = 0
    uri = resume.get("uri") or f"https://rupload.facebook.com/ig-api-upload/{meta.version()}/{resume['id']}"
    if offset < size:
        meta.rupload(uri, token, post["video_path"], offset, progress, "subida Reel de Instagram")
    else:
        progress(1.0)
    db.update("targets", target["id"], resume=None)
    return resume["id"]


def status(acc, container_id):
    """Devuelve (terminado, url, nota). Cuando el contenedor está listo, lo publica."""
    token = acc["access_token"]
    d = meta.get(f"/{container_id}", token, "estado Reel de Instagram", fields="status_code,status")
    code = d.get("status_code")
    if code in ("ERROR", "EXPIRED"):
        raise PermanentError(f"Instagram rechazó el Reel: {d.get('status') or code}")
    if code == "PUBLISHED":
        return True, None, "Publicado en Instagram"
    if code != "FINISHED":
        return False, None, code
    media = meta.post(f"/{acc['external_id']}/media_publish", token, "publicar Reel de Instagram", creation_id=container_id)
    try:
        link = meta.get(f"/{media['id']}", token, "enlace Instagram", fields="permalink").get("permalink")
    except Exception:
        link = None
    return True, link, None if link else "Publicado en Instagram"
