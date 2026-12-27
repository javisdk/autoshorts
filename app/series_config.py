"""Países, idiomas y validación de las automatizaciones (series) diarias."""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from string import Formatter
from zoneinfo import ZoneInfo

from . import db

ROOT = Path(__file__).resolve().parents[1]
REFERENCE_DIR = Path(os.environ.get("AUTOSHORTS_VOICE_DIR", db.DATA_DIR / "voices"))
YOUTUBE_CATEGORIES = {"10", "17", "20", "22", "23", "24", "26", "27", "28"}
TEMPLATE_FIELDS = {
    "date", "date_long", "country", "min_time", "max_time", "min_price", "max_price",
    "discount", "comparison", "source", "hashtags", "min_time_speech", "min_cents",
    "max_cents", "discount_clause", "comparison_script", "weekday", "min_hours", "max_hours", "link",
    "from_time",
}
TEMPLATE_KEYS = ("hook_template", "minimum_template", "comparison_template", "product_template", "cta_template",
                 "title_template", "description_template", "social_template")

# Catálogo de países e idiomas disponibles para el planificador. `VIDEO_READY`: combinaciones con generador activo.
# Qwen3-TTS locuta es, en, de, fr, it, pt, ko (entre otros); el resto necesitará otra voz.
COUNTRIES = {
    "ES": ("España", "🇪🇸", "Europe/Madrid", ["es"]),
    "PT": ("Portugal", "🇵🇹", "Europe/Lisbon", ["pt"]),
    "FR": ("Francia", "🇫🇷", "Europe/Paris", ["fr"]),
    "DE": ("Alemania", "🇩🇪", "Europe/Berlin", ["de"]),
    "AT": ("Austria", "🇦🇹", "Europe/Vienna", ["de"]),
    "CH": ("Suiza", "🇨🇭", "Europe/Zurich", ["de", "fr", "it"]),
    "BE": ("Bélgica", "🇧🇪", "Europe/Brussels", ["nl", "fr"]),
    "NL": ("Países Bajos", "🇳🇱", "Europe/Amsterdam", ["nl"]),
    "IE": ("Irlanda", "🇮🇪", "Europe/Dublin", ["en"]),
    "GB": ("Reino Unido", "🇬🇧", "Europe/London", ["en"]),
    "DK": ("Dinamarca", "🇩🇰", "Europe/Copenhagen", ["da"]),
    "CZ": ("Chequia", "🇨🇿", "Europe/Prague", ["cs"]),
    "PL": ("Polonia", "🇵🇱", "Europe/Warsaw", ["pl"]),
    "RO": ("Rumanía", "🇷🇴", "Europe/Bucharest", ["ro"]),
    "HU": ("Hungría", "🇭🇺", "Europe/Budapest", ["hu"]),
    "SI": ("Eslovenia", "🇸🇮", "Europe/Ljubljana", ["sl"]),
    "BR": ("Brasil", "🇧🇷", "America/Sao_Paulo", ["pt"]),
    "KR": ("Corea del Sur", "🇰🇷", "Asia/Seoul", ["ko"]),
    "NZ": ("Nueva Zelanda", "🇳🇿", "Pacific/Auckland", ["en"]),
}
LANGUAGES = {"es": "Español", "pt": "Portugués", "fr": "Francés", "de": "Alemán", "it": "Italiano", "nl": "Neerlandés",
             "en": "Inglés", "da": "Danés", "cs": "Checo", "pl": "Polaco", "ro": "Rumano", "hu": "Húngaro",
             "sl": "Esloveno", "ko": "Coreano"}
QWEN_LANGUAGES = {"es", "en", "de", "fr", "it", "pt", "ko"}
VIDEO_READY = {("ES", "es")}  # combinaciones país+idioma que el renderizador ya genera

# Contenido editable de una serie (guion, textos, voz y montaje) con sus valores por defecto.
CONTENT_DEFAULTS = {k[len("series_default_"):]: v for k, v in db.DEFAULTS.items()
                    if k.startswith("series_default_") and k not in db.LEGACY_SERIES_KEYS}
CONTENT_DEFAULTS["profile_link_text"] = "Enlace en el perfil"
CONTENT_DEFAULTS["social_template"] = (
    "Precio de la luz hoy {weekday} {date}: lo más barato, de {min_hours} ({min_price} €/kWh); lo más caro, de "
    "{max_hours} ({max_price} €/kWh). Guárdalo para aprovechar la hora más barata. {hashtags}")
