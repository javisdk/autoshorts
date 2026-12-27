"""Planificador genérico de automatizaciones (series) diarias.
Cada serie tiene su país, idioma, zona horaria, programación y cuentas destino; invoca un generador externo
configurado mediante AUTOSHORTS_GENERATOR_SCRIPT y encola el resultado para todas sus cuentas."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, time as clock_time, timedelta
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

from . import db, series_config, worker

ROOT = Path(__file__).resolve().parents[1]
PYTHON = Path(os.environ.get("AUTOSHORTS_GENERATOR_PYTHON") or sys.executable)
_GEN_ENV = os.environ.get("AUTOSHORTS_GENERATOR_SCRIPT", "").strip()
GENERATOR = Path(_GEN_ENV) if _GEN_ENV else None
_RAW_PREFIX = os.environ.get("AUTOSHORTS_VIDEO_PREFIX", "daily-short").strip()
VIDEO_PREFIX = _RAW_PREFIX if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", _RAW_PREFIX) else "daily-short"
OUTPUT = db.VIDEOS_DIR
NETWORK_ERRORS = ("name resolution", "urlopen error", "timed out", "Connection", "Network is unreachable")
RUNNING = {}  # series_id -> hilo; una serie no se genera dos veces a la vez
_lock = threading.Lock()  # solo un generador a la vez


def is_generator_configured() -> bool:
    return bool(GENERATOR and GENERATOR.is_file())


def output_dir(series) -> Path:
    return OUTPUT / f"serie-{series['id']}"


def _status(series_id, status: str, message: str, run_date: str | None = None) -> None:
    fields = {"status": status, "message": message[-1400:]}
    if run_date:
        fields["last_run_date"] = run_date
    db.update("series", series_id, **fields)


def _publish_datetime(day, series):
    return datetime.combine(day, clock_time.fromisoformat(series["publish_time"]), ZoneInfo(series["timezone"]))


def _enabled_today(day, series) -> bool:
    try:
        return day.weekday() in {int(v) for v in series["weekdays"].split(",")}
    except ValueError:
        return False


def read_sheet(path: Path) -> dict:
    """Lee la ficha que deja el generador: secciones TÍTULO, DESCRIPCIÓN y (opcional) SOCIAL."""
    sections, current = {}, None
    for line in path.read_text(encoding="utf-8").split("\n"):
        if line in ("TÍTULO", "DESCRIPCIÓN", "SOCIAL"):
            current = line
            sections[current] = []
        elif current:
            sections[current].append(line)
    return {k: "\n".join(v).strip() for k, v in sections.items()}


# Plataformas donde un enlace en el texto se puede pulsar (o copiar desde el ordenador). En TikTok e
# Instagram los enlaces del texto no funcionan: se sustituye por el texto «enlace en el perfil».
LINK_IN_TEXT = {"youtube", "facebook"}


def platform_link(series, platform) -> str:
    """Enlace configurable. En YouTube va limpio; en otras plataformas con Google Play añade parámetros UTM."""
    base = db.setting("app_link").strip()
    if "play.google.com" not in base or platform == "youtube":
        return base
    ref = quote(f"utm_source={platform}&utm_medium=short&utm_campaign=diario_{series['country'].lower()}", safe="")
    return f"{base}{'&' if '?' in base else '?'}referrer={ref}"


def with_link(text, series, platform) -> str:
    if "{link}" not in text:
        return text
    if platform in LINK_IN_TEXT:
        return text.replace("{link}", platform_link(series, platform))
    return text.replace("{link}", series["content"].get("profile_link_text") or "")


def _queue_video(day, publish_at, series, test=False) -> int:
    """Encola el vídeo generado en las cuentas de la serie. `test`: prueba privada en YouTube que no cuenta como
    el vídeo del día (sin series_id), así no bloquea la publicación automática."""
    out = output_dir(series)
    title_path = out / f"{VIDEO_PREFIX}-{day}-youtube.txt"
    video_path = out / f"{VIDEO_PREFIX}-{day}.mp4"
    if not video_path.is_file() or not title_path.is_file():
        raise RuntimeError("La generación terminó sin dejar el archivo MP4 y la ficha de textos.")
    sheet = read_sheet(title_path)
    title, description, social = sheet.get("TÍTULO", ""), sheet.get("DESCRIPCIÓN", ""), sheet.get("SOCIAL", "")
    if not title or not description:
        raise RuntimeError("La ficha tiene el título o la descripción vacíos.")

    ids = series["account_ids"]
    accounts = db.q(f"SELECT * FROM accounts WHERE id IN ({','.join('?' * len(ids))}) AND enabled=1",
                    ids) if ids else []
    if not accounts:
        raise RuntimeError("Ninguna de las cuentas elegidas está conectada y activa.")
    if publish_at.timestamp() < time.time() - LATE_GRACE.total_seconds():
        raise RuntimeError("El vídeo terminó fuera de la ventana de publicación programada para hoy.")
    duplicate = None if test else db.one("SELECT id FROM posts WHERE series_id=? AND title=?", (series["id"], title))
    if duplicate:
        raise RuntimeError(f"Esta automatización ya tiene en cola el vídeo de hoy (publicación #{duplicate['id']}).")

    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-show_entries",
         "format=duration", "-of", "json", str(video_path.resolve())],
        capture_output=True, text=True, timeout=30, check=True,
    )
    media = json.loads(probe.stdout)
    stream = (media.get("streams") or [{}])[0]
    duration = float(media.get("format", {}).get("duration") or 0)
    now = time.time()
    post_id = db.x(
        """INSERT INTO posts(video_path,original_name,size,duration,width,height,title,description,tags,tiktok_caption,
           instagram_caption,facebook_caption,options,scheduled_at,created_at,series_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (str(video_path), video_path.name, video_path.stat().st_size, duration, stream.get("width"), stream.get("height"),
         title.replace("{link}", "").strip(), with_link(description, series, "youtube"), "",
         with_link(social, series, "tiktok"), with_link(social, series, "instagram"), with_link(social, series, "facebook"),
         json.dumps(series["options"] | {"language": series["language"]} | ({"yt_privacy": "private"} if test else {})),
         publish_at.timestamp(), now, None if test else series["id"]),
    )
    for acc in accounts:
        db.x("INSERT INTO targets(post_id,account_id,status,updated_at) VALUES(?,?,'pending',?)", (post_id, acc["id"], now))
    db.log("info", f"{series['name']}: Short en cola para {publish_at:%d/%m %H:%M} en {len(accounts)} cuenta(s)", post_id)
    worker.WAKE.set()
    return post_id


