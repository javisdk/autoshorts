"""Planificador de automatizaciones (series) diarias.
Cada serie tiene su país, idioma, zona horaria, hora y cuentas destino; invoca un generador externo
configurado mediante AUTOSHORTS_GENERATOR_SCRIPT y encola el resultado para todas sus cuentas."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from urllib.parse import quote
from datetime import datetime, time as clock_time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import db, series_config, worker

ROOT = Path(__file__).resolve().parents[1]
PYTHON = Path(os.environ.get("AUTOSHORTS_GENERATOR_PYTHON") or sys.executable)
_GEN_ENV = os.environ.get("AUTOSHORTS_GENERATOR_SCRIPT", "").strip()
GENERATOR = Path(_GEN_ENV) if _GEN_ENV else None
VIDEO_PREFIX = os.environ.get("AUTOSHORTS_VIDEO_PREFIX", "daily-short")
OUTPUT = db.VIDEOS_DIR
PRICES = db.DATA_DIR / "prices"  # precios de ESIOS guardados la víspera: a la hora de generar no hace falta red
ESIOS = "https://api.esios.ree.es/archives/70/download_json?locale=es&date="
NETWORK_ERRORS = ("name resolution", "urlopen error", "timed out", "Connection", "Network is unreachable")
_last_prefetch = {}
RUNNING = {}  # series_id -> hilo; una serie no se genera dos veces a la vez
_lock = threading.Lock()  # solo un generador a la vez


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


# Plataformas donde un enlace en el texto se puede pulsar (o al menos copiar desde el ordenador). En TikTok e
# Instagram los enlaces del texto no funcionan: se sustituye por «enlace en el perfil».
LINK_IN_TEXT = {"youtube", "facebook"}


def platform_link(series, platform) -> str:
    """Enlace de la app. En YouTube va limpio y corto porque sale en la segunda línea de la descripción;
    en el resto lleva UTM por plataforma y país para medir en Play Console de dónde vienen las descargas."""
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
        raise RuntimeError("La generación terminó sin dejar el MP4 y la ficha de textos.")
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
        raise RuntimeError("El vídeo terminó demasiado tarde; sus precios ya no merecen publicarse hoy.")
    duplicate = None if test else db.one("SELECT id FROM posts WHERE series_id=? AND title=?", (series["id"], title))
    if duplicate:
        raise RuntimeError(f"Esta automatización ya tiene en cola el vídeo de hoy (publicación #{duplicate['id']}).")

    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-show_entries",
         "format=duration", "-of", "json", str(video_path)],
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


def _generate(day, series, stop: threading.Event, from_time: str) -> None:
    if not GENERATOR or not GENERATOR.is_file():
        raise RuntimeError(
            "No hay generador externo configurado. Define AUTOSHORTS_GENERATOR_SCRIPT "
            "(y opcionalmente AUTOSHORTS_GENERATOR_PYTHON) o sube vídeos manualmente desde Publicar."
        )
    if not PYTHON.is_file():
        raise RuntimeError(f"El intérprete configurado en AUTOSHORTS_GENERATOR_PYTHON no existe: {PYTHON}")
    out = output_dir(series)
    out.mkdir(parents=True, exist_ok=True)
    config_path = out / "config.json"
    # from_time: el vídeo solo anuncia horas que aún no han pasado cuando se publique.
    config = series_config.generation_options(series) | {"from_time": from_time}
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(config_path, 0o600)
    env = os.environ.copy()
    env.update({"OMP_NUM_THREADS": "4", "MKL_NUM_THREADS": "4", "OPENBLAS_NUM_THREADS": "4"})
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(ROOT), env.get("PYTHONPATH", ""))))
    command = [str(PYTHON), str(GENERATOR), "--date", day.isoformat(), "--config", str(config_path), "--out-dir", str(out)]
    archive = prefetch_prices(day) if series["country"] == "ES" else None
    if archive:
        command += ["--archive", str(archive)]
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
    `test=True` = lo sube ya en privado para revisarlo, sin tocar la publicación automática."""
    with _lock:
        series = get(series_id)
        if not series:
            return
        tz = ZoneInfo(series["timezone"])
        day = day or datetime.now(tz).date()  # la vista previa usa los precios de hoy
        today = day.isoformat()
        try:
            db.update("series", series_id, last_attempt_at=time.time())
            _status(series_id, "running", f"Preparando locución, montaje y datos de {day:%d/%m}.")
            if test:
                publish_at = datetime.now(tz) + timedelta(minutes=8)  # la generación tarda unos 6 min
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
                        "se sube a YouTube en privado en cuanto esté. La automatización sigue igual.")
                return
            if not series["enabled"]:
                _status(series_id, "paused", "La automatización se ha pausado; el vídeo quedó guardado sin encolarse.", today)
                return
            post_id = _queue_video(day, publish_at, series)
            _status(series_id, "queued", f"Short del {day:%d/%m} listo con sus precios; se publica el "
                    f"{publish_at:%d/%m a las %H:%M} (publicación #{post_id}).", today)
        except Exception as exc:
            if any(e in str(exc) for e in NETWORK_ERRORS):
                # Sin internet o sin DNS: reintento en 3 min en vez de 15 (el aviso queda en el registro).
                db.update("series", series_id, last_attempt_at=time.time() - 12 * 60)
                db.log("warn", f"{series['name']}: sin conexión al generar el vídeo del {day:%d/%m}; reintento en 3 min")
                _status(series_id, "waiting", f"Sin conexión a internet para generar el vídeo del {day:%d/%m}; "
                        "se reintenta cada 3 minutos.")
                return
            if "intervalos" in str(exc) and "ESIOS" in str(exc):
                # Red Eléctrica aún no ha publicado el día completo (suele estar hacia las 20:15 de la víspera).
                _status(series_id, "waiting", f"Red Eléctrica aún no ha publicado los precios del {day:%d/%m}; "
                        "se reintenta en 15 minutos.")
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
    """Próxima hora de publicación (timestamp) según días y zona horaria de la serie."""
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
    'eve': la víspera a `prepare_time` (los precios del día siguiente salen hacia las 20:15).
    'same_day': `prepare_minutes` antes de publicar."""
    publish_at = _publish_datetime(day, series)
    if series.get("prepare_mode") == "eve":
        return datetime.combine(day - timedelta(days=1), clock_time.fromisoformat(series.get("prepare_time") or "21:00"),
                                ZoneInfo(series["timezone"]))
    return publish_at - timedelta(minutes=int(series["prepare_minutes"]))


LATE_GRACE = timedelta(hours=4)  # si el PC estuvo apagado, se publica tarde mientras los precios sigan siendo útiles


def _already_queued(series, day) -> bool:
    start = prepare_datetime(day, series).timestamp()
    end = (_publish_datetime(day, series) + LATE_GRACE + timedelta(hours=1)).timestamp()
    return bool(db.one("SELECT 1 FROM posts WHERE series_id=? AND scheduled_at BETWEEN ? AND ?",
                       (series["id"], start, end)))


def due(series, now_utc=None):
    """¿Toca generar ahora? Devuelve (día del vídeo, hora de publicación) o None; marca 'late' si no se llegó.
    Mira hoy y mañana: en modo víspera el vídeo de mañana se genera esta noche, y si esa noche el PC
    estaba apagado se recupera por la mañana mientras quede tiempo antes de publicar."""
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
            # Solo es «tarde» si ya estaba activa así antes de la hora de preparar (p. ej. el PC estaba apagado);
            # si se activa o se cambia la hora después, simplemente empieza el siguiente día.
            if (series.get("updated_at") or 0) < prepare_at.timestamp() and not (
                    series["last_run_date"] == day.isoformat() and series["status"] == "late"):
                _status(series["id"], "late", f"El vídeo del {day:%d/%m} no se generó a tiempo (¿estaba el PC "
                        "apagado?). Se reintenta con el siguiente.", day.isoformat())
            continue
        if now >= publish_at - timedelta(minutes=5):
            return day, now + timedelta(minutes=12)  # recuperación: se publica en cuanto esté listo
        return day, publish_at
    return None


def prefetch_prices(day):
    """Descarga y guarda los precios PVPC de `day` si el día está completo. Devuelve la ruta o None."""
    path = PRICES / f"esios-{day}.json"
    if path.is_file():
        return path
    if time.time() - _last_prefetch.get(day, 0) < 600:
        return None
    _last_prefetch[day] = time.time()
    try:
        req = urllib.request.Request(f"{ESIOS}{day}", headers={"Accept": "application/json", "User-Agent": "autoshorts/1.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            payload = json.load(r)
        rows = [row for row in payload.get("PVPC", []) if row.get("Dia") == day.strftime("%d/%m/%Y")]
        if len(rows) < 23 or any(row.get("PCB") is None and row.get("GEN") is None for row in rows):
            return None  # aún no publicado del todo; el generador lo comprobará con detalle
        PRICES.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
        db.log("info", f"Precios del {day:%d/%m} guardados para generar el Short sin depender de internet")
        for old in sorted(PRICES.glob("esios-*.json"))[:-30]:
            old.unlink()
        return path
    except Exception:
        return None


def _prefetch_due(series):
    """La víspera desde las 20:30 (y el mismo día si faltan) se guardan los precios de España."""
    if series["country"] != "ES":
        return
    now = datetime.now(ZoneInfo("Europe/Madrid"))
    days = [now.date()] + ([now.date() + timedelta(days=1)] if now.hour * 60 + now.minute >= 20 * 60 + 30 else [])
    for day in days:
        if _enabled_today(day, series):
            prefetch_prices(day)


def _loop(stop: threading.Event):
    while not stop.wait(10):
        try:
            for row in db.q("SELECT * FROM series WHERE enabled=1 AND kind='daily_electricity'"):
                series = series_config.series_row(row)
                _prefetch_due(series)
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
