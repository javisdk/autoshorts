"""Países, idiomas y validación de las automatizaciones (series) diarias."""
from __future__ import annotations

import json
import math
import os
from datetime import datetime
from pathlib import Path
from string import Formatter
from zoneinfo import ZoneInfo

from . import db

ROOT = Path(__file__).resolve().parents[1]
REFERENCE_DIR = Path(os.environ.get("AUTOSHORTS_VOICE_DIR", db.DATA_DIR / "voices"))
YOUTUBE_CATEGORIES = {"10", "17", "20", "22", "23", "24", "26", "27", "28"}
_MAX_SQLITE_INT = (1 << 63) - 1
TEMPLATE_FIELDS = {
    "date", "date_long", "weekday", "country", "language", "topic",
    "headline", "summary", "detail", "cta", "link", "source", "hashtags",
    "publish_time",
}
TEMPLATE_KEYS = (
    "hook_template", "minimum_template", "comparison_template", "product_template",
    "cta_template", "title_template", "description_template", "social_template",
)

# Catálogo de países e idiomas disponibles para el planificador de series diarias.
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
    "US": ("Estados Unidos", "🇺🇸", "America/New_York", ["en"]),
    "MX": ("México", "🇲🇽", "America/Mexico_City", ["es"]),
    "AR": ("Argentina", "🇦🇷", "America/Argentina/Buenos_Aires", ["es"]),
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
LANGUAGES = {
    "es": "Español", "pt": "Portugués", "fr": "Francés", "de": "Alemán", "it": "Italiano",
    "nl": "Neerlandés", "en": "Inglés", "da": "Danés", "cs": "Checo", "pl": "Polaco",
    "ro": "Rumano", "hu": "Húngaro", "sl": "Esloveno", "ko": "Coreano",
}

# Contenido editable de una serie (guion, textos, voz y ajustes) con sus valores por defecto.
CONTENT_DEFAULTS = {k[len("series_default_"):]: v for k, v in db.DEFAULTS.items()
                    if k.startswith("series_default_") and k not in db.LEGACY_SERIES_KEYS}
CONTENT_DEFAULTS["profile_link_text"] = "Enlace en el perfil"
CONTENT_DEFAULTS["social_template"] = "{topic} ({weekday} {date}): {summary} {hashtags}"
NUMERIC = {
    "enhance_nfe": (1, 128, int), "enhance_chunk_seconds": (5, 60, int), "music_volume": (0, 0.6, float),
    "voice_intro_delay": (0, 2, float), "line_gap_seconds": (0, 1, float), "comparison_min_seconds": (0.5, 8, float),
    "product_transition_gap": (0, 2, float), "ending_hold_seconds": (0, 3, float),
    "qwen_temperature": (0.1, 2, float), "qwen_top_p": (0.1, 1, float), "qwen_top_k": (1, 100, int),
    "qwen_repetition_penalty": (0.5, 2, float),
}


def catalog() -> dict:
    return {
        "countries": [{"code": c, "name": n, "flag": f, "timezone": tz, "languages": langs}
                      for c, (n, f, tz, langs) in COUNTRIES.items()],
        "languages": [{"code": c, "name": n} for c, n in LANGUAGES.items()],
        "content_defaults": CONTENT_DEFAULTS,
    }


def list_references() -> dict:
    default_transcript_path = db.safe_child_path(REFERENCE_DIR, REFERENCE_DIR / "transcripcion.txt")
    default_transcript = (
        default_transcript_path.read_text(encoding="utf-8").strip()
        if default_transcript_path and default_transcript_path.is_file()
        else ""
    )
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
    out["options"] = db.loads_dict(row["options"])
    out["content"] = CONTENT_DEFAULTS | db.loads_dict(row["content"])
    return out


def _flag(value) -> bool:
    return str(value).lower() in {"1", "true", "yes", "on"}


