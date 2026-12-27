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

from . import db, facebook, instagram, secrets as app_secrets, thumbs, tiktok, youtube
from .common import AuthError, PermanentError

PLATFORMS = {"youtube": youtube, "tiktok": tiktok, "instagram": instagram, "facebook": facebook}
PROGRESS = {}           # target_id -> 0..1 (solo para la UI)
_progress_lock = threading.Lock()
STATE = {"heartbeat": 0, "current": None}
WAKE = threading.Event()  # la API lo activa al encolar "publicar ahora"
_last_maintenance = 0


def set_progress(target_id, frac):
    with _progress_lock:
        PROGRESS[target_id] = frac


def clear_progress(target_id):
    with _progress_lock:
        PROGRESS.pop(target_id, None)


def snapshot_progress():
    with _progress_lock:
        return dict(PROGRESS)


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
    if not t:
        return None, None, None
    return t, db.one("SELECT * FROM posts WHERE id=?", (t["post_id"],)), \
        db.one("SELECT * FROM accounts WHERE id=?", (t["account_id"],))


def process(target_id):
    t, post, acc = _load(target_id)
    if not t or not post or not acc:
        return
    with db.connect() as con:
        cur = con.execute(
            "UPDATE targets SET status='running', attempts=attempts+1, error=NULL, updated_at=? "
            "WHERE id=? AND status='pending'",
            (time.time(), target_id),
        )
        if cur.rowcount != 1:
            return
        attempts = con.execute("SELECT attempts FROM targets WHERE id=?", (target_id,)).fetchone()["attempts"]
    label = f"«{post['title'] or post['original_name']}» → {acc['platform']} {acc['name']}"
    STATE["current"] = target_id
    set_progress(target_id, 0.0)
    db.log("info", f"Subiendo {label} (intento {attempts})", post["id"], acc["id"])

    def progress(frac):
        set_progress(target_id, frac)

    yt_done_url = None
    other_processing = False
    try:
        safe_video = db.safe_child_path(db.VIDEOS_DIR, post["video_path"])
        if not safe_video or not safe_video.is_file():
            raise PermanentError("El archivo de vídeo ya no existe en disco o la ruta no es válida")
        post = post | {"video_path": str(safe_video)}
        if acc["platform"] == "youtube":
            vid, url = youtube.upload(acc, post, t, progress)
            db.update("targets", t["id"], status="done", remote_id=vid, url=url)
            yt_done_url = url
        else:
            pid = PLATFORMS[acc["platform"]].upload(acc, post, t, progress)
            db.update("targets", t["id"], status="processing", remote_id=pid, next_try_at=time.time() + 15)
            other_processing = True
    except AuthError as e:
        safe_err = app_secrets.redact(e)
        # La cuenta se marca para reconectar; el envío queda pendiente y saldrá solo al reconectar.
        db.update("accounts", acc["id"], status="reauth", last_error=safe_err)
        db.update("targets", t["id"], status="pending", attempts=max(0, attempts - 1), error=f"Esperando reconexión: {safe_err}")
        db.log("error", f"Cuenta {acc['name']} necesita reconexión: {safe_err}", post["id"], acc["id"])
    except PermanentError as e:
        safe_err = app_secrets.redact(e)
        db.update("targets", t["id"], status="error", error=safe_err)
        db.log("error", f"Error definitivo en {label}: {safe_err}", post["id"], acc["id"])
    except (requests.ConnectionError, requests.Timeout) as e:
        # Sin internet: no cuenta como intento.
        db.update("targets", t["id"], status="pending", attempts=max(0, attempts - 1),
                  next_try_at=time.time() + 120, error=f"Sin conexión, reintento en 2 min ({type(e).__name__})")
        db.log("warn", f"Sin conexión subiendo {label}", post["id"], acc["id"])
    except Exception as e:
        _retry(t, attempts, app_secrets.redact(e), label, post, acc)
    else:
        try:
            if yt_done_url is not None:
                db.log("info", f"Publicado {label}: {yt_done_url}", post["id"], acc["id"])
                apply_thumbnail(t["id"])
                publish_at = youtube.parse_publish_at(db.loads_dict(post["options"]))
                if publish_at > time.time() + youtube.PUBLISH_AT_MIN_LEAD:
                    note = time.strftime("Programado en YouTube: se hace público el %d/%m a las %H:%M", time.localtime(publish_at))
                    err = (db.one("SELECT error FROM targets WHERE id=?", (t["id"],)) or {}).get("error")
                    db.update("targets", t["id"], error=" · ".join(x for x in (note, err) if x))
            elif other_processing:
                db.log("info", f"{acc['platform'].capitalize()} procesando {label}", post["id"], acc["id"])
        except Exception as e:
            try:
                db.log("warn", f"Error tras subir {label}: {app_secrets.redact(e)}", post["id"], acc["id"])
            except Exception:
                pass
    finally:
        STATE["current"] = None
        clear_progress(target_id)