NUMERIC = {
    "enhance_nfe": (1, 128, int), "enhance_chunk_seconds": (5, 60, int), "music_volume": (0, 0.6, float),
    "voice_intro_delay": (0, 2, float), "line_gap_seconds": (0, 1, float), "comparison_min_seconds": (0.5, 8, float),
    "product_transition_gap": (0, 2, float), "ending_hold_seconds": (0, 3, float),
    "qwen_temperature": (0.1, 2, float), "qwen_top_p": (0.1, 1, float), "qwen_top_k": (1, 100, int),
    "qwen_repetition_penalty": (0.5, 2, float),
}


def catalog() -> dict:
    return {
        "countries": [{"code": c, "name": n, "flag": f, "timezone": tz, "languages": langs,
                       "video_ready": [lang for lang in langs if (c, lang) in VIDEO_READY]}
                      for c, (n, f, tz, langs) in COUNTRIES.items()],
        "languages": [{"code": c, "name": n, "voice": c in QWEN_LANGUAGES} for c, n in LANGUAGES.items()],
        "content_defaults": CONTENT_DEFAULTS,
    }


def list_references() -> dict:
    default_transcript_path = REFERENCE_DIR / "transcripcion.txt"
    default_transcript = default_transcript_path.read_text(encoding="utf-8").strip() if default_transcript_path.is_file() else ""
    voices = [path.name for path in sorted(REFERENCE_DIR.glob("*.wav")) if path.is_file()] if REFERENCE_DIR.is_dir() else []
    return {
        "voices": voices,
        "default_voice": voices[0] if voices else "",
        "default_transcript": default_transcript,
    }


def series_row(row: dict) -> dict:
    """Serie lista para la API: JSON decodificado y contenido completado con los valores por defecto."""
    out = dict(row)
    out["account_ids"] = db.loads(row["account_ids"], [])
    out["options"] = db.loads(row["options"])
    out["content"] = CONTENT_DEFAULTS | db.loads(row["content"])
    out["video_ready"] = (row["country"], row["language"]) in VIDEO_READY
    return out


def _flag(value) -> bool:
    return str(value).lower() in {"1", "true", "yes", "on"}


def validate_series(body: dict, current: dict | None = None) -> dict:
    """Valida lo que llega del editor y devuelve las columnas a guardar en `series`."""
    cur = current or {}
    out = {}
    name = str(body.get("name", cur.get("name", ""))).strip()
    if not name or len(name) > 80:
        raise ValueError("Ponle a la automatización un nombre de hasta 80 caracteres.")
    out["name"] = name

    country = str(body.get("country", cur.get("country", "ES"))).upper()
    if country not in COUNTRIES:
        raise ValueError("País no disponible.")
    language = str(body.get("language", cur.get("language", COUNTRIES[country][3][0])))
    if language not in LANGUAGES:
        raise ValueError("Idioma no disponible.")
    timezone = str(body.get("timezone", cur.get("timezone") or COUNTRIES[country][2]))
    ZoneInfo(timezone)  # lanza si no existe
    out |= {"country": country, "language": language, "timezone": timezone}

    publish_time = str(body.get("publish_time", cur.get("publish_time", "19:00")))
    datetime.strptime(publish_time, "%H:%M")
    prepare = int(body.get("prepare_minutes", cur.get("prepare_minutes", 30)))
    if not 5 <= prepare <= 360:
        raise ValueError("El tiempo de preparación debe estar entre 5 y 360 minutos.")
    raw_days = body.get("weekdays", cur.get("weekdays", "0,1,2,3,4,5,6"))
    days = sorted({int(d) for d in (raw_days if isinstance(raw_days, list) else str(raw_days).split(",")) if str(d) != ""})
    if not days or any(d < 0 or d > 6 for d in days):
        raise ValueError("Elige al menos un día válido de la semana.")
    out |= {"publish_time": publish_time, "prepare_minutes": prepare, "weekdays": ",".join(map(str, days))}
    mode = str(body.get("prepare_mode", cur.get("prepare_mode") or "same_day"))
    if mode not in {"same_day", "eve"}:
        raise ValueError("Modo de preparación no válido.")
    prepare_time = str(body.get("prepare_time", cur.get("prepare_time") or "21:00"))
    eve_clock = datetime.strptime(prepare_time, "%H:%M").time()
    if mode == "eve" and country == "ES" and eve_clock < datetime.strptime("20:30", "%H:%M").time():
        raise ValueError("Red Eléctrica publica los precios del día siguiente hacia las 20:15: "
                         "genera la víspera a las 20:30 o más tarde.")
    out |= {"prepare_mode": mode, "prepare_time": prepare_time}

    ids = body.get("account_ids", cur.get("account_ids", []))
    ids = sorted({int(i) for i in (ids if isinstance(ids, list) else json.loads(ids or "[]"))})
    if ids:
        found = {r["id"] for r in db.q(f"SELECT id FROM accounts WHERE id IN ({','.join('?' * len(ids))})", ids)}
        if found != set(ids):
            raise ValueError("Alguna de las cuentas elegidas ya no existe.")
    out["account_ids"] = json.dumps(ids)

    enabled = _flag(body.get("enabled", cur.get("enabled", 0)))
    if enabled and not ids:
        raise ValueError("Elige al menos una cuenta antes de activar la automatización.")
    if enabled and (country, language) not in VIDEO_READY:
        raise ValueError(f"El generador de vídeo todavía no tiene precios ni locución para {COUNTRIES[country][0]} "
                         f"en {LANGUAGES[language].lower()}. Puedes dejarla preparada y activarla cuando esté.")
    out["enabled"] = int(enabled)

    opts = {**cur.get("options", {}), **(body.get("options") or {})}
    if opts.get("yt_privacy", "public") not in {"public", "unlisted", "private"}:
        raise ValueError("La visibilidad de YouTube no es válida.")
    if str(opts.get("yt_category", "28")) not in YOUTUBE_CATEGORIES:
        raise ValueError("Elige una categoría de YouTube disponible.")
    if opts.get("tt_mode", "direct") not in {"direct", "inbox"}:
        raise ValueError("Modo de TikTok no válido.")
    out["options"] = json.dumps(opts)

    content = {**cur.get("content", {}), **(body.get("content") or {})}
    content = {k: str(v) for k, v in content.items() if k in CONTENT_DEFAULTS}
    _validate_content(content)
    out["content"] = json.dumps(content, ensure_ascii=False)
    return out


