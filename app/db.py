"""SQLite: un único fichero, sin servidor. Cada llamada abre su propia conexión
(seguro entre hilos) y el modo WAL permite leer mientras el worker escribe."""
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

DATA_DIR = Path(os.environ.get("AUTOSHORTS_DATA", Path(__file__).resolve().parent.parent / "data"))
VIDEOS_DIR = DATA_DIR / "videos"
BACKUP_DIR = DATA_DIR / "backups"
DB_PATH = DATA_DIR / "autoshorts.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS accounts (
  id INTEGER PRIMARY KEY,
  platform TEXT NOT NULL,              -- youtube | tiktok | instagram | facebook
  external_id TEXT NOT NULL,           -- channelId / open_id / IG user id / page id
  name TEXT, nickname TEXT, avatar TEXT,
  access_token TEXT, refresh_token TEXT,
  token_expires_at REAL DEFAULT 0, refresh_expires_at REAL DEFAULT 0,
  scopes TEXT DEFAULT '',
  enabled INTEGER DEFAULT 1,
  status TEXT DEFAULT 'ok',            -- ok | reauth | error
  last_error TEXT, stats TEXT DEFAULT '{}', synced_at REAL DEFAULT 0,
  created_at REAL, updated_at REAL,
  UNIQUE(platform, external_id)
);

CREATE TABLE IF NOT EXISTS posts (
  id INTEGER PRIMARY KEY,
  video_path TEXT NOT NULL, original_name TEXT, size INTEGER, duration REAL, width INTEGER, height INTEGER,
  title TEXT, description TEXT, tags TEXT, tiktok_caption TEXT,
  options TEXT DEFAULT '{}',
  scheduled_at REAL NOT NULL,
  created_at REAL
);

-- Automatizaciones: cada serie genera su vídeo diario (país + idioma) y lo reparte entre sus cuentas.
CREATE TABLE IF NOT EXISTS series (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  kind TEXT DEFAULT 'daily_electricity',
  enabled INTEGER DEFAULT 0,
  country TEXT DEFAULT 'ES', language TEXT DEFAULT 'es', timezone TEXT DEFAULT 'Europe/Madrid',
  publish_time TEXT DEFAULT '19:00', prepare_minutes INTEGER DEFAULT 30, weekdays TEXT DEFAULT '0,1,2,3,4,5,6',
  account_ids TEXT DEFAULT '[]',       -- cuentas destino de cualquier plataforma
  options TEXT DEFAULT '{}',           -- opciones por plataforma (yt_privacy, tt_mode, ig_share_to_feed...)
  content TEXT DEFAULT '{}',           -- guion, textos, voz y ajustes de montaje
  status TEXT DEFAULT 'paused', message TEXT DEFAULT '',
  last_run_date TEXT DEFAULT '', last_attempt_at REAL DEFAULT 0,
  created_at REAL, updated_at REAL
);

CREATE TABLE IF NOT EXISTS targets (
  id INTEGER PRIMARY KEY,
  post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
  account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  status TEXT DEFAULT 'pending',       -- pending | running | processing | done | error | cancelled
  attempts INTEGER DEFAULT 0, next_try_at REAL DEFAULT 0,
  remote_id TEXT, url TEXT, error TEXT, resume TEXT,
  updated_at REAL
);

CREATE TABLE IF NOT EXISTS templates (
  id INTEGER PRIMARY KEY, name TEXT, title TEXT, description TEXT, tags TEXT, tiktok_caption TEXT
);