def _generate(day, series, stop: threading.Event, publish_time: str) -> None:
    if not is_generator_configured():
        raise RuntimeError(
            "No hay generador externo configurado. Define AUTOSHORTS_GENERATOR_SCRIPT "
            "(y opcionalmente AUTOSHORTS_GENERATOR_PYTHON) o sube vídeos manualmente desde Publicar."
        )
    if not PYTHON.is_file():
        raise RuntimeError(f"El intérprete configurado en AUTOSHORTS_GENERATOR_PYTHON no existe: {PYTHON}")
    out = output_dir(series)
    out.mkdir(parents=True, exist_ok=True)
    os.chmod(out, 0o700)
    config_path = out / "config.json"
    config = series_config.generation_options(series) | {"publish_time": publish_time}
    flags = os.O_CREAT | os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(config_path, flags, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(config, ensure_ascii=False, indent=2))
    env = os.environ.copy()
    env.update({"OMP_NUM_THREADS": "4", "MKL_NUM_THREADS": "4", "OPENBLAS_NUM_THREADS": "4"})
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(ROOT), env.get("PYTHONPATH", ""))))
    command = [str(PYTHON), str(GENERATOR), "--date", day.isoformat(), "--config", str(config_path), "--out-dir", str(out)]
    result = subprocess.run(
        command,
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=1500,
    )
    if stop.is_set():
        return
    if result.returncode:
        detail = (result.stdout + "\n" + result.stderr)[-1600:].strip()
        raise RuntimeError(detail or f"El generador terminó con código {result.returncode}.")


def run_series(series_id, stop, day=None, publish_at=None, queue=True, test=False):
    """Genera (y opcionalmente encola) el vídeo de una serie. `queue=False` = solo vista previa;
    `test=True` = lo sube en privado para revisarlo, sin afectar a la publicación automática."""
    with _lock:
        series = get(series_id)
        if not series:
            return
        tz = ZoneInfo(series["timezone"])
        day = day or datetime.now(tz).date()
        today = day.isoformat()
        try:
            db.update("series", series_id, last_attempt_at=time.time())
            _status(series_id, "running", f"Ejecutando generador externo para {day:%d/%m}.")
            if test:
                publish_at = datetime.now(tz) + timedelta(minutes=8)
            publish_at = publish_at or _publish_datetime(day, series)
            _generate(day, series, stop, publish_at.astimezone(tz).strftime("%H:%M"))
            if stop.is_set():
                return
            if not queue:
                _status(series_id, "preview", f"Vista previa del {day:%d/%m} lista; no se ha encolado.")
                return
            series = get(series_id)
            if test:
                post_id = _queue_video(day, publish_at, series, test=True)
                _status(series_id, "preview", f"Prueba privada del {day:%d/%m} en cola (publicación #{post_id}): "
                        "se sube a YouTube en privado en cuanto esté lista. La automatización no cambia.")
                return
            if not series["enabled"]:
                _status(series_id, "paused", "La automatización se ha pausado; el vídeo quedó guardado sin encolarse.", today)
                return
            post_id = _queue_video(day, publish_at, series)
            _status(series_id, "queued", f"Vídeo del {day:%d/%m} listo; se publica el "
                    f"{publish_at:%d/%m a las %H:%M} (publicación #{post_id}).", today)
        except Exception as exc:
            if any(e in str(exc) for e in NETWORK_ERRORS):
                # Sin internet o sin DNS: reintento en 3 min en vez de 15.
                db.update("series", series_id, last_attempt_at=time.time() - 12 * 60)
                db.log("warn", f"{series['name']}: sin conexión al generar el vídeo del {day:%d/%m}; reintento en 3 min")
                _status(series_id, "waiting", f"Sin conexión a internet para generar el vídeo del {day:%d/%m}; "
                        "se reintenta cada 3 minutos.")
                return
            db.log("error", f"Falló la automatización {series['name']}: {exc}")
            _status(series_id, "error", str(exc), today)
        finally:
            RUNNING.pop(series_id, None)