def _validate_content(c: dict) -> None:
    if c.get("voice_reference"):
        raw = Path(c["voice_reference"])
        path = (raw if raw.is_absolute() else REFERENCE_DIR / raw).resolve()
        if path.parent != REFERENCE_DIR.resolve() or path.suffix.lower() != ".wav" or not path.is_file():
            raise ValueError("La voz de referencia debe ser un archivo WAV dentro de AUTOSHORTS_VOICE_DIR.")
        c["voice_reference"] = path.name
    if len(c.get("voice_transcript", "")) > 15000:
        raise ValueError("La transcripción de la voz supera los 15.000 caracteres.")
    for key, (lower, upper, cast) in NUMERIC.items():
        if c.get(key, "") == "":
            continue
        number = cast(float(c[key])) if cast is int else cast(c[key])
        if not lower <= number <= upper:
            raise ValueError(f"{key}: el valor debe estar entre {lower} y {upper}.")
        c[key] = str(number)
    if len(c.get("title_template", "")) > 100:
        raise ValueError("El título de YouTube no puede superar 100 caracteres.")
    if len(c.get("description_template", "")) > 4800:
        raise ValueError("La descripción de YouTube no puede superar 4.800 caracteres.")
    for key in TEMPLATE_KEYS:
        if key not in c:
            continue
        if len(c[key]) > 2200:
            raise ValueError(f"{key}: el texto es demasiado largo.")
        try:
            for _, field, _, _ in Formatter().parse(c[key]):
                if field and field not in TEMPLATE_FIELDS:
                    raise ValueError(f"Variable {{{field}}} desconocida.")
        except ValueError as exc:
            raise ValueError(f"Plantilla no válida ({key}): {exc}") from exc
    if len(c.get("profile_link_text", "")) > 120:
        raise ValueError("El texto «enlace en el perfil» no puede superar 120 caracteres.")
    if len(c.get("hashtags", "")) > 500:
        raise ValueError("Los hashtags no pueden superar 500 caracteres.")


def generation_options(series: dict) -> dict:
    """Configuración JSON que recibe el script generador externo para una serie."""
    content = series["content"]
    ref_name = content.get("voice_reference") or CONTENT_DEFAULTS["voice_reference"]
    reference = (Path(ref_name) if Path(ref_name).is_absolute() else REFERENCE_DIR / ref_name) if ref_name else None
    transcript = content.get("voice_transcript", "").strip()
    transcript_file = REFERENCE_DIR / "transcripcion.txt"
    if not transcript and transcript_file.is_file():
        transcript = transcript_file.read_text(encoding="utf-8").strip()
    options = {k: v for k, v in content.items() if k not in ("voice_reference", "voice_transcript") and v not in (None, "")}
    options |= {
        "voice_reference": str(reference.resolve()) if reference and reference.exists() else "",
        "voice_transcript": transcript,
        "country": series["country"],
        "language": series["language"],
    }
    return options