CREATE TABLE IF NOT EXISTS logs (
  id INTEGER PRIMARY KEY, ts REAL, level TEXT, msg TEXT, post_id INTEGER, account_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_targets_status ON targets(status);
CREATE INDEX IF NOT EXISTS idx_posts_sched ON posts(scheduled_at);
"""

DEFAULTS = {
    "youtube_client_id": "", "youtube_client_secret": "",
    "tiktok_client_key": "", "tiktok_client_secret": "",
    "tiktok_redirect_uri": "",
    "tiktok_scopes": "user.info.basic,video.publish,video.upload",
    "meta_app_id": "", "meta_app_secret": "",
    "meta_redirect_uri": "",
    "meta_graph_version": "v26.0",
    "app_link": os.environ.get("AUTOSHORTS_APP_LINK", ""),
    "public_url": os.environ.get("AUTOSHORTS_PUBLIC_URL", f"http://localhost:{os.environ.get('AUTOSHORTS_PORT', '8790')}"),
    "slots": "12:00,19:00",
    "max_attempts": "6",
    "youtube_add_shorts_tag": "1",
    "tiktok_private_fallback": "1",
    "delete_after_days": "0",       # 0 = nunca borrar vídeos publicados
    "series_default_enabled": "0",
    "series_default_publish_time": "19:00",
    "series_default_prepare_minutes": "30",
    "series_default_weekdays": "0,1,2,3,4,5,6",
    "series_default_account_id": "",
    "series_default_visibility": "public",
    "series_default_category": "28",
    "series_default_kids": "0",
    "series_default_voice_reference": "",
    "series_default_voice_transcript": "",
    "series_default_hook_template": "¿Cuándo te sale más barata la luz?",
    "series_default_minimum_template": "De {min_time_speech}, te cuesta {min_cents}.",
    "series_default_comparison_template": "{comparison_script}",
    "series_default_product_template": "Consulta los precios de hoy y mañana hora a hora.",
    "series_default_cta_template": "Más información en el enlace del perfil.",
    "series_default_title_template": "Precio de la luz hoy {weekday} {date}: más barata de {min_hours} #Shorts",
    "series_default_description_template": "Precio de la luz hoy, {weekday} {date_long}, en España peninsular (tarifa PVPC)\n\n{comparison}\n\nConsulta los precios hora a hora: {link}\n\nDatos oficiales de Red Eléctrica (ESIOS): {source}\n{hashtags}",
    "series_default_hashtags": "#PrecioDeLaLuz #PrecioLuz #PVPC #AhorroEnergetico #FacturaDeLaLuz",
    "series_default_enhance_nfe": "64",
    "series_default_enhance_chunk_seconds": "30",
    "series_default_music_volume": "0.27",
    "series_default_voice_intro_delay": "0.35",
    "series_default_line_gap_seconds": "0.12",
    "series_default_comparison_min_seconds": "2.0",
    "series_default_product_transition_gap": "0.20",
    "series_default_ending_hold_seconds": "0.15",
    "series_default_qwen_temperature": "",
    "series_default_qwen_top_p": "",
    "series_default_qwen_top_k": "",
    "series_default_qwen_repetition_penalty": "",
    "series_default_last_run_date": "",
    "series_default_last_attempt_at": "0",
    "series_default_status": "paused",
    "series_default_message": "Activa la serie diaria y elige la cuenta destino y la hora.",
}


@contextmanager
def connect():
    """Conexión que hace commit (o rollback si hay error) y siempre se cierra."""
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    try:
        with con:
            yield con
    finally:
        con.close()


def init():
    for d in (DATA_DIR, VIDEOS_DIR, BACKUP_DIR):
        d.mkdir(parents=True, exist_ok=True)
    os.chmod(DATA_DIR, 0o700)  # contiene tokens
    with connect() as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript(SCHEMA)
        for k, v in DEFAULTS.items():
            con.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, v))
        _migrate(con)


# Columnas añadidas tras la primera versión; se comprueban antes del ALTER para que init() sea repetible.
COLUMNS = {
    "accounts": {"country": "TEXT DEFAULT ''", "language": "TEXT DEFAULT ''", "extra": "TEXT DEFAULT '{}'"},
    "posts": {"instagram_caption": "TEXT", "facebook_caption": "TEXT", "series_id": "INTEGER"},
    "series": {"prepare_mode": "TEXT DEFAULT 'same_day'", "prepare_time": "TEXT DEFAULT '21:00'"},
}
# Ajustes heredados de la serie inicial que pasan a columnas de la serie y no a su contenido.
LEGACY_SERIES_KEYS = {
    "series_default_enabled", "series_default_publish_time", "series_default_prepare_minutes",
    "series_default_weekdays", "series_default_account_id", "series_default_visibility",
    "series_default_category", "series_default_kids", "series_default_last_run_date",
    "series_default_last_attempt_at", "series_default_status", "series_default_message",
}


def _migrate(con):
    for table, cols in COLUMNS.items():
        have = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
        for name, decl in cols.items():
            if name not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    if con.execute("SELECT 1 FROM series LIMIT 1").fetchone():
        return
    # La primera serie se crea con los valores por defecto (España, modo pausado).
    st = {r["key"]: r["value"] for r in con.execute("SELECT key,value FROM settings WHERE key LIKE 'series_default_%'")}
    g = lambda k: st.get(k, DEFAULTS.get(k, ""))  # noqa: E731
    content = {k[len("series_default_"):]: g(k) for k in DEFAULTS
               if k.startswith("series_default_") and k not in LEGACY_SERIES_KEYS}
    acc = g("series_default_account_id")
    options = {"yt_privacy": g("series_default_visibility"), "yt_category": g("series_default_category"),
               "yt_kids": g("series_default_kids") == "1"}
    now = time.time()
    con.execute(
        "INSERT INTO series(name, kind, enabled, country, language, timezone, publish_time, prepare_minutes, weekdays,"
        " account_ids, options, content, status, message, last_run_date, last_attempt_at, created_at, updated_at)"
        " VALUES(?, 'daily_electricity', ?, 'ES', 'es', 'Europe/Madrid', ?,?,?,?,?,?,?,?,?,?,?,?)",
        ("Serie diaria · España", int(g("series_default_enabled") == "1"), g("series_default_publish_time"),
         int(g("series_default_prepare_minutes") or 30), g("series_default_weekdays"),
         json.dumps([int(acc)] if acc else []), json.dumps(options), json.dumps(content, ensure_ascii=False),
         g("series_default_status"), g("series_default_message"), g("series_default_last_run_date"),
         float(g("series_default_last_attempt_at") or 0), now, now))
    con.execute("UPDATE settings SET value='0' WHERE key='series_default_enabled'")


def q(sql, args=()):
    with connect() as con:
        return [dict(r) for r in con.execute(sql, args).fetchall()]


def one(sql, args=()):
    rows = q(sql, args)
    return rows[0] if rows else None


def x(sql, args=()):
    """Ejecuta una escritura y devuelve lastrowid."""
    with connect() as con:
        return con.execute(sql, args).lastrowid


def update(table, row_id, **fields):
    if not fields:
        return
    if table in ("accounts", "targets", "series"):
        fields.setdefault("updated_at", time.time())
    cols = ", ".join(f"{k}=?" for k in fields)
    x(f"UPDATE {table} SET {cols} WHERE id=?", (*fields.values(), row_id))


def get_settings():
    return {r["key"]: r["value"] for r in q("SELECT key,value FROM settings")}


def setting(key):
    r = one("SELECT value FROM settings WHERE key=?", (key,))
    return r["value"] if r else DEFAULTS.get(key, "")


def set_settings(values: dict):
    with connect() as con:
        for k, v in values.items():
            if k in DEFAULTS:
                con.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (k, str(v)))


def log(level, msg, post_id=None, account_id=None):
    print(f"[{level}] {msg}", flush=True)  # va a journald
    x("INSERT INTO logs(ts,level,msg,post_id,account_id) VALUES(?,?,?,?,?)",
      (time.time(), level, msg, post_id, account_id))


def backup():
    """Copia consistente con la API de backup de SQLite; guarda las 14 últimas."""
    dest = BACKUP_DIR / time.strftime("autoshorts-%Y%m%d.db")
    dst = sqlite3.connect(dest)
    try:
        with connect() as src:
            src.backup(dst)
    finally:
        dst.close()
    os.chmod(dest, 0o600)
    for old in sorted(BACKUP_DIR.glob("autoshorts-*.db"))[:-14]:
        old.unlink()


def loads(s, default=None):
    try:
        return json.loads(s) if s else (default if default is not None else {})
    except ValueError:
        return default if default is not None else {}