def start_run(series_id, stop, queue, test=False):
    if series_id in RUNNING:
        return False
    RUNNING[series_id] = threading.Thread(target=run_series, args=(series_id, stop),
                                          kwargs={"queue": queue or test, "test": test}, name=f"serie-{series_id}",
                                          daemon=True)
    RUNNING[series_id].start()
    return True


def get(series_id):
    row = db.one("SELECT * FROM series WHERE id=?", (series_id,))
    return series_config.series_row(row) if row else None


def next_publish(series, now_utc=None):
    """Próximo instante de publicación (timestamp) según días y zona horaria de la serie."""
    tz = ZoneInfo(series["timezone"])
    now = (now_utc or datetime.now(ZoneInfo("UTC"))).astimezone(tz)
    for offset in range(8):
        day = now.date() + timedelta(days=offset)
        at = _publish_datetime(day, series)
        if _enabled_today(day, series) and at > now:
            return at.timestamp()
    return None


def prepare_datetime(day, series):
    """Cuándo empieza a generarse el vídeo que se publica `day`.
    'eve': la víspera a `prepare_time`.
    'same_day': `prepare_minutes` antes de publicar."""
    publish_at = _publish_datetime(day, series)
    if series.get("prepare_mode") == "eve":
        return datetime.combine(day - timedelta(days=1), clock_time.fromisoformat(series.get("prepare_time") or "21:00"),
                                ZoneInfo(series["timezone"]))
    return publish_at - timedelta(minutes=int(series["prepare_minutes"]))


LATE_GRACE = timedelta(hours=4)  # si el equipo estuvo apagado, se recupera dentro de este margen


def _already_queued(series, day) -> bool:
    start = prepare_datetime(day, series).timestamp()
    end = (_publish_datetime(day, series) + LATE_GRACE + timedelta(hours=1)).timestamp()
    return bool(db.one("SELECT 1 FROM posts WHERE series_id=? AND scheduled_at BETWEEN ? AND ?",
                       (series["id"], start, end)))


def due(series, now_utc=None):
    """¿Toca generar ahora? Devuelve (día del vídeo, instante de publicación) o None; marca 'late' si no se llegó.
    Revisa hoy y mañana: en modo víspera el vídeo de mañana se prepara el día anterior."""
    tz = ZoneInfo(series["timezone"])
    now = (now_utc or datetime.now(ZoneInfo("UTC"))).astimezone(tz)
    if series["last_attempt_at"] and time.time() - series["last_attempt_at"] < 15 * 60:
        return None
    for day in (now.date(), now.date() + timedelta(days=1)):
        if not _enabled_today(day, series):
            continue
        publish_at = _publish_datetime(day, series)
        prepare_at = prepare_datetime(day, series)
        if now < prepare_at or _already_queued(series, day):
            continue
        if now >= publish_at + LATE_GRACE:
            if (series.get("updated_at") or 0) < prepare_at.timestamp() and not (
                    series["last_run_date"] == day.isoformat() and series["status"] == "late"):
                _status(series["id"], "late", f"El vídeo del {day:%d/%m} no se generó a tiempo. "
                        "Se reintenta con el siguiente.", day.isoformat())
            continue
        if now >= publish_at - timedelta(minutes=5):
            return day, now + timedelta(minutes=12)  # recuperación: se publica en cuanto esté listo
        return day, publish_at
    return None


def _loop(stop: threading.Event):
    while not stop.wait(10):
        try:
            for row in db.q("SELECT * FROM series WHERE enabled=1 AND kind='daily_series'"):
                series = series_config.series_row(row)
                when = due(series)
                if when and series["id"] not in RUNNING:
                    run_series(series["id"], stop, *when)
        except Exception as exc:
            db.log("error", f"Fallo en el planificador de automatizaciones: {exc}")


def start(stop: threading.Event) -> threading.Thread:
    db.x("UPDATE series SET status='error', message='Se reinició AutoShorts mientras se generaba; se reintentará.'"
         " WHERE status='running'")
    thread = threading.Thread(target=_loop, args=(stop,), name="series-scheduler", daemon=True)
    thread.start()
    return thread