def _retry(t, attempts, msg, label, post, acc):
    msg = app_secrets.redact(msg)
    try:
        max_attempts = max(1, int(db.setting("max_attempts") or 6))
    except (TypeError, ValueError):
        max_attempts = 6
    if "quota" in msg.lower():  # cuota diaria de YouTube: esperar sin gastar intentos
        db.update("targets", t["id"], status="pending", attempts=max(0, attempts - 1), next_try_at=time.time() + 3 * 3600,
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
    if not t or not post or not acc:
        return
    try:
        finished, url, note = PLATFORMS[acc["platform"]].status(acc, t["remote_id"])
    except PermanentError as e:
        safe_err = app_secrets.redact(e)
        db.update("targets", t["id"], status="error", error=safe_err)
        db.log("error", safe_err, post["id"], acc["id"])
        return
    except AuthError as e:
        safe_err = app_secrets.redact(e)
        db.update("accounts", acc["id"], status="reauth", last_error=safe_err)
        db.x("UPDATE targets SET next_try_at=?, error=? WHERE id=?",
             (time.time() + 600, f"Esperando reconexión: {safe_err}"[:500], t["id"]))
        return
    except Exception as e:
        safe_err = app_secrets.redact(e)
        db.x("UPDATE targets SET next_try_at=?, error=? WHERE id=?",
             (time.time() + 60, f"Consultando estado: {safe_err}"[:500], t["id"]))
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
        safe_err = app_secrets.redact(e)
        db.update("accounts", acc["id"], status="reauth", last_error=safe_err)
        db.log("error", f"Cuenta {acc['name']} necesita reconexión: {safe_err}", account_id=acc["id"])
    except Exception as e:
        safe_err = app_secrets.redact(e)
        db.update("accounts", acc["id"], last_error=safe_err[:500])
        db.log("warn", f"No se pudo sincronizar {acc['name']}: {safe_err}", account_id=acc["id"])
    return False


def maintenance():
    now = time.time()
    for acc in db.q("SELECT * FROM accounts WHERE enabled=1 AND status!='reauth'"):
        # TikTok: renovar antes de que caduque el refresh token (365 días)
        if acc["platform"] == "tiktok" and acc["refresh_expires_at"] and acc["refresh_expires_at"] - now < 30 * 86400:
            try:
                tiktok.refresh(acc)
            except AuthError as e:
                safe_err = app_secrets.redact(e)
                db.update("accounts", acc["id"], status="reauth", last_error=safe_err)
                db.log("error", f"Cuenta TikTok {acc['name']} necesita reconexión: {safe_err}", account_id=acc["id"])
                continue
            except Exception as e:
                db.log("warn", f"No se pudo renovar TikTok {acc['name']}: {app_secrets.redact(e)}", account_id=acc["id"])
                continue
        if now - (acc["synced_at"] or 0) > 6 * 3600:
            sync_account(acc)

    check_youtube_published(now)

    if not (db.BACKUP_DIR / time.strftime("autoshorts-%Y%m%d.db")).exists():
        db.backup()
    db.x("DELETE FROM logs WHERE ts < ?", (now - 60 * 86400,))

    try:
        raw_days = str(db.setting("delete_after_days") or 0).strip()
        days = int(raw_days) if len(raw_days) <= 6 else 0
    except (TypeError, ValueError, OverflowError):
        days = 0
    days = min(days, 36500) if days > 0 else 0
    if days > 0:
        cutoff = now - days * 86400
        for p in db.q("""SELECT p.id, p.video_path FROM posts p WHERE p.scheduled_at < ?
                         AND NOT EXISTS (SELECT 1 FROM targets t WHERE t.post_id=p.id
                                         AND t.status NOT IN ('done','cancelled'))""", (cutoff,)):
            safe_path = db.safe_child_path(db.VIDEOS_DIR, p["video_path"])
            if safe_path and safe_path.is_file():
                try:
                    safe_path.unlink()
                except FileNotFoundError:
                    continue
                except OSError as e:
                    db.log("warn", f"No se pudo borrar vídeo local {safe_path.name}: {app_secrets.redact(e)}", p["id"])
                else:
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
        if not acc:
            continue
        try:
            alive = youtube.existing(acc, [r["remote_id"] for r in items])
        except Exception as e:
            db.log("warn", f"No se pudo comprobar los vídeos de {acc['name'] if acc else acc_id}: {e}", account_id=acc_id)
            continue
        for r in items:
            if r["remote_id"] not in alive:
                db.update("targets", r["id"], status="cancelled", error="Ya no está en YouTube (se borró)")
                db.log("info", f"El vídeo {r['remote_id']} se borró en YouTube", r["post_id"], acc_id)
            elif db.loads_dict(r["options"]).get("yt_privacy") != alive[r["remote_id"]]:
                yt_count = db.one(
                    """SELECT COUNT(*) AS n FROM targets t JOIN accounts a ON a.id=t.account_id
                       WHERE t.post_id=? AND a.platform='youtube' AND t.status='done'""",
                    (r["post_id"],),
                )["n"]
                if yt_count == 1:
                    db.update("posts", r["post_id"], options=json.dumps(db.loads_dict(r["options"]) | {"yt_privacy": alive[r["remote_id"]]}))


def apply_thumbnail(target_id):
    """Pone en YouTube la miniatura elegida (por defecto el último fotograma). Si falla, lo deja anotado en el
    envío sin marcarlo como error: el vídeo está publicado y la miniatura se puede reintentar desde el panel."""
    t, post, acc = _load(target_id)
    if not t or not post or not acc or acc["platform"] != "youtube" or not t["remote_id"]:
        return False
    safe_video = db.safe_child_path(db.VIDEOS_DIR, post["video_path"])
    if not safe_video or not safe_video.is_file():
        return False
    at = db.loads_dict(post["options"]).get("thumb_at", "end")
    try:
        youtube.set_thumbnail(acc, t["remote_id"], thumbs.frame(safe_video, at, post["duration"]))
    except Exception as e:
        safe_err = app_secrets.redact(e)
        db.update("targets", t["id"], error=f"Miniatura no aplicada: {safe_err}"[:500])
        db.log("warn", f"Miniatura no aplicada en {t['url']}: {safe_err}", post["id"], acc["id"])
        return False
    db.update("targets", t["id"], error=None)
    db.log("info", f"Miniatura aplicada ({'último fotograma' if at == 'end' else at}) en {t['url']}", post["id"], acc["id"])
    return True
