"""SQLite: un único fichero, sin servidor. Cada llamada abre su propia conexión
(seguro entre hilos) y el modo WAL permite leer mientras el worker escribe.
Los secretos OAuth y tokens se cifran en reposo mediante app.secrets (Fernet)."""
import json
import os
import re
import sqlite3
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from . import secrets as app_secrets

_UPDATABLE_TABLES = {"accounts", "posts", "targets", "series", "templates"}
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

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

-- Automatizaciones: cada serie genera un vídeo diario (país + idioma) y lo reparte entre sus cuentas.
CREATE TABLE IF NOT EXISTS series (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  kind TEXT DEFAULT 'daily_series',
  enabled INTEGER DEFAULT 0,
  country TEXT DEFAULT 'ES', language TEXT DEFAULT 'es', timezone TEXT DEFAULT 'Europe/Madrid',
  publish_time TEXT DEFAULT '09:00', prepare_minutes INTEGER DEFAULT 30, weekdays TEXT DEFAULT '0,1,2,3,4,5,6',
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
    "series_default_publish_time": "09:00",
    "series_default_prepare_minutes": "30",
    "series_default_weekdays": "0,1,2,3,4,5,6",
    "series_default_account_id": "",
    "series_default_visibility": "public",
    "series_default_category": "28",
    "series_default_kids": "0",
    "series_default_voice_reference": "",
    "series_default_voice_transcript": "",
    "series_default_hook_template": "{headline}",
    "series_default_minimum_template": "Resumen del {weekday} {date}.",
    "series_default_comparison_template": "{summary}",
    "series_default_product_template": "{detail}",
    "series_default_cta_template": "Más información en el enlace del perfil.",
    "series_default_title_template": "{topic} ({weekday} {date}) #Shorts",
    "series_default_description_template": "{topic} · {weekday} {date_long}\n\n{summary}\n\nMás información: {link}\n\n{source}\n{hashtags}",
    "series_default_hashtags": "#Shorts #Diario #Video",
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
    "series_default_message": "Activa la serie diaria y elige las cuentas destino y la programación.",
}


def _fchmod_if_supported(fd: int, mode: int) -> None:
    if hasattr(os, "fchmod"):
        os.fchmod(fd, mode)


def _chmod_if_exists(path: Path, mode: int) -> None:
    try:
        if path.exists() and not path.is_symlink():
            os.chmod(path, mode)
    except OSError:
        pass


def safe_child_path(base_dir: Path, raw_path: str | Path) -> Path | None:
    """Return resolved path if it is strictly inside ``base_dir`` (defends against traversal & symlinks)."""
    if not raw_path:
        return None
    try:
        base = Path(base_dir).resolve()
        candidate = Path(raw_path).resolve()
        if candidate == base or not candidate.is_relative_to(base):
            return None
        return candidate
    except (OSError, ValueError):
        return None


def secure_permissions() -> None:
    """Enforce strict local permissions on data dir (0700), DB/WAL/SHM/key/backups (0600)."""
    for d in (DATA_DIR, VIDEOS_DIR, BACKUP_DIR, DATA_DIR / "thumbs"):
        _chmod_if_exists(d, 0o700)
    for f in (
        DB_PATH,
        Path(f"{DB_PATH}-wal"),
        Path(f"{DB_PATH}-shm"),
        app_secrets.key_path(DATA_DIR),
    ):
        _chmod_if_exists(f, 0o600)
    if BACKUP_DIR.is_dir():
        for b in BACKUP_DIR.glob("autoshorts-*.db"):
            _chmod_if_exists(b, 0o600)


@contextmanager
def connect():
    """Conexión que hace commit (o rollback si hay error) y siempre se cierra."""
    if DB_PATH.is_symlink():
        raise RuntimeError(f"Database path {DB_PATH.name} must not be a symlink.")
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    # Prevent replaced/deleted token cells from remaining in SQLite free pages.
    con.execute("PRAGMA secure_delete=ON")
    con.execute("PRAGMA foreign_keys=ON")
    try:
        with con:
            yield con
    finally:
        con.close()


def init():
    for d in (DATA_DIR, VIDEOS_DIR, BACKUP_DIR):
        d.mkdir(parents=True, exist_ok=True)
    secure_permissions()
    app_secrets.ensure_key(DATA_DIR)
    if DB_PATH.is_symlink():
        raise RuntimeError(f"Database path {DB_PATH.name} must not be a symlink.")
    if not DB_PATH.exists():
        try:
            fd = os.open(DB_PATH, os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
            os.close(fd)
        except FileExistsError:
            pass
    with connect() as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript(SCHEMA)
        for k, v in DEFAULTS.items():
            con.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, v))
        _migrate(con)
        _encrypt_existing_secrets(con)
    secure_permissions()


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
    # Upgrade any legacy series kind from earlier versions to generic 'daily_series'.
    con.execute("UPDATE series SET kind='daily_series' WHERE kind IS NULL OR kind != 'daily_series'")
    if con.execute("SELECT 1 FROM series LIMIT 1").fetchone():
        return
    # Primera serie de ejemplo (pausada, lista para configurar con un generador externo).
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
        " VALUES(?, 'daily_series', ?, 'ES', 'es', 'Europe/Madrid', ?,?,?,?,?,?,?,?,?,?,?,?)",
        ("Serie diaria", int(g("series_default_enabled") == "1"), g("series_default_publish_time"),
         int(g("series_default_prepare_minutes") or 30), g("series_default_weekdays"),
         json.dumps([int(acc)] if acc else []), json.dumps(options), json.dumps(content, ensure_ascii=False),
         g("series_default_status"), g("series_default_message"), g("series_default_last_run_date"),
         float(g("series_default_last_attempt_at") or 0), now, now))
    con.execute("UPDATE settings SET value='0' WHERE key='series_default_enabled'")


