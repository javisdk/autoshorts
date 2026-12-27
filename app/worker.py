"""Hilo único que publica la cola. Todo el estado vive en SQLite, así que un corte o
reinicio no pierde nada: al arrancar, lo que estaba 'running' vuelve a 'pending' y la subida
de YouTube se reanuda donde se quedó."""
import json
import os
import threading
import time
import traceback
from pathlib import Path

import requests

from . import db, facebook, instagram, thumbs, tiktok, youtube
from .common import AuthError, PermanentError

PLATFORMS = {"youtube": youtube, "tiktok": tiktok, "instagram": instagram, "facebook": facebook}
PROGRESS = {}           # target_id -> 0..1 (solo para la UI)
STATE = {"heartbeat": 0, "current": None}
WAKE = threading.Event()  # la API lo activa al encolar "publicar ahora"
_last_maintenance = 0


def start(stop: threading.Event):
    db.x("UPDATE targets SET status='pending' WHERE status='running'")
    t = threading.Thread(target=_loop, args=(stop,), name="worker", daemon=True)
    t.start()
    return t


def _loop(stop):
    db.log("info", "Planificador iniciado")
    while not stop.is_set():
        try:
            tick()
        except Exception:
            db.log("error", "Fallo inesperado en el planificador:\n" + traceback.format_exc()[-1500:])
        WAKE.wait(10)
        WAKE.clear()


def tick():
    global _last_maintenance
    STATE["heartbeat"] = time.time()
    while True:
        now = time.time()
        row = db.one("""SELECT t.id FROM targets t JOIN posts p ON p.id=t.post_id JOIN accounts a ON a.id=t.account_id
                        WHERE t.status='pending' AND p.scheduled_at<=? AND t.next_try_at<=?
                          AND a.enabled=1 AND a.status!='reauth'
                        ORDER BY p.scheduled_at, t.id LIMIT 1""", (now, now))
        if not row:
            break
        process(row["id"])
        STATE["heartbeat"] = time.time()

    for row in db.q("SELECT id FROM targets WHERE status='processing' AND next_try_at<=?", (time.time(),)):
        poll(row["id"])

    if time.time() - _last_maintenance > 3600:
        _last_maintenance = time.time()
        maintenance()


def _load(target_id):
    t = db.one("SELECT * FROM targets WHERE id=?", (target_id,))
    return t, db.one("SELECT * FROM posts WHERE id=?", (t["post_id"],)), \
        db.one("SELECT * FROM accounts WHERE id=?", (t["account_id"],))


def process(target_id):
    t, post, acc = _load(target_id)
    label = f"«{post['title'] or post['original_name']}» → {acc['platform']} {acc['name']}"
    attempts = t["attempts"] + 1
    db.update("targets", t["id"], status="running", attempts=attempts, error=None)
    STATE["current"] = target_id
    PROGRESS[target_id] = 0.0
    db.log("info", f"Subiendo {label} (intento {attempts})", post["id"], acc["id"])

    def progress(frac):
        PROGRESS[target_id] = frac

    try:
        if not Path(post["video_path"]).exists():
            raise PermanentError("El archivo de vídeo ya no existe en disco")
        if acc["platform"] == "youtube":
            vid, url = youtube.upload(acc, post, t, progress)
            db.update("targets", t["id"], status="done", remote_id=vid, url=url)
            db.log("info", f"Publicado {label}: {url}", post["id"], acc["id"])
            apply_thumbnail(t["id"])
            publish_at = float(db.loads(post["options"]).get("yt_publish_at") or 0)
            if publish_at > time.time():
                note = time.strftime("Programado en YouTube: se hace público el %d/%m a las %H:%M", time.localtime(publish_at))
                err = db.one("SELECT error FROM targets WHERE id=?", (t["id"],))["error"]
                db.update("targets", t["id"], error=" · ".join(x for x in (note, err) if x))
        else:
            pid = PLATFORMS[acc["platform"]].upload(acc, post, t, progress)
            db.update("targets", t["id"], status="processing", remote_id=pid, next_try_at=time.time() + 15)
            db.log("info", f"{acc['platform'].capitalize()} procesando {label}", post["id"], acc["id"])
    except AuthError as e:
        # La cuenta se marca para reconectar; el envío queda pendiente y saldrá solo al reconectar.
        db.update("accounts", acc["id"], status="reauth", last_error=str(e))
        db.update("targets", t["id"], status="pending", attempts=attempts - 1, error=f"Esperando reconexión: {e}")
        db.log("error", f"Cuenta {acc['name']} necesita reconexión: {e}", post["id"], acc["id"])
    except PermanentError as e:
        db.update("targets", t["id"], status="error", error=str(e))
        db.log("error", f"Error definitivo en {label}: {e}", post["id"], acc["id"])
    except (requests.ConnectionError, requests.Timeout) as e:
        # Sin internet: no cuenta como intento.
        db.update("targets", t["id"], status="pending", attempts=attempts - 1,
                  next_try_at=time.time() + 120, error=f"Sin conexión, reintento en 2 min ({type(e).__name__})")
        db.log("warn", f"Sin conexión subiendo {label}", post["id"], acc["id"])
    except Exception as e:
        _retry(t, attempts, str(e), label, post, acc)
    finally:
        STATE["current"] = None
        PROGRESS.pop(target_id, None)


