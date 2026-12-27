"""Facebook Reels en páginas (Graph API, Reels Publishing API).
Flujo: start -> subida a rupload.facebook.com -> finish (publicar) -> consultar estado.
Límites de Meta: 3-90 s, vertical 9:16, y unas 30 publicaciones por API cada 24 h por página."""
import json

from . import db, meta
from .common import PermanentError

sync = meta.sync


def upload(acc, post, target, progress):
    """Sube y publica el Reel. Devuelve el video_id; el estado final se consulta con status()."""
    opts = db.loads_dict(post["options"])
    token, page = acc["access_token"], acc["external_id"]
    if post["duration"] and post["duration"] > 90:
        raise PermanentError("Facebook solo acepta Reels de hasta 90 s")
    safe_path = db.safe_child_path(db.VIDEOS_DIR, post["video_path"])
    if not safe_path or not safe_path.is_file():
        raise PermanentError("subida Reel de Facebook: archivo de vídeo no válido o inexistente")
    size = safe_path.stat().st_size
    if size <= 0:
        raise PermanentError("subida Reel de Facebook: el archivo de vídeo está vacío")

    resume = db.loads_dict(target["resume"])
    offset = 0
    if resume.get("video_id"):  # subida a medias antes de un corte: continuar donde se quedó
        try:
            st = meta.get(f"/{resume['video_id']}", token, "estado subida Facebook", fields="status")
            offset = int(((st.get("status") or {}).get("uploading_phase") or {}).get("bytes_transferred") or 0)
        except PermanentError:
            resume = {}
    if not resume.get("video_id"):
        resume = meta.post(f"/{page}/video_reels", token, "iniciar Reel de Facebook", upload_phase="start")
        db.update("targets", target["id"], resume=json.dumps(resume))
        offset = 0

    if offset < size:
        meta.rupload(resume["upload_url"], token, post["video_path"], offset, progress, "subida Reel de Facebook")
    else:
        progress(1.0)

    fields = dict(upload_phase="finish", video_id=resume["video_id"], video_state="PUBLISHED",
                  description=meta.caption(post, "facebook")[:2200])
    if post["title"]:
        fields["title"] = post["title"].replace("#Shorts", "").strip()[:255]
    country = (acc.get("country") or "").upper()
    if opts.get("fb_geo") and country:
        # Solo lo ven personas de ese país: permite una única página con un Reel distinto por país.
        fields["feed_targeting"] = json.dumps({"geo_locations": {"countries": [country]}})
    meta.post(f"/{page}/video_reels", token, "publicar Reel de Facebook", **fields)
    db.update("targets", target["id"], resume=None)
    return resume["video_id"]


def status(acc, video_id):
    """Devuelve (terminado, url, nota). Lanza PermanentError si Facebook rechazó el vídeo."""
    d = meta.get(f"/{video_id}", acc["access_token"], "estado Reel de Facebook", fields="status,permalink_url")
    st = d.get("status") or {}
    for phase in ("uploading_phase", "processing_phase", "publishing_phase"):
        p = st.get(phase) or {}
        if p.get("status") == "error":
            errs = "; ".join(e.get("message", "") for e in p.get("errors") or []) or phase
            raise PermanentError(f"Facebook rechazó el Reel: {errs}")
    if st.get("video_status") == "error":
        raise PermanentError("Facebook rechazó el Reel")
    pub_phase = st.get("publishing_phase")
    if isinstance(pub_phase, dict) and pub_phase.get("status"):
        published = pub_phase.get("status") == "complete"
    else:
        published = st.get("video_status") == "ready"
    if not published:
        return False, None, st.get("video_status")
    link = d.get("permalink_url") or f"/reel/{video_id}"
    return True, link if link.startswith("http") else "https://www.facebook.com" + link, None