def validate_series(body: dict, current: dict | None = None) -> dict:
    """Valida lo que llega del editor y devuelve las columnas a guardar en `series`."""
    cur = current or {}
    out = {}
    for str_key in ("name", "country", "language", "timezone", "publish_time", "prepare_mode", "prepare_time"):
        if str_key in body and (body[str_key] is None or isinstance(body[str_key], (bool, int, float, dict, list))):
            raise ValueError(f"{str_key}: se esperaba texto.")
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

    publish_time = datetime.strptime(str(body.get("publish_time", cur.get("publish_time", "09:00"))).strip(), "%H:%M").strftime("%H:%M")
    raw_prepare = body.get("prepare_minutes", cur.get("prepare_minutes", 30))
    if raw_prepare is None or isinstance(raw_prepare, (bool, float, dict, list)):
        raise ValueError("El tiempo de preparación debe ser un entero entre 5 y 360 minutos.")
    prepare = int(raw_prepare)
    if not 5 <= prepare <= 360:
        raise ValueError("El tiempo de preparación debe estar entre 5 y 360 minutos.")
    raw_days = body.get("weekdays", cur.get("weekdays", "0,1,2,3,4,5,6"))
    if raw_days is None or isinstance(raw_days, (bool, int, float, dict)):
        raise ValueError("Elige al menos un día válido de la semana.")
    day_items = raw_days if isinstance(raw_days, list) else str(raw_days).split(",")
    days_set = set()
    for d in day_items:
        if d == "":
            continue
        if d is None or isinstance(d, (bool, float, dict, list)):
            raise ValueError("Elige al menos un día válido de la semana.")
        di = int(d)
        if not (0 <= di <= 6):
            raise ValueError("Elige al menos un día válido de la semana.")
        days_set.add(di)
    days = sorted(days_set)
    if not days:
        raise ValueError("Elige al menos un día válido de la semana.")
    out |= {"publish_time": publish_time, "prepare_minutes": prepare, "weekdays": ",".join(map(str, days))}

    mode = str(body.get("prepare_mode", cur.get("prepare_mode") or "same_day"))
    if mode not in {"same_day", "eve"}:
        raise ValueError("Modo de preparación no válido.")
    prepare_time = datetime.strptime(str(body.get("prepare_time", cur.get("prepare_time") or "21:00")).strip(), "%H:%M").strftime("%H:%M")
    out |= {"prepare_mode": mode, "prepare_time": prepare_time}

    ids = body.get("account_ids", cur.get("account_ids", []))
    if ids is None:
        raise ValueError("account_ids: se esperaba una lista de IDs.")
    if isinstance(ids, list):
        raw_id_list = ids
    elif isinstance(ids, str):
        raw_id_list = json.loads(ids or "[]")
        if not isinstance(raw_id_list, list):
            raise ValueError("account_ids: se esperaba una lista de IDs.")
    else:
        raise ValueError("account_ids: se esperaba una lista de IDs.")
    parsed_ids = []
    for i in raw_id_list:
        if i is None or isinstance(i, (bool, float, dict, list)):
            raise ValueError("account_ids: ID no válido.")
        val = int(i)
        if not (1 <= val <= _MAX_SQLITE_INT):
            raise ValueError("account_ids: ID fuera de rango.")
        parsed_ids.append(val)
    ids = sorted(set(parsed_ids))
    if ids:
        found = {r["id"] for r in db.q(f"SELECT id FROM accounts WHERE id IN ({','.join('?' * len(ids))})", ids)}
        if found != set(ids):
            raise ValueError("Alguna de las cuentas elegidas ya no existe.")
    out["account_ids"] = json.dumps(ids)

    enabled = _flag(body.get("enabled", cur.get("enabled", 0)))
    if enabled and not ids:
        raise ValueError("Elige al menos una cuenta antes de activar la automatización.")
    out["enabled"] = int(enabled)

    raw_options = body.get("options", {})
    if not isinstance(raw_options, dict):
        raise ValueError("options: se esperaba un objeto JSON.")
    opts = {**cur.get("options", {}), **raw_options}
    if opts.get("yt_privacy", "public") not in {"public", "unlisted", "private"}:
        raise ValueError("La visibilidad de YouTube no es válida.")
    if str(opts.get("yt_category", "28")) not in YOUTUBE_CATEGORIES:
        raise ValueError("Elige una categoría de YouTube disponible.")
    if opts.get("tt_mode", "direct") not in {"direct", "inbox"}:
        raise ValueError("Modo de TikTok no válido.")
    if "yt_tags" in opts:
        if opts["yt_tags"] is None:
            opts.pop("yt_tags", None)
        elif not isinstance(opts["yt_tags"], str):
            raise ValueError("options.yt_tags: se esperaba texto.")
    out["options"] = json.dumps(opts)

    raw_content = body.get("content", {})
    if not isinstance(raw_content, dict):
        raise ValueError("content: se esperaba un objeto JSON.")
    for k, v in raw_content.items():
        if k in CONTENT_DEFAULTS and (
            v is None
            or isinstance(v, (bool, dict, list))
            or (k not in NUMERIC and isinstance(v, (int, float)))
        ):
            raise ValueError(f"{k}: se esperaba texto.")
    content = {**cur.get("content", {}), **raw_content}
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
        if cast is int:
            number = int(str(c[key]).strip())
        else:
            raw_num = float(c[key])
            if not math.isfinite(raw_num):
                raise ValueError(f"{key}: el valor debe ser finito.")
            number = cast(raw_num)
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
        max_len = 4800 if key == "description_template" else 2200
        if len(c[key]) > max_len:
            raise ValueError(f"{key}: el texto es demasiado largo.")
        try:
            for _, field, format_spec, conversion in Formatter().parse(c[key]):
                if field is not None:
                    if field not in TEMPLATE_FIELDS:
                        raise ValueError(f"Variable {{{field}}} desconocida.")
                    if format_spec or conversion:
                        raise ValueError(f"Formato no permitido en {{{field}}}.")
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
    raw_ref = (Path(ref_name) if Path(ref_name).is_absolute() else REFERENCE_DIR / ref_name) if ref_name else None
    reference = db.safe_child_path(REFERENCE_DIR, raw_ref) if raw_ref else None
    transcript = content.get("voice_transcript", "").strip()
    transcript_file = db.safe_child_path(REFERENCE_DIR, REFERENCE_DIR / "transcripcion.txt")
    if not transcript and transcript_file and transcript_file.is_file():
        transcript = transcript_file.read_text(encoding="utf-8").strip()
    options = {k: v for k, v in content.items() if k not in ("voice_reference", "voice_transcript") and v not in (None, "")}
    options |= {
        "voice_reference": str(reference) if reference and reference.is_file() else "",
        "voice_transcript": transcript,
        "country": series["country"],
        "language": series["language"],
    }
    return options