def _retry(t, attempts, msg, label, post, acc):
    max_attempts = int(db.setting("max_attempts") or 6)
    if "quota" in msg.lower():  # cuota diaria de YouTube: esperar sin gastar intentos
        db.update("targets", t["id"], status="pending", attempts=attempts - 1, next_try_at=time.time() + 3 * 3600,
                  error="Cuota de la API agotada; reintento en 3 h")
        db.log("warn", f"Cuota agotada en {label}", post["id"], acc["id"])
    elif attempts < max_attempts:
        delay = min(60 * 2 ** (attempts - 1), 3 * 3600)
        db.update("targets", t["id"], status="pending", next_try_at=time.time() + delay, error=msg[:1000])
        db.log("warn", f"Fallo en {label}, reintento en {delay // 60} min: {msg[:300]}", post["id"], acc["id"])
    else:
        db.update("targets", t["id"], status="error", error=msg[:1000])
        db.log("error", f"Agotados los intentos en {label}: {msg[:300]}", post["id"], acc["id"])


def poll(target_id):
    t, post, acc = _load(target_id)
    try:
        finished, url, note = PLATFORMS[acc["platform"]].status(acc, t["remote_id"])
    except PermanentError as e:
        db.update("targets", t["id"], status="error", error=str(e))
        db.log("error", str(e), post["id"], acc["id"])
        return
    except AuthError as e:
        db.update("accounts", acc["id"], status="reauth", last_error=str(e))
        db.update("targets", t["id"], next_try_at=time.time() + 600, error=f"Esperando reconexión: {e}"[:500])
        return
    except Exception as e:
        db.update("targets", t["id"], next_try_at=time.time() + 60, error=f"Consultando estado: {e}"[:500])
        return
    if finished:
        db.update("targets", t["id"], status="done", url=url, error=note)
        db.log("info", f"{acc['platform'].capitalize()} listo «{post['title']}» ({acc['name']}) {url or note or ''}",
               post["id"], acc["id"])
    elif time.time() - (t["updated_at"] or 0) > 3 * 3600:
        db.update("targets", t["id"], status="error",
                  error=f"{acc['platform'].capitalize()} lleva 3 h procesando (último estado {note})")
    else:
        db.x("UPDATE targets SET next_try_at=? WHERE id=?", (time.time() + 20, t["id"]))  # no toca updated_at


def sync_account(acc):
    try:
        PLATFORMS[acc["platform"]].sync(acc)
        return True
    except AuthError as e:
        db.update("accounts", acc["id"], status="reauth", last_error=str(e))
        db.log("error", f"Cuenta {acc['name']} necesita reconexión: {e}", account_id=acc["id"])
    except Exception as e:
        db.update("accounts", acc["id"], last_error=str(e)[:500])
        db.log("warn", f"No se pudo sincronizar {acc['name']}: {e}", account_id=acc["id"])
    return False