def _encrypt_existing_secrets(con):
    """Encrypt legacy plaintext secrets/tokens and verify encrypted rows decrypt cleanly."""
    for key in app_secrets.SECRET_SETTING_KEYS:
        row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        if not row:
            continue
        val = row["value"]
        if not val:
            continue
        if app_secrets.is_encrypted(val):
            app_secrets.decrypt(val, DATA_DIR)  # fail fast if wrong key
        else:
            con.execute("UPDATE settings SET value=? WHERE key=?", (app_secrets.encrypt(val, DATA_DIR), key))

    rows = con.execute("SELECT id, access_token, refresh_token FROM accounts").fetchall()
    for row in rows:
        updates = {}
        for field in app_secrets.SECRET_ACCOUNT_FIELDS:
            val = row[field]
            if not val:
                continue
            if app_secrets.is_encrypted(val):
                app_secrets.decrypt(val, DATA_DIR)  # fail fast if wrong key
            else:
                updates[field] = app_secrets.encrypt(val, DATA_DIR)
        if updates:
            cols = ", ".join(f"{k}=?" for k in updates)
            con.execute(f"UPDATE accounts SET {cols} WHERE id=?", (*updates.values(), row["id"]))


def _decrypt_row(row_dict: dict) -> dict:
    for field in app_secrets.SECRET_ACCOUNT_FIELDS:
        if field in row_dict and row_dict[field]:
            row_dict[field] = app_secrets.decrypt(row_dict[field], DATA_DIR)
    if "value" in row_dict and row_dict.get("key") in app_secrets.SECRET_SETTING_KEYS and row_dict["value"]:
        row_dict["value"] = app_secrets.decrypt(row_dict["value"], DATA_DIR)
    return row_dict


def q(sql, args=()):
    with connect() as con:
        return [_decrypt_row(dict(r)) for r in con.execute(sql, args).fetchall()]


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
    if table not in _UPDATABLE_TABLES:
        raise ValueError(f"Unsupported table: {table}")
    for k in fields:
        if not _IDENT_RE.match(k):
            raise ValueError(f"Invalid column name: {k}")
    if table == "accounts":
        for field in app_secrets.SECRET_ACCOUNT_FIELDS:
            if field in fields and fields[field] not in (None, ""):
                fields[field] = app_secrets.encrypt(fields[field], DATA_DIR)
    if table in ("accounts", "targets", "series"):
        fields.setdefault("updated_at", time.time())
    cols = ", ".join(f"{k}=?" for k in fields)
    x(f"UPDATE {table} SET {cols} WHERE id=?", (*fields.values(), row_id))
    if table == "accounts":
        secure_permissions()


def get_settings():
    return {r["key"]: r["value"] for r in q("SELECT key,value FROM settings")}


def setting(key):
    r = one("SELECT key,value FROM settings WHERE key=?", (key,))
    return r["value"] if r else DEFAULTS.get(key, "")


def set_settings(values: dict):
    with connect() as con:
        for k, v in values.items():
            if k in DEFAULTS:
                val = str(v)
                if k in app_secrets.SECRET_SETTING_KEYS and val:
                    val = app_secrets.encrypt(val, DATA_DIR)
                con.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (k, val))
    secure_permissions()


def log(level, msg, post_id=None, account_id=None):
    safe_msg = app_secrets.redact(msg)
    print(f"[{level}] {safe_msg}", flush=True)  # va a journald
    x("INSERT INTO logs(ts,level,msg,post_id,account_id) VALUES(?,?,?,?,?)",
      (time.time(), level, safe_msg, post_id, account_id))


def backup():
    """Copia consistente con la API de backup de SQLite; guarda las 14 últimas (modo 0600, atómico)."""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(BACKUP_DIR, 0o700)
    dest = BACKUP_DIR / time.strftime("autoshorts-%Y%m%d.db")
    fd, tmp_name = tempfile.mkstemp(prefix=".autoshorts-backup-", suffix=".db", dir=str(BACKUP_DIR))
    try:
        _fchmod_if_supported(fd, 0o600)
        os.close(fd)
        dst = sqlite3.connect(tmp_name)
        try:
            with connect() as src:
                src.backup(dst)
        finally:
            dst.close()
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, dest)
        os.chmod(dest, 0o600)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    secure_permissions()
    for old in sorted(BACKUP_DIR.glob("autoshorts-*.db"))[:-14]:
        old.unlink(missing_ok=True)


def loads(s, default=None):
    try:
        return json.loads(s) if s else (default if default is not None else {})
    except ValueError:
        return default if default is not None else {}


def loads_dict(s) -> dict:
    raw = loads(s, {})
    return raw if isinstance(raw, dict) else {}