def maintenance():
    now = time.time()
    for acc in db.q("SELECT * FROM accounts WHERE enabled=1 AND status!='reauth'"):
        # TikTok: renovar antes de que caduque el refresh token (365 días)
        if acc["platform"] == "tiktok" and acc["refresh_expires_at"] and acc["refresh_expires_at"] - now < 30 * 86400:
            try:
                tiktok.refresh(acc)
            except Exception as e:
                db.log("warn", f"No se pudo renovar TikTok {acc['name']}: {e}", account_id=acc["id"])
        if now - (acc["synced_at"] or 0) > 6 * 3600:
            sync_account(acc)

    check_youtube_published(now)

    if not (db.BACKUP_DIR / time.strftime("autoshorts-%Y%m%d.db")).exists():
        db.backup()
    db.x("DELETE FROM logs WHERE ts < ?", (now - 60 * 86400,))

    days = int(db.setting("delete_after_days") or 0)
    if days > 0:
        for p in db.q("""SELECT p.id, p.video_path FROM posts p WHERE p.scheduled_at < ?
                         AND NOT EXISTS (SELECT 1 FROM targets t WHERE t.post_id=p.id
                                         AND t.status NOT IN ('done','cancelled'))""", (now - days * 86400,)):
            safe_path = db.safe_child_path(db.VIDEOS_DIR, p["video_path"])
            if safe_path and safe_path.is_file():
                safe_path.unlink()
                db.log("info", f"Borrado vídeo local ya publicado: {safe_path.name}", p["id"])


def check_youtube_published(now=None):
    """Marca los Shorts de las últimas 2 semanas que se borraron en YouTube y apunta su visibilidad actual,
    para que el historial no los muestre como publicados ni con una visibilidad que ya no tienen."""
    now = now or time.time()
    rows = db.q("""SELECT t.id, t.remote_id, t.post_id, t.account_id, p.options FROM targets t
                   JOIN posts p ON p.id=t.post_id JOIN accounts a ON a.id=t.account_id
                   WHERE a.platform='youtube' AND a.enabled=1 AND a.status='ok' AND t.status='done'
                   AND t.remote_id IS NOT NULL AND t.updated_at > ?""", (now - 14 * 86400,))
    by_acc = {}
    for r in rows:
        by_acc.setdefault(r["account_id"], []).append(r)
    for acc_id, items in by_acc.items():
        acc = db.one("SELECT * FROM accounts WHERE id=?", (acc_id,))
        try:
            alive = youtube.existing(acc, [r["remote_id"] for r in items])
        except Exception as e:
            db.log("warn", f"No se pudo comprobar los vídeos de {acc['name']}: {e}", account_id=acc_id)
            continue
        for r in items:
            if r["remote_id"] not in alive:
                db.update("targets", r["id"], status="cancelled", error="Ya no está en YouTube (se borró)")
                db.log("info", f"El vídeo {r['remote_id']} se borró en YouTube", r["post_id"], acc_id)
            elif db.loads(r["options"]).get("yt_privacy") != alive[r["remote_id"]]:
                db.update("posts", r["post_id"], options=json.dumps(db.loads(r["options"]) | {"yt_privacy": alive[r["remote_id"]]}))


def apply_thumbnail(target_id):
    """Pone en YouTube la miniatura elegida (por defecto el último fotograma). Si falla, lo deja anotado en el
    envío sin marcarlo como error: el vídeo está publicado y la miniatura se puede reintentar desde el panel."""
    t, post, acc = _load(target_id)
    if acc["platform"] != "youtube" or not t["remote_id"] or not Path(post["video_path"]).exists():
        return False
    at = db.loads(post["options"]).get("thumb_at", "end")
    try:
        youtube.set_thumbnail(acc, t["remote_id"], thumbs.frame(post["video_path"], at, post["duration"]))
    except Exception as e:
        db.update("targets", t["id"], error=f"Miniatura no aplicada: {e}"[:500])
        db.log("warn", f"Miniatura no aplicada en {t['url']}: {e}", post["id"], acc["id"])
        return False
    db.update("targets", t["id"], error=None)
    db.log("info", f"Miniatura aplicada ({'último fotograma' if at == 'end' else at}) en {t['url']}", post["id"], acc["id"])
    return True
