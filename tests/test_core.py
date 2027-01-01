"""Offline unit and smoke tests: python -m unittest discover tests"""
import asyncio
import json
import os
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import unittest
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet

os.environ["AUTOSHORTS_DATA"] = tempfile.mkdtemp()
os.environ["AUTOSHORTS_APP_LINK"] = "https://play.google.com/store/apps/details?id=com.example.app"

import requests  # noqa: E402

from app import db, facebook, instagram, main, meta, secrets as app_secrets, series_config, series_scheduler, tiktok, worker  # noqa: E402
from app.common import AuthError, PermanentError  # noqa: E402


def _asgi_request_full(method, path, headers=None, body=b""):
    """Minimal dependency-free ASGI caller returning (status, headers_dict, body)."""
    route_path, _, query_str = path.partition("?")
    hdrs = {k.lower(): v for k, v in (headers or {}).items()}
    hdrs.setdefault("host", "127.0.0.1:8790")
    raw_headers = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in hdrs.items()]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": route_path,
        "raw_path": route_path.encode("ascii"),
        "query_string": query_str.encode("ascii"),
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8790),
    }
    sent = False
    status = 500
    resp_headers = {}
    chunks = []

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal status, resp_headers
        if message["type"] == "http.response.start":
            status = message["status"]
            resp_headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in message.get("headers", [])}
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    asyncio.run(main.app(scope, receive, send))
    return status, resp_headers, b"".join(chunks)


def _asgi_request(method, path, headers=None, body=b""):
    status, _, body_bytes = _asgi_request_full(method, path, headers=headers, body=body)
    return status, body_bytes


def make_post(platform="youtube"):
    now = time.time()
    acc = db.x("INSERT INTO accounts(platform, external_id, name, created_at) VALUES(?,?,?,?)",
               (platform, f"x{now}", "Test", now))
    path = db.VIDEOS_DIR / f"v{now}.mp4"
    path.write_bytes(b"0" * 1000)
    post = db.x("INSERT INTO posts(video_path, title, scheduled_at, created_at) VALUES(?,?,?,?)",
                (str(path), "T", now - 1, now))
    tid = db.x("INSERT INTO targets(post_id, account_id) VALUES(?,?)", (post, acc))
    return acc, tid


def _raw_db_bytes(db_path: Path) -> bytes:
    """Read SQLite main DB plus WAL file bytes to inspect raw persisted content."""
    data = db_path.read_bytes() if db_path.exists() else b""
    wal = Path(f"{db_path}-wal")
    if wal.exists():
        data += wal.read_bytes()
    return data


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


class Core(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db.init()

    def patch_upload(self, exc=None, result=("vid1", "https://youtube.com/shorts/vid1")):
        orig = worker.youtube.upload

        def fake(*a):
            if exc:
                raise exc
            return result
        worker.youtube.upload = fake
        self.addCleanup(setattr, worker.youtube, "upload", orig)

    def test_success(self):
        self.patch_upload()
        _, tid = make_post()
        worker.process(tid)
        t = db.one("SELECT * FROM targets WHERE id=?", (tid,))
        self.assertEqual((t["status"], t["remote_id"]), ("done", "vid1"))

    def test_transient_error_retries_with_backoff(self):
        self.patch_upload(RuntimeError("HTTP 500"))
        _, tid = make_post()
        worker.process(tid)
        t = db.one("SELECT * FROM targets WHERE id=?", (tid,))
        self.assertEqual(t["status"], "pending")
        self.assertGreater(t["next_try_at"], time.time() + 30)

    def test_offline_does_not_count_attempt(self):
        self.patch_upload(requests.ConnectionError("no net"))
        _, tid = make_post()
        worker.process(tid)
        t = db.one("SELECT * FROM targets WHERE id=?", (tid,))
        self.assertEqual((t["status"], t["attempts"]), ("pending", 0))

    def test_auth_error_marks_account_and_waits(self):
        self.patch_upload(AuthError("revoked"))
        acc, tid = make_post()
        worker.process(tid)
        self.assertEqual(db.one("SELECT status FROM accounts WHERE id=?", (acc,))["status"], "reauth")
        self.assertEqual(db.one("SELECT status FROM targets WHERE id=?", (tid,))["status"], "pending")

    def test_permanent_error(self):
        self.patch_upload(PermanentError("bad video"))
        _, tid = make_post()
        worker.process(tid)
        self.assertEqual(db.one("SELECT status FROM targets WHERE id=?", (tid,))["status"], "error")

    def test_tiktok_chunk_plan(self):
        mb = 1024 * 1024
        self.assertEqual(tiktok.chunk_plan(3 * mb), (3 * mb, 1))
        self.assertEqual(tiktok.chunk_plan(64 * mb), (64 * mb, 1))
        chunk, n = tiktok.chunk_plan(105 * mb)
        self.assertEqual((chunk, n), (10 * mb, 10))  # el último trozo lleva 15 MB
        self.assertLess(105 * mb - chunk * (n - 1), 128 * mb)

    def test_slots_skip_taken(self):
        db.set_settings({"slots": "10:00,20:00"})
        a, b = main.next_slots(2)
        self.assertLess(a, b)
        self.assertEqual(main.next_slots(1, exclude=[a]), [b])

    def test_parse_pasted_url(self):
        self.assertEqual(tiktok.parse_pasted_url("https://x.com/cb?code=ab%2Acd&state=s1"), ("ab*cd", "s1"))

    def test_migration_creates_generic_first_series(self):
        s = db.one("SELECT * FROM series WHERE id=1")
        self.assertEqual((s["country"], s["language"], s["kind"]), ("ES", "es", "daily_series"))
        db.init()  # repetible: no duplica la serie ni falla al añadir columnas
        self.assertEqual(db.one("SELECT COUNT(*) AS n FROM series")["n"], 1)

    def test_no_external_feed_helpers_in_series_scheduler(self):
        for name in ("ESIOS", "PRICES", "prefetch_prices", "_prefetch_due"):
            self.assertFalse(hasattr(series_scheduler, name), f"Unexpected attribute: {name}")
        src = Path(series_scheduler.__file__).read_text(encoding="utf-8").lower()
        self.assertNotIn("esios", src)
        self.assertNotIn("ree.es", src)
        self.assertNotIn("pvpc", src)

    def test_series_validation_is_generic(self):
        acc, _ = make_post("instagram")
        cur = series_scheduler.get(1)
        ok = series_config.validate_series({"enabled": 1, "account_ids": [acc]}, cur)
        self.assertEqual(ok["enabled"], 1)
        ok_fr = series_config.validate_series({"enabled": 1, "account_ids": [acc], "country": "FR", "language": "fr"}, cur)
        self.assertEqual((ok_fr["country"], ok_fr["language"], ok_fr["enabled"]), ("FR", "fr", 1))
        with self.assertRaises(ValueError):  # sin cuentas no se puede activar
            series_config.validate_series({"enabled": 1, "account_ids": []}, cur)
        with self.assertRaises(ValueError):  # variable desconocida
            series_config.validate_series({"content": {"title_template": "{nope}"}}, cur)

    def test_series_due_window(self):
        s = series_scheduler.get(1) | {"publish_time": "19:00", "prepare_minutes": 30, "weekdays": "0,1,2,3,4,5,6",
                                       "last_attempt_at": 0, "last_run_date": "", "timezone": "Pacific/Auckland"}
        nz = ZoneInfo("Pacific/Auckland")
        self.assertIsNone(series_scheduler.due(s, datetime(2026, 11, 10, 18, 0, tzinfo=nz)))
        day, at = series_scheduler.due(s, datetime(2026, 11, 10, 18, 40, tzinfo=nz))
        self.assertEqual((str(day), at.hour, at.tzinfo.key), ("2026-11-10", 19, "Pacific/Auckland"))
        catch_up = datetime(2026, 11, 10, 21, 0, tzinfo=nz)
        day, at = series_scheduler.due(s, catch_up)
        self.assertEqual(str(day), "2026-11-10")
        self.assertGreater(at, catch_up)
        late = datetime(2026, 11, 10, 23, 30, tzinfo=nz)
        self.assertIsNone(series_scheduler.due(s | {"updated_at": late.timestamp()}, late))
        self.assertEqual(series_scheduler.get(1)["status"], "paused")

    def test_series_eve_mode_accepts_any_valid_time(self):
        mad = ZoneInfo("Europe/Madrid")
        s = series_scheduler.get(1) | {"publish_time": "08:00", "prepare_mode": "eve", "prepare_time": "21:00",
                                       "weekdays": "0,1,2,3,4,5,6", "last_attempt_at": 0, "timezone": "Europe/Madrid"}
        self.assertIsNone(series_scheduler.due(s, datetime(2026, 11, 10, 20, 0, tzinfo=mad)))
        day, at = series_scheduler.due(s, datetime(2026, 11, 10, 21, 5, tzinfo=mad))
        self.assertEqual((str(day), at.hour), ("2026-11-11", 8))
        day, at = series_scheduler.due(s, datetime(2026, 11, 11, 6, 0, tzinfo=mad))
        self.assertEqual((str(day), at.hour), ("2026-11-11", 8))
        early = series_config.validate_series({"prepare_mode": "eve", "prepare_time": "19:00"}, series_scheduler.get(1))
        self.assertEqual((early["prepare_mode"], early["prepare_time"]), ("eve", "19:00"))

    def test_read_sheet(self):
        path = db.DATA_DIR / "sheet.txt"
        path.write_text("TÍTULO\nT1\n\nDESCRIPCIÓN\nL1\n\nL2\n\nSOCIAL\nS1 #x\n", encoding="utf-8")
        self.assertEqual(series_scheduler.read_sheet(path), {"TÍTULO": "T1", "DESCRIPCIÓN": "L1\n\nL2", "SOCIAL": "S1 #x"})

    def test_links_per_platform(self):
        s = series_scheduler.get(1)
        yt = series_scheduler.with_link("Get app: {link}", s, "youtube")
        self.assertEqual(yt, "Get app: https://play.google.com/store/apps/details?id=com.example.app")
        self.assertIn("utm_source%3Dfacebook", series_scheduler.with_link("{link}", s, "facebook"))
        self.assertEqual(series_scheduler.with_link("Get app {link}", s, "tiktok"), "Get app Enlace en el perfil")

    def test_missing_generator_gives_actionable_error(self):
        s = series_scheduler.get(1)
        orig = series_scheduler.GENERATOR
        series_scheduler.GENERATOR = None
        self.addCleanup(setattr, series_scheduler, "GENERATOR", orig)
        with self.assertRaises(RuntimeError) as ctx:
            series_scheduler._generate(date(2026, 11, 10), s, threading.Event(), "09:00")
        self.assertIn("AUTOSHORTS_GENERATOR_SCRIPT", str(ctx.exception))
        st, raw = _asgi_request("POST", "/api/series/1/run?queue=false", headers={"x-autoshorts": "1"})
        self.assertEqual(st, 400)
        self.assertIn("AUTOSHORTS_GENERATOR_SCRIPT", json.loads(raw)["detail"])

    def test_secrets_encrypted_at_rest_and_masked_in_api(self):
        yt_sec = "yt-super-secret-value-998877"
        tt_sec = "tt-super-secret-value-665544"
        meta_sec = "meta-super-secret-value-332211"
        acc_tok = "oauth-access-token-sample-112233"
        ref_tok = "oauth-refresh-token-sample-445566"

        db.set_settings({
            "youtube_client_secret": yt_sec,
            "tiktok_client_secret": tt_sec,
            "meta_app_secret": meta_sec,
        })
        acc_id = db.x(
            "INSERT INTO accounts(platform, external_id, name, created_at) VALUES('youtube', ?, 'Enc Test', ?)",
            (f"enc-{time.time()}", time.time()),
        )
        db.update("accounts", acc_id, access_token=acc_tok, refresh_token=ref_tok)

        # Transparent decryption via db helpers
        self.assertEqual(db.setting("youtube_client_secret"), yt_sec)
        self.assertEqual(db.get_settings()["tiktok_client_secret"], tt_sec)
        self.assertEqual(db.setting("meta_app_secret"), meta_sec)
        acc = db.one("SELECT access_token, refresh_token FROM accounts WHERE id=?", (acc_id,))
        self.assertEqual((acc["access_token"], acc["refresh_token"]), (acc_tok, ref_tok))

        # Raw SQLite columns carry enc:v1: prefix
        con = sqlite3.connect(db.DB_PATH)
        try:
            stored_yt = con.execute("SELECT value FROM settings WHERE key='youtube_client_secret'").fetchone()[0]
            stored_tok = con.execute("SELECT access_token, refresh_token FROM accounts WHERE id=?", (acc_id,)).fetchone()
        finally:
            con.close()
        self.assertTrue(stored_yt.startswith(app_secrets.ENC_PREFIX))
        self.assertTrue(stored_tok[0].startswith(app_secrets.ENC_PREFIX))
        self.assertTrue(stored_tok[1].startswith(app_secrets.ENC_PREFIX))

        # Raw DB bytes (including WAL) contain NO plaintext secrets/tokens
        db.x("PRAGMA wal_checkpoint(TRUNCATE)")
        raw = _raw_db_bytes(db.DB_PATH)
        for plain in (yt_sec, tt_sec, meta_sec, acc_tok, ref_tok):
            self.assertNotIn(plain.encode("utf-8"), raw)

        # /api/state masks all secrets and omits account tokens
        st, body = _asgi_request("GET", "/api/state")
        self.assertEqual(st, 200)
        text = body.decode("utf-8")
        for plain in (yt_sec, tt_sec, meta_sec, acc_tok, ref_tok):
            self.assertNotIn(plain, text)
        parsed = json.loads(text)
        self.assertEqual(parsed["settings"]["youtube_client_secret"], "••••••••")
        self.assertTrue(parsed["secrets"]["enabled"])

        # Masked placeholder sent back to /api/settings preserves existing secret
        st, _ = _asgi_request(
            "POST",
            "/api/settings",
            headers={"content-type": "application/json", "x-autoshorts": "1"},
            body=json.dumps({"youtube_client_secret": "••••••••"}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        self.assertEqual(db.setting("youtube_client_secret"), yt_sec)

    def test_file_permissions_are_strict(self):
        db.backup()
        self.assertEqual(_mode(db.DATA_DIR), 0o700)
        self.assertEqual(_mode(db.DB_PATH), 0o600)
        key_file = app_secrets.key_path(db.DATA_DIR)
        if key_file.exists():
            self.assertEqual(_mode(key_file), 0o600)
        backups = list(db.BACKUP_DIR.glob("autoshorts-*.db"))
        self.assertTrue(backups)
        for b in backups:
            self.assertEqual(_mode(b), 0o600)

    def test_legacy_plaintext_migration_and_wrong_key_error(self):
        tmp_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp_dir, ignore_errors=True)
        legacy_db = tmp_dir / "autoshorts.db"
        plain_secret = "legacy-yt-secret-xyz123"
        plain_token = "legacy-access-tok-abc456"
        plain_refresh = "legacy-refresh-tok-def789"

        con = sqlite3.connect(legacy_db)
        try:
            con.executescript(db.SCHEMA)
            con.execute("INSERT INTO settings(key,value) VALUES('youtube_client_secret',?)", (plain_secret,))
            con.execute(
                "INSERT INTO accounts(platform, external_id, name, access_token, refresh_token, created_at)"
                " VALUES('youtube','leg1','Legacy',?,?,?)",
                (plain_token, plain_refresh, time.time()),
            )
            con.execute(
                "INSERT INTO series(name, kind, enabled, country, language, timezone, publish_time,"
                " prepare_minutes, weekdays, account_ids, options, content, status, message, created_at, updated_at)"
                " VALUES('Old','daily_electricity',0,'ES','es','Europe/Madrid','08:00',30,'0,1,2,3,4,5,6','[]','{}','{}','paused','',0,0)"
            )
            con.commit()
        finally:
            con.close()

        orig_paths = (db.DATA_DIR, db.VIDEOS_DIR, db.BACKUP_DIR, db.DB_PATH)
        orig_env = os.environ.get("AUTOSHORTS_MASTER_KEY")
        master_key = Fernet.generate_key().decode("ascii")
        try:
            db.DATA_DIR = tmp_dir
            db.VIDEOS_DIR = tmp_dir / "videos"
            db.BACKUP_DIR = tmp_dir / "backups"
            db.DB_PATH = legacy_db
            os.environ["AUTOSHORTS_MASTER_KEY"] = master_key
            db.init()

            # Legacy kind upgraded and plaintext encrypted
            self.assertEqual(db.one("SELECT kind FROM series LIMIT 1")["kind"], "daily_series")
            self.assertEqual(db.setting("youtube_client_secret"), plain_secret)
            acc = db.one("SELECT access_token, refresh_token FROM accounts LIMIT 1")
            self.assertEqual((acc["access_token"], acc["refresh_token"]), (plain_token, plain_refresh))

            con = sqlite3.connect(legacy_db)
            try:
                con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                enc_val = con.execute("SELECT value FROM settings WHERE key='youtube_client_secret'").fetchone()[0]
            finally:
                con.close()
            self.assertTrue(enc_val.startswith(app_secrets.ENC_PREFIX))
            raw_files = {
                "database": legacy_db.read_bytes(),
                "wal": Path(f"{legacy_db}-wal").read_bytes() if Path(f"{legacy_db}-wal").exists() else b"",
            }
            for plain in (plain_secret, plain_token, plain_refresh):
                leaked_in = [name for name, data in raw_files.items() if plain.encode("utf-8") in data]
                self.assertFalse(leaked_in, f"legacy plaintext remains in SQLite storage: {leaked_in}")

            # Wrong master key fails cleanly without leaking key or plaintext
            wrong_key = "wrong-passphrase-never-leak-me"
            os.environ["AUTOSHORTS_MASTER_KEY"] = wrong_key
            with self.assertRaises(app_secrets.SecretError) as ctx:
                db.init()
            err_msg = str(ctx.exception)
            self.assertNotIn(wrong_key, err_msg)
            self.assertNotIn(master_key, err_msg)
            self.assertNotIn(plain_secret, err_msg)
        finally:
            db.DATA_DIR, db.VIDEOS_DIR, db.BACKUP_DIR, db.DB_PATH = orig_paths
            if orig_env is None:
                os.environ.pop("AUTOSHORTS_MASTER_KEY", None)
            else:
                os.environ["AUTOSHORTS_MASTER_KEY"] = orig_env

    def test_log_redaction(self):
        leaked = "Failed call access_token=tok_secret_123 Bearer abcdef.ghij client_secret=cs_987 enc:v1:AAAA"
        db.log("warn", leaked)
        row = db.one("SELECT msg FROM logs ORDER BY id DESC LIMIT 1")
        for secret in ("tok_secret_123", "abcdef.ghij", "cs_987", "enc:v1:AAAA"):
            self.assertNotIn(secret, row["msg"])
        self.assertIn("[REDACTED]", row["msg"])

    def test_health_and_security_middleware(self):
        status, raw = _asgi_request("GET", "/api/health")
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertTrue(body["ok"])
        self.assertTrue(body["db_ok"])
        self.assertTrue(body["secrets_encrypted"])
        self.assertIn(body["secrets_key_source"], ("env", "file"))
        self.assertIn("ffmpeg_available", body)
        self.assertIn("generator_configured", body)

        bad_host, _ = _asgi_request("GET", "/api/health", headers={"host": "evil.example"})
        self.assertEqual(bad_host, 403)

        no_csrf, _ = _asgi_request("POST", "/api/settings", headers={"content-type": "application/json"}, body=b"{}")
        self.assertEqual(no_csrf, 403)

        ok_csrf, _ = _asgi_request(
            "POST",
            "/api/settings",
            headers={"content-type": "application/json", "x-autoshorts": "1"},
            body=json.dumps({"slots": "12:00,19:00"}).encode("utf-8"),
        )
        self.assertEqual(ok_csrf, 200)

        # Static UI served cleanly
        html_st, html_raw = _asgi_request("GET", "/")
        self.assertEqual(html_st, 200)
        self.assertIn(b"AutoShorts", html_raw)

        refs_status, refs_raw = _asgi_request("GET", "/api/series/references")
        self.assertEqual(refs_status, 200)
        self.assertIn("voices", json.loads(refs_raw))

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed on host")
    def test_thumbnail_moments_and_frame(self):
        import subprocess
        from app import thumbs
        self.assertAlmostEqual(thumbs.resolve("end", 15), 14.85)
        self.assertEqual(thumbs.resolve("start", 15), 0.0)
        self.assertEqual(thumbs.resolve("99", 15), 14.95)
        video = db.DATA_DIR / "thumb-test.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=10:duration=2",
                        "-pix_fmt", "yuv420p", str(video)], check=True)
        jpg = thumbs.frame(video, "end", 2, width=160)
        self.assertTrue(jpg.is_file() and jpg.stat().st_size < 2_000_000)
        self.assertEqual(thumbs.frame(video, "end", 2, width=160), jpg)

    def test_youtube_scheduled_and_horizontal_metadata(self):
        from app import youtube
        sent = {}

        class Resp:
            status_code, headers, text = 200, {"Location": "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=x"}, ""

            def json(self):
                return {"id": "v1"}

        class S:
            def post(self, url, **kw):
                sent["meta"] = kw.get("json")
                return Resp()

            def put(self, url, **kw):
                return Resp()
        orig_s, orig_tok = youtube.session, youtube.access_token
        youtube.session, youtube.access_token = (lambda: S()), (lambda acc: "t")
        self.addCleanup(setattr, youtube, "session", orig_s)
        self.addCleanup(setattr, youtube, "access_token", orig_tok)
        path = db.VIDEOS_DIR / "h.mp4"
        path.write_bytes(b"0" * 10)
        at = time.time() + 86400
        post = {"video_path": str(path), "title": "Anuncio", "original_name": "h.mp4", "description": "", "tags": "",
                "width": 2560, "height": 1440, "options": json.dumps({"yt_publish_at": at, "yt_privacy": "public"})}
        youtube.upload({"id": 0}, post, {"id": 0, "resume": None}, lambda f: None)
        st, sn = sent["meta"]["status"], sent["meta"]["snippet"]
        self.assertEqual(st["privacyStatus"], "private")
        self.assertTrue(st["publishAt"].endswith("Z"))
        self.assertNotIn("#Shorts", sn["title"])

    def test_youtube_edit_needs_scope(self):
        from app import youtube
        with self.assertRaises(PermanentError):
            youtube.update_video({"scopes": youtube.SCOPES.replace(youtube.EDIT_SCOPE, "")}, "x", privacy="public")
        self.assertIn(youtube.EDIT_SCOPE, youtube.SCOPES)

    def test_youtube_tags_fit_limit(self):
        from app import youtube
        tags = youtube._fit_tags(["resumen diario hoy"] * 2 + [f"etiqueta{i}" for i in range(80)])
        self.assertEqual(tags[0], "resumen diario hoy")
        self.assertLessEqual(sum(len(t) + (2 if " " in t else 0) for t in tags) + len(tags) - 1, 500)

    def test_meta_caption_drops_shorts_tag(self):
        post = {"title": "Resumen hoy #Shorts", "description": "", "tags": "video, diario", "tiktok_caption": "",
                "instagram_caption": ""}
        self.assertEqual(meta.caption(post, "instagram"), "Resumen hoy\n\n#video #diario")
        self.assertEqual(meta.caption(post | {"facebook_caption": "Hola"}, "facebook"), "Hola")

    def test_instagram_goes_to_processing_then_done(self):
        acc, tid = make_post("instagram")
        orig_up, orig_st = instagram.upload, instagram.status
        instagram.upload = lambda *a: "c1"
        instagram.status = lambda a, rid: (True, "https://instagram.com/reel/x", None)
        self.addCleanup(setattr, instagram, "upload", orig_up)
        self.addCleanup(setattr, instagram, "status", orig_st)
        worker.process(tid)
        self.assertEqual(db.one("SELECT status, remote_id FROM targets WHERE id=?", (tid,))["status"], "processing")
        worker.poll(tid)
        t = db.one("SELECT * FROM targets WHERE id=?", (tid,))
        self.assertEqual((t["status"], t["url"]), ("done", "https://instagram.com/reel/x"))

    def test_meta_error_classification(self):
        class R:
            def __init__(self, code, status=400):
                self.status_code, self._code = status, code
                self.text = ""

            def json(self):
                return {"error": {"message": "m", "code": self._code}}
        with self.assertRaises(AuthError):
            meta.check(R(190), "x")
        with self.assertRaises(RuntimeError):
            meta.check(R(4), "x")
        with self.assertRaises(PermanentError):
            meta.check(R(100), "x")

    def test_facebook_rejects_long_video(self):
        acc, tid = make_post("facebook")
        t, post, a = worker._load(tid)
        with self.assertRaises(PermanentError):
            facebook.upload(a, post | {"duration": 120}, t, lambda f: None)

    def test_security_headers_and_host_hardening(self):
        st, hdrs, _ = _asgi_request_full("GET", "/api/health")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdrs.get("x-frame-options"), "DENY")
        self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")
        csp = hdrs.get("content-security-policy", "")
        self.assertIn("script-src 'self'", csp)
        self.assertNotIn("script-src 'self' 'unsafe-inline'", csp)
        self.assertIn("frame-ancestors 'none'", csp)

        for bad_host in (
            "localhost.evil.com",
            "localhost:8790@evil.com",
            "evil.com#localhost",
            "127.0.0.1/evil",
            "evil.example:8790",
        ):
            bad_st, _, _ = _asgi_request_full("GET", "/api/health", headers={"host": bad_host})
            self.assertEqual(bad_st, 403, f"Host should be rejected: {bad_host}")

        # No wildcard CORS headers
        self.assertNotIn("access-control-allow-origin", hdrs)

    def test_no_inline_scripts_or_handlers_in_frontend(self):
        html = (Path(main.STATIC) / "index.html").read_text(encoding="utf-8")
        js = (Path(main.STATIC) / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("onclick=", html)
        self.assertNotIn("onclick=", js)
        self.assertNotIn("<script>try", html)
        self.assertTrue((Path(main.STATIC) / "theme.js").is_file())

    def test_path_traversal_rejected_on_video_frame_and_delete(self):
        outside = db.DATA_DIR / "outside-secret.txt"
        outside.write_text("do-not-leak-or-delete", encoding="utf-8")
        self.assertIsNone(db.safe_child_path(db.VIDEOS_DIR, outside))
        self.assertIsNone(db.safe_child_path(db.VIDEOS_DIR, db.VIDEOS_DIR / ".." / "outside-secret.txt"))
        self.assertIsNone(db.safe_child_path(db.VIDEOS_DIR, db.VIDEOS_DIR))

        post_id = db.x(
            "INSERT INTO posts(video_path, title, scheduled_at, created_at) VALUES(?,?,?,?)",
            (str(outside), "Traversal Test", time.time(), time.time()),
        )
        vid_st, _ = _asgi_request("GET", f"/video/{post_id}")
        self.assertEqual(vid_st, 404)
        frame_st, _ = _asgi_request("GET", f"/api/posts/{post_id}/frame?at=start")
        self.assertEqual(frame_st, 404)
        del_st, _ = _asgi_request("DELETE", f"/api/posts/{post_id}", headers={"x-autoshorts": "1"})
        self.assertEqual(del_st, 200)
        self.assertTrue(outside.is_file())

    def test_oauth_state_single_use_ttl_and_spoofed_error(self):
        state = main._issue_oauth_state("youtube")
        # Wrong platform consumes state and fails
        err_wrong = main._finish_oauth("tiktok", "c", state)
        self.assertIn("caducado o no válido", err_wrong)
        # Reusing same state fails
        err_reuse = main._finish_oauth("youtube", "c", state)
        self.assertIn("caducado o no válido", err_reuse)

        # Valid single-use state works once for error report, then cannot be replayed
        state2 = main._issue_oauth_state("youtube")
        err_denied = main._finish_oauth("youtube", "", state2, error="access_denied")
        self.assertIn("access_denied", err_denied)
        self.assertIn("caducado o no válido", main._finish_oauth("youtube", "", state2, error="access_denied"))

        # Spoofed error without valid state is rejected
        self.assertIn("caducado o no válido", main._finish_oauth("youtube", "", "forged", error="spoofed"))

        # Expired state is rejected
        old_state = "expired-test-token"
        with main._oauth_lock:
            main._oauth_states[old_state] = ("youtube", time.time() - main.OAUTH_STATE_TTL - 10)
        self.assertIn("caducado o no válido", main._finish_oauth("youtube", "c", old_state))

    def test_extended_log_redaction_and_key_symlink_defense(self):
        raw = (
            'err access_token=tok1 refresh_token%3Drtok2 fb_exchange_token=fb3 '
            '{\\"access_token\\":\\"jtok4\\"} Authorization: OAuth otok5 Bearer btok6 enc:v1:ZZZZ'
        )
        red = app_secrets.redact(raw)
        for leak in ("tok1", "rtok2", "fb3", "jtok4", "otok5", "btok6", "enc:v1:ZZZZ"):
            self.assertNotIn(leak, red)

        # Symlink key file is rejected
        sym_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, sym_dir, ignore_errors=True)
        real_key = sym_dir / "real.key"
        real_key.write_bytes(Fernet.generate_key() + b"\n")
        (sym_dir / app_secrets.KEY_FILENAME).symlink_to(real_key)
        orig_env = os.environ.pop("AUTOSHORTS_MASTER_KEY", None)
        try:
            with self.assertRaises(app_secrets.SecretError):
                app_secrets.load_key(sym_dir, create=True)
        finally:
            if orig_env is not None:
                os.environ["AUTOSHORTS_MASTER_KEY"] = orig_env

    def test_settings_validation_and_meta_version_guard(self):
        bad_ver, _ = _asgi_request(
            "POST",
            "/api/settings",
            headers={"content-type": "application/json", "x-autoshorts": "1"},
            body=json.dumps({"meta_graph_version": "v26.0/../../evil"}).encode("utf-8"),
        )
        self.assertEqual(bad_ver, 400)

        bad_url, _ = _asgi_request(
            "POST",
            "/api/settings",
            headers={"content-type": "application/json", "x-autoshorts": "1"},
            body=json.dumps({"app_link": "javascript:alert(1)"}).encode("utf-8"),
        )
        self.assertEqual(bad_url, 400)

        # Even if DB held a bad meta_graph_version, meta.version() falls back safely
        orig_ver = db.setting("meta_graph_version")
        db.set_settings({"meta_graph_version": "../../bad"})
        try:
            self.assertEqual(meta.version(), "v26.0")
        finally:
            db.set_settings({"meta_graph_version": orig_ver})

    def test_thumbs_rejects_non_finite_and_upload_safety(self):
        from app import thumbs
        for bad_at in ("nan", "inf", "-inf"):
            with self.assertRaises(ValueError):
                thumbs.resolve(bad_at, 10)
            with self.assertRaises(ValueError):
                thumbs.resolve(bad_at, 0)

        # Non-HTTPS upload URLs rejected before sending Authorization header
        with self.assertRaises(PermanentError):
            meta.rupload("http://evil.example/upload", "tok", str(db.DB_PATH), 0, lambda f: None, "test")

    def test_upload_validation_and_size_limit(self):
        orig_limit = main.MAX_UPLOAD_BYTES
        main.MAX_UPLOAD_BYTES = 32
        self.addCleanup(setattr, main, "MAX_UPLOAD_BYTES", orig_limit)

        acc_id = db.x("INSERT INTO accounts(platform, external_id, name, created_at) VALUES('youtube', ?, 'Up', ?)",
                      (f"up-{time.time()}", time.time()))
        boundary = "----autoshorts-test"

        def multipart(filename, content, account_ids):
            parts = [
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"account_ids\"\r\n\r\n{account_ids}\r\n".encode(),
                (
                    f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\n"
                    f"Content-Type: video/mp4\r\n\r\n"
                ).encode() + content + f"\r\n--{boundary}--\r\n".encode(),
            ]
            return b"".join(parts)

        hdrs = {"content-type": f"multipart/form-data; boundary={boundary}", "x-autoshorts": "1"}
        before_files = set(db.VIDEOS_DIR.iterdir()) if db.VIDEOS_DIR.exists() else set()

        st_ext, _ = _asgi_request("POST", "/api/posts", headers=hdrs, body=multipart("evil.php", b"x", str(acc_id)))
        self.assertEqual(st_ext, 400)

        st_acc, _ = _asgi_request("POST", "/api/posts", headers=hdrs, body=multipart("ok.mp4", b"x", "abc"))
        self.assertEqual(st_acc, 400)

        st_big, _ = _asgi_request("POST", "/api/posts", headers=hdrs, body=multipart("../../big.mp4", b"0" * 64, str(acc_id)))
        self.assertEqual(st_big, 413)

        after_files = set(db.VIDEOS_DIR.iterdir()) if db.VIDEOS_DIR.exists() else set()
        self.assertEqual(before_files, after_files)

    def test_netfix_encodes_host_and_validates_ips(self):
        import io
        from app import netfix
        seen_urls = []

        class FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=8, context=None):
            seen_urls.append(req.full_url)
            if "type=A" in req.full_url and "type=AAAA" not in req.full_url:
                payload = {
                    "Answer": [
                        {"type": 1, "data": "93.184.216.34"},
                        {"type": 1, "data": "not-an-ip;rm -rf /"},
                    ]
                }
            else:
                payload = {"Answer": []}
            return FakeResp(json.dumps(payload).encode("utf-8"))

        orig = netfix.urllib.request.urlopen
        netfix.urllib.request.urlopen = fake_urlopen
        self.addCleanup(setattr, netfix.urllib.request, "urlopen", orig)
        ips = netfix._doh("example.com&inject=1")
        self.assertEqual(ips, ["93.184.216.34"])
        self.assertIn("example.com%26inject%3D1", seen_urls[0])

    def test_round1_generator_env_scrub_and_redaction(self):
        s = series_scheduler.get(1)
        tmp_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp_dir, ignore_errors=True)
        fake_gen = tmp_dir / "gen.py"
        fake_gen.write_text(
            "import os, sys\n"
            "print('HAS_KEY=' + str('AUTOSHORTS_MASTER_KEY' in os.environ))\n"
            "print('access_token=gen_secret_tok_999')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        orig_gen = series_scheduler.GENERATOR
        orig_py = series_scheduler.PYTHON
        orig_env = os.environ.get("AUTOSHORTS_MASTER_KEY")
        series_scheduler.GENERATOR = fake_gen
        series_scheduler.PYTHON = Path(os.sys.executable)
        os.environ["AUTOSHORTS_MASTER_KEY"] = "must-not-leak-to-generator"
        self.addCleanup(setattr, series_scheduler, "GENERATOR", orig_gen)
        self.addCleanup(setattr, series_scheduler, "PYTHON", orig_py)
        try:
            with self.assertRaises(RuntimeError) as ctx:
                series_scheduler._generate(date(2026, 11, 10), s, threading.Event(), "09:00")
            self.assertIn("HAS_KEY=False", str(ctx.exception))
            series_scheduler._status(1, "error", str(ctx.exception))
            msg = db.one("SELECT message FROM series WHERE id=1")["message"]
            self.assertNotIn("gen_secret_tok_999", msg)
            self.assertIn("[REDACTED]", msg)
        finally:
            if orig_env is None:
                os.environ.pop("AUTOSHORTS_MASTER_KEY", None)
            else:
                os.environ["AUTOSHORTS_MASTER_KEY"] = orig_env
            series_scheduler._status(1, "paused", "")

    def test_round1_tiktok_private_fallback_and_cover_ms(self):
        acc, tid = make_post("tiktok")
        _, post, a = worker._load(tid)
        sent = {}

        def fake_ci(token):
            return {"privacy_level_options": ["SELF_ONLY"], "max_video_post_duration_sec": 60}

        def fake_post(token, path, payload, what):
            sent["info"] = payload["post_info"]
            return {"upload_url": "https://upload.tiktok.example/x", "publish_id": "pub1"}

        class PutResp:
            status_code, text = 200, ""

        class S:
            def put(self, *a, **kw):
                return PutResp()

        orig_tok, orig_ci, orig_post, orig_s = tiktok.access_token, tiktok.creator_info, tiktok._post, tiktok.session
        tiktok.access_token = lambda ac: "tok"
        tiktok.creator_info = fake_ci
        tiktok._post = fake_post
        tiktok.session = lambda: S()
        self.addCleanup(setattr, tiktok, "access_token", orig_tok)
        self.addCleanup(setattr, tiktok, "creator_info", orig_ci)
        self.addCleanup(setattr, tiktok, "_post", orig_post)
        self.addCleanup(setattr, tiktok, "session", orig_s)

        db.set_settings({"tiktok_private_fallback": "1"})
        post_opts = json.dumps({"tt_mode": "direct", "tt_privacy": "PUBLIC_TO_EVERYONE", "tt_cover_ms": "bad"})
        pid = tiktok.upload(a, post | {"options": post_opts, "duration": 10}, {"id": tid}, lambda f: None)
        self.assertEqual(pid, "pub1")
        self.assertEqual(sent["info"]["privacy_level"], "SELF_ONLY")
        self.assertEqual(sent["info"]["video_cover_timestamp_ms"], 1000)

        db.set_settings({"tiktok_private_fallback": "0"})
        with self.assertRaises(PermanentError):
            tiktok.upload(a, post | {"options": post_opts, "duration": 10}, {"id": tid}, lambda f: None)
        db.set_settings({"tiktok_private_fallback": "1"})

    def test_round1_youtube_404_resumable_retries_from_zero(self):
        from app import youtube
        acc, tid = make_post("youtube")
        t, post, a = worker._load(tid)

        class Resp:
            def __init__(self, code, headers=None):
                self.status_code, self.text, self.headers = code, "not found" if code == 404 else "", headers or {}

            def json(self):
                return {}

        class S:
            def post(self, url, **kw):
                return Resp(200, {"Location": "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=session"})

            def put(self, url, **kw):
                return Resp(404)

        orig_s, orig_tok = youtube.session, youtube.access_token
        youtube.session, youtube.access_token = (lambda: S()), (lambda ac: "tok")
        self.addCleanup(setattr, youtube, "session", orig_s)
        self.addCleanup(setattr, youtube, "access_token", orig_tok)

        with self.assertRaises(RuntimeError) as ctx:
            youtube.upload(a, post, t, lambda f: None)
        self.assertIn("404", str(ctx.exception))
        self.assertIsNone(db.one("SELECT resume FROM targets WHERE id=?", (tid,))["resume"])

    def test_round1_redaction_basic_code_and_prose_safe(self):
        raw = "Authorization: Basic dXNlcjpwYXNz cb?code=oauth_code_123&state=ok status code: 400 error code 190"
        red = app_secrets.redact(raw)
        self.assertNotIn("dXNlcjpwYXNz", red)
        self.assertNotIn("oauth_code_123", red)
        self.assertIn("status code: 400", red)
        self.assertIn("error code 190", red)

    def test_round1_series_time_normalization_and_description_limit(self):
        cur = series_scheduler.get(1)
        clean = series_config.validate_series({"publish_time": "9:5", "prepare_time": "8:7"}, cur)
        self.assertEqual((clean["publish_time"], clean["prepare_time"]), ("09:05", "08:07"))

        long_desc = "a" * 3000
        ok = series_config.validate_series({"content": {"description_template": long_desc}}, cur)
        self.assertIn(long_desc, ok["content"])
        with self.assertRaises(ValueError):
            series_config.validate_series({"content": {"description_template": "a" * 4801}}, cur)
        with self.assertRaises(ValueError):
            series_config.validate_series({"content": {"social_template": "a" * 2201}}, cur)

    def test_round1_meta_uses_headers_and_post_token(self):
        captured = {}

        class FakeResp:
            status_code, text = 200, "{}"

            def json(self):
                return {"ok": True}

        class S:
            def get(self, url, **kw):
                captured["get"] = (url, kw)
                return FakeResp()

            def post(self, url, **kw):
                captured["post"] = (url, kw)
                return FakeResp()

        orig_s = meta.session
        meta.session = lambda: S()
        self.addCleanup(setattr, meta, "session", orig_s)

        meta.get("/me", "tok_hdr_123", "test get", fields="id")
        self.assertNotIn("access_token", captured["get"][1].get("params", {}))
        self.assertEqual(captured["get"][1]["headers"]["Authorization"], "Bearer tok_hdr_123")

        meta._token({"code": "c1", "redirect_uri": "http://localhost/cb"}, "test token")
        self.assertIn("/oauth/access_token", captured["post"][0])
        self.assertEqual(captured["post"][1]["data"]["code"], "c1")

    def test_round1_non_ascii_oauth_state_and_cross_site_connect(self):
        main._issue_oauth_state("youtube")
        self.assertFalse(main._consume_oauth_state("youtube", "estado-ñ-🚀"))

        st, _ = _asgi_request("GET", "/connect/youtube", headers={"sec-fetch-site": "cross-site"})
        self.assertEqual(st, 403)

    def test_round1_retry_target_guard_and_worker_atomic_claim(self):
        _, tid = make_post()
        # pending target cannot be retried
        st, _ = _asgi_request("POST", f"/api/targets/{tid}/retry", headers={"x-autoshorts": "1"})
        self.assertEqual(st, 409)
        # missing target -> 404
        st404, _ = _asgi_request("POST", "/api/targets/999999/retry", headers={"x-autoshorts": "1"})
        self.assertEqual(st404, 404)
        # error target can be retried
        db.update("targets", tid, status="error")
        st_ok, _ = _asgi_request("POST", f"/api/targets/{tid}/retry", headers={"x-autoshorts": "1"})
        self.assertEqual(st_ok, 200)
        self.assertEqual(db.one("SELECT status FROM targets WHERE id=?", (tid,))["status"], "pending")

        # worker.process ignores already-running target
        calls = []
        orig_up = worker.youtube.upload
        worker.youtube.upload = lambda *a: calls.append(1) or ("v", "https://youtube.com/shorts/v")
        self.addCleanup(setattr, worker.youtube, "upload", orig_up)
        db.update("targets", tid, status="running")
        worker.process(tid)
        self.assertEqual(calls, [])

    def test_round1_settings_and_post_validation_and_zero_byte_upload(self):
        hdrs = {"content-type": "application/json", "x-autoshorts": "1"}
        # Non-dict JSON body -> 400
        for path in ("/api/settings", "/api/templates", "/api/series"):
            st, _ = _asgi_request("POST", path, headers=hdrs, body=b"[]")
            self.assertEqual(st, 400, path)

        for bad_settings in (
            {"slots": "25:99"},
            {"max_attempts": 0},
            {"max_attempts": 99},
            {"max_attempts": True},
            {"delete_after_days": -1},
            {"tiktok_redirect_uri": "ftp://evil.example/cb"},
            {"meta_redirect_uri": "javascript:alert(1)"},
        ):
            st, _ = _asgi_request("POST", "/api/settings", headers=hdrs, body=json.dumps(bad_settings).encode())
            self.assertEqual(st, 400, f"Should reject {bad_settings}")

        # Zero-byte upload rejected with 400 and cleaned up
        acc_id = db.x("INSERT INTO accounts(platform, external_id, name, created_at) VALUES('youtube', ?, 'Z', ?)",
                      (f"z-{time.time()}", time.time()))
        boundary = "----autoshorts-zero"
        body = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"account_ids\"\r\n\r\n{acc_id}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"empty.mp4\"\r\n"
            f"Content-Type: video/mp4\r\n\r\n\r\n--{boundary}--\r\n"
        ).encode()
        before = set(db.VIDEOS_DIR.iterdir()) if db.VIDEOS_DIR.exists() else set()
        st, _ = _asgi_request(
            "POST", "/api/posts",
            headers={"content-type": f"multipart/form-data; boundary={boundary}", "x-autoshorts": "1"},
            body=body,
        )
        self.assertEqual(st, 400)
        after = set(db.VIDEOS_DIR.iterdir()) if db.VIDEOS_DIR.exists() else set()
        self.assertEqual(before, after)

        # patch_post rejects null / non-finite scheduled_at and non-dict options
        _, tid = make_post()
        post_id = db.one("SELECT post_id FROM targets WHERE id=?", (tid,))["post_id"]
        for bad_patch in ({"scheduled_at": None}, {"scheduled_at": "not-a-num"}, {"options": ["x"]}):
            st, _ = _asgi_request("PATCH", f"/api/posts/{post_id}", headers=hdrs, body=json.dumps(bad_patch).encode())
            self.assertEqual(st, 400, f"Should reject {bad_patch}")

        # patch_account rejects non-string country
        st_acc, _ = _asgi_request("PATCH", f"/api/accounts/{acc_id}", headers=hdrs, body=b'{"country": 123}')
        self.assertEqual(st_acc, 400)

        # create_series rejects invalid copy_from
        st_ser, _ = _asgi_request("POST", "/api/series", headers=hdrs, body=b'{"name":"X","copy_from":"abc"}')
        self.assertEqual(st_ser, 400)

    def test_round1_poll_preserves_updated_at_and_safe_path_worker(self):
        acc, tid = make_post("instagram")
        old_ts = time.time() - 4 * 3600
        db.x("UPDATE targets SET status='processing', remote_id='r1', updated_at=? WHERE id=?", (old_ts, tid))

        orig_st = instagram.status
        instagram.status = lambda a, rid: (_ for _ in ()).throw(RuntimeError("temp glitch"))
        self.addCleanup(setattr, instagram, "status", orig_st)
        worker.poll(tid)
        after_ts = db.one("SELECT updated_at FROM targets WHERE id=?", (tid,))["updated_at"]
        self.assertAlmostEqual(after_ts, old_ts, delta=1.0)

        # worker.process rejects video outside VIDEOS_DIR
        outside = db.DATA_DIR / "outside-worker.mp4"
        outside.write_bytes(b"0" * 100)
        pid = db.x("INSERT INTO posts(video_path, title, scheduled_at, created_at) VALUES(?,?,?,?)",
                   (str(outside), "Out", time.time() - 1, time.time()))
        tid2 = db.x("INSERT INTO targets(post_id, account_id, status) VALUES(?,?,'pending')", (pid, acc))
        worker.process(tid2)
        t2 = db.one("SELECT status, error FROM targets WHERE id=?", (tid2,))
        self.assertEqual(t2["status"], "error")
        self.assertIn("no es válida", t2["error"])

    def test_round1_ipv6_host_and_health_503_on_broken_db(self):
        st, _ = _asgi_request("GET", "/api/health", headers={"host": "[::1]:8790"})
        self.assertEqual(st, 200)

        orig_one = db.one
        db.one = lambda *a, **kw: (_ for _ in ()).throw(sqlite3.OperationalError("boom"))
        try:
            st503, raw = _asgi_request("GET", "/api/health")
            self.assertEqual(st503, 503)
            self.assertFalse(json.loads(raw)["db_ok"])
        finally:
            db.one = orig_one

    def test_round1_pbkdf2_v2_and_v1_backcompat(self):
        tmp_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp_dir, ignore_errors=True)
        orig_env = os.environ.get("AUTOSHORTS_MASTER_KEY")
        try:
            os.environ["AUTOSHORTS_MASTER_KEY"] = "my-strong-passphrase-123!"
            ct_v2 = app_secrets.encrypt("hello-v2-secret", tmp_dir)
            self.assertTrue(ct_v2.startswith(app_secrets.ENC_V2_PREFIX))
            self.assertEqual(app_secrets.decrypt(ct_v2, tmp_dir), "hello-v2-secret")
            # Backwards compatibility: legacy v1 SHA-256 ciphertext still decrypts
            legacy_key = app_secrets._derive_fernet_key("my-strong-passphrase-123!")
            ct_v1 = app_secrets.ENC_PREFIX + Fernet(legacy_key).encrypt(b"hello-v1-secret").decode("ascii")
            self.assertEqual(app_secrets.decrypt(ct_v1, tmp_dir), "hello-v1-secret")
            # Redaction masks enc:v2: too
            self.assertNotIn(ct_v2[len(app_secrets.ENC_V2_PREFIX):], app_secrets.redact(ct_v2))
        finally:
            if orig_env is None:
                os.environ.pop("AUTOSHORTS_MASTER_KEY", None)
            else:
                os.environ["AUTOSHORTS_MASTER_KEY"] = orig_env

    def test_round1_netfix_retries_provider_on_empty_valid_ips(self):
        import io
        from app import netfix
        calls = []

        class FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=8, context=None):
            calls.append(req.full_url)
            if "1.1.1.1" in req.full_url:
                return FakeResp(json.dumps({"Answer": [{"type": 1, "data": "bad-ip"}]}).encode())
            if "type=A" in req.full_url and "type=AAAA" not in req.full_url:
                return FakeResp(json.dumps({"Answer": [{"type": 1, "data": "1.2.3.4"}]}).encode())
            return FakeResp(json.dumps({"Answer": []}).encode())

        orig = netfix.urllib.request.urlopen
        netfix.urllib.request.urlopen = fake_urlopen
        self.addCleanup(setattr, netfix.urllib.request, "urlopen", orig)
        self.assertEqual(netfix._doh("fallback.example"), ["1.2.3.4"])
        self.assertTrue(any("8.8.8.8" in u for u in calls))

    def test_round1_facebook_publishing_phase_required(self):
        orig_get = meta.get
        meta.get = lambda *a, **kw: {"status": {"video_status": "ready", "publishing_phase": {"status": "in_progress"}}}
        self.addCleanup(setattr, meta, "get", orig_get)
        done, _, _ = facebook.status({"access_token": "t"}, "vid1")
        self.assertFalse(done)

        meta.get = lambda *a, **kw: {"status": {"video_status": "ready", "publishing_phase": {"status": "complete"}}, "permalink_url": "/reel/1"}
        done2, url2, _ = facebook.status({"access_token": "t"}, "vid1")
        self.assertTrue(done2)
        self.assertEqual(url2, "https://www.facebook.com/reel/1")

    def test_round1_series_queue_video_missing_ffprobe_and_test_copy(self):
        acc, _ = make_post("youtube")
        s = series_scheduler.get(1) | {"account_ids": [acc]}
        out = series_scheduler.output_dir(s)
        out.mkdir(parents=True, exist_ok=True)
        day = date(2026, 12, 27)
        vid = out / f"{series_scheduler.VIDEO_PREFIX}-{day}.mp4"
        sheet = out / f"{series_scheduler.VIDEO_PREFIX}-{day}-youtube.txt"
        vid.write_bytes(b"0" * 100)
        sheet.write_text("TÍTULO\nTest\n\nDESCRIPCIÓN\nDesc\n", encoding="utf-8")
        publish_at = datetime.now(ZoneInfo(s["timezone"])) + __import__("datetime").timedelta(hours=1)
        orig_run = series_scheduler.subprocess.run
        series_scheduler.subprocess.run = lambda *a, **kw: (_ for _ in ()).throw(FileNotFoundError("ffprobe"))
        self.addCleanup(setattr, series_scheduler.subprocess, "run", orig_run)

        post_id = series_scheduler._queue_video(day, publish_at, s, test=True)
        p = db.one("SELECT video_path, series_id FROM posts WHERE id=?", (post_id,))
        self.assertIsNone(p["series_id"])
        self.assertRegex(p["video_path"], rf"-{day}-test-[0-9a-f]{{8}}\.mp4$")
        self.assertTrue(Path(p["video_path"]).is_file())
        self.assertTrue(vid.is_file())

    def test_round1_thumbs_cache_hash_and_zero_byte_guard(self):
        from app import thumbs
        import subprocess
        v1 = db.DATA_DIR / "same.mp4"
        v1.write_bytes(b"123456")
        orig_run = thumbs.subprocess.run

        def fake_zero(cmd, **kw):
            Path(cmd[-1]).write_bytes(b"")

        thumbs.subprocess.run = fake_zero
        self.addCleanup(setattr, thumbs.subprocess, "run", orig_run)
        with self.assertRaises(RuntimeError):
            thumbs.frame(v1, "start", 2, width=160)

    def test_round2_series_test_filters_youtube_only_and_eve_no_overlap(self):
        from datetime import timedelta
        ig_acc, _ = make_post("instagram")
        yt_acc, _ = make_post("youtube")
        s_only_ig = series_scheduler.get(1) | {"account_ids": [ig_acc]}
        out = series_scheduler.output_dir(s_only_ig)
        out.mkdir(parents=True, exist_ok=True)
        day = date(2026, 12, 28)
        vid = out / f"{series_scheduler.VIDEO_PREFIX}-{day}.mp4"
        sheet = out / f"{series_scheduler.VIDEO_PREFIX}-{day}-youtube.txt"
        vid.write_bytes(b"0" * 100)
        sheet.write_text("TÍTULO\nR2 Test\n\nDESCRIPCIÓN\nDesc\n", encoding="utf-8")
        publish_at = datetime.now(ZoneInfo(s_only_ig["timezone"])) + timedelta(hours=1)
        orig_run = series_scheduler.subprocess.run
        series_scheduler.subprocess.run = lambda *a, **kw: (_ for _ in ()).throw(FileNotFoundError("ffprobe"))
        self.addCleanup(setattr, series_scheduler.subprocess, "run", orig_run)

        with self.assertRaises(RuntimeError):
            series_scheduler._queue_video(day, publish_at, s_only_ig, test=True)

        s_both = s_only_ig | {"account_ids": [ig_acc, yt_acc]}
        post_id = series_scheduler._queue_video(day, publish_at, s_both, test=True)
        target_accs = [r["account_id"] for r in db.q("SELECT account_id FROM targets WHERE post_id=?", (post_id,))]
        self.assertEqual(target_accs, [yt_acc])

        # Eve mode _queued_post_for_day must not match yesterday's post
        mad = ZoneInfo("Europe/Madrid")
        s_eve = series_scheduler.get(1) | {"prepare_mode": "eve", "prepare_time": "21:00", "publish_time": "22:00", "timezone": "Europe/Madrid"}
        yday = date(2026, 12, 27)
        yday_pub = datetime(2026, 12, 27, 22, 0, tzinfo=mad).timestamp()
        yday_pid = db.x(
            "INSERT INTO posts(video_path, title, scheduled_at, created_at, series_id) VALUES(?,?,?,?,?)",
            (str(out / f"{series_scheduler.VIDEO_PREFIX}-{yday}.mp4"), "Yesterday", yday_pub, yday_pub, s_eve["id"]),
        )
        self.assertIsNone(series_scheduler._queued_post_for_day(s_eve, date(2026, 12, 28)))
        self.assertEqual(series_scheduler._queued_post_for_day(s_eve, yday)["id"], yday_pid)
        db.x("DELETE FROM posts WHERE id=?", (yday_pid,))

    def test_round2_malformed_ipv6_host_and_settings_url_and_padded_mask(self):
        st_bad, _ = _asgi_request("GET", "/api/health", headers={"host": "[invalid"})
        self.assertEqual(st_bad, 403)
        st_v6, _ = _asgi_request("GET", "/api/health", headers={"host": "[::1]"})
        self.assertEqual(st_v6, 200)

        hdrs = {"content-type": "application/json", "x-autoshorts": "1"}
        st_url, _ = _asgi_request("POST", "/api/settings", headers=hdrs, body=json.dumps({"public_url": "http://[invalid"}).encode())
        self.assertEqual(st_url, 400)

        db.set_settings({"youtube_client_secret": "keep-me-safe"})
        st_mask, _ = _asgi_request("POST", "/api/settings", headers=hdrs, body=json.dumps({"youtube_client_secret": "  ••••••••  "}).encode())
        self.assertEqual(st_mask, 200)
        self.assertEqual(db.setting("youtube_client_secret"), "keep-me-safe")

    def test_round2_youtube_publish_at_format_and_thumb_cache(self):
        from app import thumbs, youtube
        for bad in ("not-a-ts", "nan", "inf", "-inf", -10, True, None, ""):
            self.assertEqual(youtube.parse_publish_at({"yt_publish_at": bad}), 0.0)
        self.assertEqual(youtube.parse_publish_at({"yt_publish_at": "1800000000"}), 1800000000.0)

        # Malformed yt_publish_at does not fail post-upload worker step
        acc, tid = make_post("youtube")
        post_id = db.one("SELECT post_id FROM targets WHERE id=?", (tid,))["post_id"]
        db.update("posts", post_id, options=json.dumps({"yt_publish_at": "bad-value"}), title="Clip", description="Desc", tags="one two")
        self.patch_upload(result=("vid_ok", "https://youtube.com/shorts/vid_ok"))
        worker.process(tid)
        self.assertEqual(db.one("SELECT status FROM targets WHERE id=?", (tid,))["status"], "done")

        # update_remote(sync_text=True) preserves #Shorts and hashtags
        captured = {}
        orig_upd = youtube.update_video
        youtube.update_video = lambda acc_, vid, privacy=None, title=None, description=None: (
            captured.update({"title": title, "description": description}) or "public"
        )
        self.addCleanup(setattr, youtube, "update_video", orig_upd)
        st, _ = _asgi_request(
            "POST", f"/api/targets/{tid}/remote",
            headers={"content-type": "application/json", "x-autoshorts": "1"},
            body=json.dumps({"sync_text": True}).encode(),
        )
        self.assertEqual(st, 200)
        self.assertIn("#Shorts", captured["title"])
        self.assertIn("#one #two", captured["description"])

        # set_thumbnail rejects path outside thumbs.CACHE even inside DATA_DIR
        outside_img = db.DATA_DIR / "not-in-cache.jpg"
        outside_img.write_bytes(b"fake")
        with self.assertRaises(PermanentError):
            youtube.set_thumbnail({"id": acc}, "vid_ok", outside_img)
        self.assertTrue(thumbs.CACHE.name == "thumbs")

    def test_round2_delete_post_running_409_and_thumbnail_error_index(self):
        acc1, tid1 = make_post("youtube")
        post_id = db.one("SELECT post_id FROM targets WHERE id=?", (tid1,))["post_id"]
        db.update("targets", tid1, status="running")
        st_del, _ = _asgi_request("DELETE", f"/api/posts/{post_id}", headers={"x-autoshorts": "1"})
        self.assertEqual(st_del, 409)
        self.assertIsNotNone(db.one("SELECT id FROM posts WHERE id=?", (post_id,)))

        # Second target fails thumbnail; API returns second target's error
        acc2 = db.x("INSERT INTO accounts(platform, external_id, name, created_at) VALUES('youtube', ?, 'YT2', ?)",
                    (f"yt2-{time.time()}", time.time()))
        tid2 = db.x("INSERT INTO targets(post_id, account_id, status, remote_id) VALUES(?,?, 'done', 'r2')", (post_id, acc2))
        db.update("targets", tid1, status="done", remote_id="r1", error=None)

        def fake_apply(tid):
            if tid == tid2:
                db.update("targets", tid2, error="second-target-boom")
                return False
            db.update("targets", tid1, error=None)
            return True

        orig_apply = worker.apply_thumbnail
        worker.apply_thumbnail = fake_apply
        self.addCleanup(setattr, worker, "apply_thumbnail", orig_apply)
        st_th, raw_th = _asgi_request(
            "POST", f"/api/posts/{post_id}/thumbnail",
            headers={"content-type": "application/json", "x-autoshorts": "1"},
            body=json.dumps({"at": "start"}).encode(),
        )
        self.assertEqual(st_th, 400)
        self.assertIn("second-target-boom", json.loads(raw_th)["detail"])

    def test_round2_sync_account_keeps_reauth_and_tiktok_refresh_autherror(self):
        acc, _ = make_post("youtube")
        db.update("accounts", acc, status="reauth", last_error="old err")
        orig_sync = worker.PLATFORMS["youtube"].sync
        worker.PLATFORMS["youtube"].sync = lambda a: (_ for _ in ()).throw(RuntimeError("temp net"))
        self.addCleanup(setattr, worker.PLATFORMS["youtube"], "sync", orig_sync)

        st, raw = _asgi_request("POST", f"/api/accounts/{acc}/sync", headers={"x-autoshorts": "1"})
        self.assertEqual(st, 200)
        payload = json.loads(raw)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["account"]["status"], "reauth")

        # TikTok AuthError during maintenance marks account reauth (keep test offline)
        tt_acc, _ = make_post("tiktok")
        db.update("accounts", tt_acc, enabled=1, status="ok", refresh_expires_at=time.time() + 86400, synced_at=time.time())
        orig_refresh = worker.tiktok.refresh
        orig_sync_acc = worker.sync_account
        orig_check_yt = worker.check_youtube_published
        worker.tiktok.refresh = lambda a: (_ for _ in ()).throw(AuthError("tt expired"))
        worker.sync_account = lambda a: False
        worker.check_youtube_published = lambda now=None: None
        self.addCleanup(setattr, worker.tiktok, "refresh", orig_refresh)
        self.addCleanup(setattr, worker, "sync_account", orig_sync_acc)
        self.addCleanup(setattr, worker, "check_youtube_published", orig_check_yt)
        worker.maintenance()
        self.assertEqual(db.one("SELECT status FROM accounts WHERE id=?", (tt_acc,))["status"], "reauth")

    def test_round2_series_config_inf_and_template_validation(self):
        cur = series_scheduler.get(1)
        for bad_num in ("inf", "-inf", "nan"):
            with self.assertRaises(ValueError):
                series_config.validate_series({"content": {"enhance_nfe": bad_num}}, cur)
            with self.assertRaises(ValueError):
                series_config.validate_series({"content": {"music_volume": bad_num}}, cur)

        hdrs = {"content-type": "application/json", "x-autoshorts": "1"}
        for bad_id in ("abc", True):
            st, _ = _asgi_request("POST", "/api/templates", headers=hdrs, body=json.dumps({"id": bad_id, "name": "T"}).encode())
            self.assertEqual(st, 400)
        st_ok, raw_ok = _asgi_request("POST", "/api/templates", headers=hdrs, body=json.dumps({"name": 123, "title": 456}).encode())
        self.assertEqual(st_ok, 200)
        tpl = db.one("SELECT name, title FROM templates WHERE id=?", (json.loads(raw_ok)["id"],))
        self.assertEqual((tpl["name"], tpl["title"]), ("123", "456"))

    def test_round2_redaction_prefix_and_rupload_host_and_meta_resume(self):
        self.assertEqual(app_secrets.redact("enc:v2:AbCdEf123="), "enc:v2:[REDACTED]")
        self.assertEqual(app_secrets.redact("enc:v1:AbCdEf123="), "enc:v1:[REDACTED]")

        with self.assertRaises(PermanentError):
            meta.rupload("https://evil.example/upload", "tok", str(db.DB_PATH), 0, lambda f: None, "test")

        # Facebook empty publishing_phase dict falls back to video_status
        orig_get = meta.get
        meta.get = lambda *a, **kw: {"status": {"video_status": "ready", "publishing_phase": {}}, "permalink_url": "/reel/9"}
        self.addCleanup(setattr, meta, "get", orig_get)
        done, url, _ = facebook.status({"access_token": "t"}, "v9")
        self.assertTrue(done)
        self.assertEqual(url, "https://www.facebook.com/reel/9")

        # Facebook and Instagram preserve resume on transient RuntimeError
        _, fb_tid = make_post("facebook")
        fb_t, fb_post, fb_acc = worker._load(fb_tid)
        fb_resume = json.dumps({"video_id": "fb1", "upload_url": "https://rupload.facebook.com/video-upload/v26.0/fb1"})
        db.update("targets", fb_tid, resume=fb_resume)
        meta.get = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("temp 503"))
        with self.assertRaises(RuntimeError):
            facebook.upload(fb_acc, fb_post | {"duration": 10}, fb_t | {"resume": fb_resume}, lambda f: None)

        _, ig_tid = make_post("instagram")
        ig_t, ig_post, ig_acc = worker._load(ig_tid)
        ig_resume = json.dumps({"id": "ig1"})
        db.update("targets", ig_tid, resume=ig_resume)
        with self.assertRaises(RuntimeError):
            instagram.upload(ig_acc, ig_post, ig_t | {"resume": ig_resume}, lambda f: None)

    def test_round2_install_sh_env_file_order(self):
        path = Path(main.__file__).resolve().parents[1] / "install.sh"
        if not path.is_file():
            self.skipTest("install.sh not present in container image")
        sh = path.read_text(encoding="utf-8")
        service = sh.split("[Service]", 1)[1].split("[Install]", 1)[0]
        self.assertIn("EnvironmentFile=-${DIR}/.env", service)
        self.assertNotIn('EnvironmentFile=-"${DIR}/.env"', service)
        self.assertLess(service.index("Environment=AUTOSHORTS_HOST=${HOST}"), service.index("EnvironmentFile=-${DIR}/.env"))
        self.assertLess(service.index("Environment=AUTOSHORTS_PORT=${PORT}"), service.index("EnvironmentFile=-${DIR}/.env"))

    def test_round3_token_refresh_updates_in_memory_and_maintenance_skips_sync(self):
        from app import youtube
        tt_acc, _ = make_post("tiktok")
        db.update("accounts", tt_acc, access_token="old_a", refresh_token="old_r",
                  token_expires_at=0, refresh_expires_at=time.time() + 100, synced_at=0, enabled=1, status="ok")
        orig_tt_req = tiktok._token_request
        tiktok._token_request = lambda data: {
            "access_token": "new_a", "refresh_token": "new_r",
            "expires_in": 3600, "refresh_expires_in": 86400 * 100, "scope": "video.publish",
        }
        self.addCleanup(setattr, tiktok, "_token_request", orig_tt_req)
        mem_tt = db.one("SELECT * FROM accounts WHERE id=?", (tt_acc,))
        tok = tiktok.refresh(mem_tt)
        self.assertEqual(tok, "new_a")
        self.assertEqual(mem_tt["refresh_token"], "new_r")
        self.assertGreater(mem_tt["token_expires_at"], time.time() + 3000)
        self.assertGreater(mem_tt["refresh_expires_at"], time.time() + 86400 * 90)

        yt_acc, _ = make_post("youtube")
        db.update("accounts", yt_acc, access_token="old_ya", refresh_token="old_yr", token_expires_at=0)
        orig_yt_req = youtube._token_request
        youtube._token_request = lambda data: {"access_token": "new_ya", "expires_in": 3600}
        self.addCleanup(setattr, youtube, "_token_request", orig_yt_req)
        mem_yt = db.one("SELECT * FROM accounts WHERE id=?", (yt_acc,))
        self.assertEqual(youtube.access_token(mem_yt), "new_ya")
        self.assertGreater(mem_yt["token_expires_at"], time.time() + 3000)

        # maintenance must skip sync_account when tiktok.refresh raises AuthError
        synced = []
        orig_refresh = worker.tiktok.refresh
        orig_sync_acc = worker.sync_account
        orig_check_yt = worker.check_youtube_published
        db.update("accounts", tt_acc, enabled=1, status="ok", refresh_expires_at=time.time() + 86400, synced_at=0)
        worker.tiktok.refresh = lambda a: (_ for _ in ()).throw(AuthError("expired"))
        worker.sync_account = lambda a: synced.append(a["id"]) or True
        worker.check_youtube_published = lambda now=None: None
        self.addCleanup(setattr, worker.tiktok, "refresh", orig_refresh)
        self.addCleanup(setattr, worker, "sync_account", orig_sync_acc)
        self.addCleanup(setattr, worker, "check_youtube_published", orig_check_yt)
        worker.maintenance()
        self.assertNotIn(tt_acc, synced)
        self.assertEqual(db.one("SELECT status FROM accounts WHERE id=?", (tt_acc,))["status"], "reauth")

    def test_round3_youtube_parse_publish_at_overflow_and_post_done_safety(self):
        from app import youtube
        self.assertEqual(youtube.parse_publish_at({"yt_publish_at": 1e20}), 0.0)
        self.assertEqual(youtube.parse_publish_at({"yt_publish_at": 1e30}), 0.0)

        # Post-upload exception must NOT roll status='done' back to 'pending'
        _, tid = make_post("youtube")
        self.patch_upload(result=("vid_safe", "https://youtube.com/shorts/vid_safe"))
        orig_apply = worker.apply_thumbnail
        worker.apply_thumbnail = lambda target_id: (_ for _ in ()).throw(RuntimeError("thumb boom"))
        self.addCleanup(setattr, worker, "apply_thumbnail", orig_apply)
        worker.process(tid)
        t = db.one("SELECT status, remote_id FROM targets WHERE id=?", (tid,))
        self.assertEqual((t["status"], t["remote_id"]), ("done", "vid_safe"))

    def test_round3_malformed_urls_and_strict_rupload_host(self):
        from app import youtube
        self.assertEqual(tiktok.parse_pasted_url("http://[invalid"), (None, None))
        self.assertEqual(meta.parse_pasted_url("http://[invalid"), (None, None))

        for bad_url in (
            "https://www.facebook.com/upload",
            "https://evil.facebook.com/upload",
            "http://[invalid",
        ):
            with self.assertRaises(PermanentError):
                meta.rupload(bad_url, "tok", str(db.DB_PATH), 0, lambda f: None, "test")

        with self.assertRaises(PermanentError):
            youtube._query_offset(None, "http://[invalid", "tok", 10)

        # tiktok.upload rejects malformed upload_url with PermanentError
        _, tt_tid = make_post("tiktok")
        _, tt_post, tt_acc = worker._load(tt_tid)
        orig_tt_tok, orig_tt_ci, orig_tt_post = tiktok.access_token, tiktok.creator_info, tiktok._post
        tiktok.access_token = lambda a: "tok"
        tiktok.creator_info = lambda t: {"privacy_level_options": ["SELF_ONLY"], "max_video_post_duration_sec": 60}
        tiktok._post = lambda *a, **kw: {"upload_url": "http://[invalid", "publish_id": "p1"}
        self.addCleanup(setattr, tiktok, "access_token", orig_tt_tok)
        self.addCleanup(setattr, tiktok, "creator_info", orig_tt_ci)
        self.addCleanup(setattr, tiktok, "_post", orig_tt_post)
        with self.assertRaises(PermanentError):
            tiktok.upload(tt_acc, tt_post | {"options": json.dumps({"tt_privacy": "SELF_ONLY"})}, {"id": tt_tid}, lambda f: None)

        # youtube.upload rejects malformed Location header with PermanentError
        _, yt_tid = make_post("youtube")
        yt_t, yt_post, yt_acc = worker._load(yt_tid)

        class RespBadLoc:
            status_code, headers, text = 200, {"Location": "http://[invalid"}, ""

            def json(self):
                return {}

        class SBadLoc:
            def post(self, *a, **kw):
                return RespBadLoc()

        orig_ys, orig_yt = youtube.session, youtube.access_token
        youtube.session, youtube.access_token = (lambda: SBadLoc()), (lambda a: "tok")
        self.addCleanup(setattr, youtube, "session", orig_ys)
        self.addCleanup(setattr, youtube, "access_token", orig_yt)
        with self.assertRaises(PermanentError):
            youtube.upload(yt_acc, yt_post, yt_t, lambda f: None)

    def test_round3_port_overflow_and_hostname_validation(self):
        st_bad_port, _ = _asgi_request("GET", "/api/health", headers={"host": "127.0.0.1:99999"})
        self.assertEqual(st_bad_port, 403)
        st_alpha_port, _ = _asgi_request("GET", "/api/health", headers={"host": "localhost:abc"})
        self.assertEqual(st_alpha_port, 403)

        hdrs = {"content-type": "application/json", "x-autoshorts": "1"}
        for bad_url in ("http://127.0.0.1:99999", "http://:8790"):
            st, _ = _asgi_request("POST", "/api/settings", headers=hdrs, body=json.dumps({"public_url": bad_url}).encode())
            self.assertEqual(st, 400, bad_url)

    def test_round3_redaction_quoted_and_master_key_and_non_ascii_decrypt(self):
        raw = 'Authorization: "Bearer q_bearer_123" Authorization: \'OAuth q_oauth_456\' AUTOSHORTS_MASTER_KEY=my_master_789'
        red = app_secrets.redact(raw)
        for leak in ("q_bearer_123", "q_oauth_456", "my_master_789"):
            self.assertNotIn(leak, red)
        self.assertIn("[REDACTED]", red)

        with self.assertRaises(app_secrets.SecretError):
            app_secrets.decrypt("enc:v1:ñññ", db.DATA_DIR)

    def test_round3_input_validation_video_exists_templates_and_series_config(self):
        hdrs = {"content-type": "application/json", "x-autoshorts": "1"}
        acc, tid = make_post("youtube")
        post_id = db.one("SELECT post_id FROM targets WHERE id=?", (tid,))["post_id"]
        st_pdict, _ = _asgi_request("PATCH", f"/api/posts/{post_id}", headers=hdrs, body=json.dumps({"title": {"a": 1}}).encode())
        self.assertEqual(st_pdict, 400)
        st_adict, _ = _asgi_request("PATCH", f"/api/accounts/{acc}", headers=hdrs, body=json.dumps({"name": ["x"]}).encode())
        self.assertEqual(st_adict, 400)

        # video_exists must respect safe_child_path
        outside = db.DATA_DIR / "outside-exists.mp4"
        outside.write_bytes(b"123")
        ext_pid = db.x("INSERT INTO posts(video_path, title, scheduled_at, created_at) VALUES(?,?,?,?)",
                       (str(outside), "Ext", time.time(), time.time()))
        rows = main._posts("WHERE id=?", (ext_pid,), "id")
        self.assertFalse(rows[0]["video_exists"])

        # save_template rejects float IDs and returns 404 when UPDATE matches 0 rows
        st_flt, _ = _asgi_request("POST", "/api/templates", headers=hdrs, body=json.dumps({"id": 1.5, "name": "T"}).encode())
        self.assertEqual(st_flt, 400)
        st_404, _ = _asgi_request("POST", "/api/templates", headers=hdrs, body=json.dumps({"id": 999999, "name": "T"}).encode())
        self.assertEqual(st_404, 404)

        # series_config rejects null strings, non-integer strings for int fields, and empty {}
        cur = series_scheduler.get(1)
        for bad in (
            {"name": None},
            {"content": {"title_template": None}},
            {"content": {"enhance_nfe": "12.9"}},
            {"content": {"title_template": "Hola {}"}},
        ):
            with self.assertRaises(ValueError):
                series_config.validate_series(bad, cur)

        # series_video filters out -test- and -preview.mp4
        s = series_scheduler.get(1)
        out = series_scheduler.output_dir(s)
        out.mkdir(parents=True, exist_ok=True)
        existing_vids = sorted(
            p for p in out.glob(f"{series_scheduler.VIDEO_PREFIX}-*[0-9].mp4")
            if "-test-" not in p.name and not p.name.endswith("-preview.mp4")
        )
        for p in existing_vids:
            p.rename(p.with_suffix(".mp4.bak"))
        t1 = out / f"{series_scheduler.VIDEO_PREFIX}-2026-12-30-test-deadbeef.mp4"
        t2 = out / f"{series_scheduler.VIDEO_PREFIX}-2026-12-30-preview.mp4"
        t1.write_bytes(b"x")
        t2.write_bytes(b"x")
        try:
            st_vid, _ = _asgi_request("GET", "/api/series/1/video")
            self.assertEqual(st_vid, 404)
        finally:
            t1.unlink(missing_ok=True)
            t2.unlink(missing_ok=True)
            for p in existing_vids:
                p.with_suffix(".mp4.bak").rename(p)

    def test_round3_series_scheduler_cleanup_precheck_and_preview_safety(self):
        from datetime import timedelta
        yt_acc, _ = make_post("youtube")
        s = series_scheduler.get(1) | {"account_ids": [yt_acc]}
        out = series_scheduler.output_dir(s)
        out.mkdir(parents=True, exist_ok=True)
        day = date(2026, 12, 31)
        vid = out / f"{series_scheduler.VIDEO_PREFIX}-{day}.mp4"
        sheet = out / f"{series_scheduler.VIDEO_PREFIX}-{day}-youtube.txt"
        vid.write_bytes(b"orig-queued-video")
        sheet.write_text("TÍTULO\nR3\n\nDESCRIPCIÓN\nDesc\n", encoding="utf-8")
        publish_at = datetime.now(ZoneInfo(s["timezone"])) + timedelta(hours=1)

        # Simulate ffprobe returning non-dict stream element + DB insert failing -> test mp4 unlinked
        class FakeProbe:
            stdout = json.dumps({"streams": ["not-a-dict"], "format": {"duration": "5"}})

        orig_run = series_scheduler.subprocess.run
        orig_connect = db.connect
        series_scheduler.subprocess.run = lambda *a, **kw: FakeProbe()
        db.connect = lambda: (_ for _ in ()).throw(sqlite3.OperationalError("db fail"))
        before = set(out.glob(f"{series_scheduler.VIDEO_PREFIX}-{day}-test-*.mp4"))
        try:
            with self.assertRaises(sqlite3.OperationalError):
                series_scheduler._queue_video(day, publish_at, s, test=True)
        finally:
            series_scheduler.subprocess.run = orig_run
            db.connect = orig_connect
        after = set(out.glob(f"{series_scheduler.VIDEO_PREFIX}-{day}-test-*.mp4"))
        self.assertEqual(before, after)

        # run_series(queue=True) pre-checks late window BEFORE calling _generate
        gen_calls = []
        orig_gen = series_scheduler._generate
        series_scheduler._generate = lambda *a, **kw: gen_calls.append((a, kw))
        self.addCleanup(setattr, series_scheduler, "_generate", orig_gen)
        late_at = datetime.now(ZoneInfo(s["timezone"])) - timedelta(hours=10)
        series_scheduler.run_series(1, threading.Event(), day=day, publish_at=late_at, queue=True, test=False)
        self.assertEqual(gen_calls, [])

        # run_series(queue=False) when queued post exists writes preview aside without overwriting queued mp4
        pid = db.x(
            "INSERT INTO posts(video_path, title, scheduled_at, created_at, series_id) VALUES(?,?,?,?,?)",
            (str(vid), "Queued", publish_at.timestamp(), time.time(), s["id"]),
        )
        def fake_gen_preview(d, ser, stop, pt, out_dir=None):
            target = (out_dir or out)
            target.mkdir(parents=True, exist_ok=True)
            (target / f"{series_scheduler.VIDEO_PREFIX}-{d}.mp4").write_bytes(b"new-preview-bytes")
        series_scheduler._generate = fake_gen_preview
        try:
            series_scheduler.run_series(1, threading.Event(), day=day, publish_at=publish_at, queue=False, test=False)
            self.assertEqual(vid.read_bytes(), b"orig-queued-video")
            preview_mp4 = out / f"{series_scheduler.VIDEO_PREFIX}-{day}-preview.mp4"
            self.assertTrue(preview_mp4.is_file())
            self.assertEqual(preview_mp4.read_bytes(), b"new-preview-bytes")
            preview_mp4.unlink(missing_ok=True)
        finally:
            db.x("DELETE FROM posts WHERE id=?", (pid,))
            series_scheduler._status(1, "paused", "")
            vid.unlink(missing_ok=True)
            sheet.unlink(missing_ok=True)

    def test_round3_dialog_returnvalue_upload_guard_and_install_sh(self):
        js = (Path(main.STATIC) / "app.js").read_text(encoding="utf-8")
        html = (Path(main.STATIC) / "index.html").read_text(encoding="utf-8")
        self.assertIn('d.returnValue = ""; d.showModal();', js)
        self.assertIn('$("#edit").returnValue = "";\n  $("#edit").showModal();', js)
        self.assertIn("if (uploading) return;", js)
        self.assertIn('<button type="button" data-close-dialog>Cancelar</button>', html)
        self.assertNotIn('<button value="cancel">Cancelar</button>', html)

        path = Path(main.__file__).resolve().parents[1] / "install.sh"
        if path.is_file():
            sh = path.read_text(encoding="utf-8")
            self.assertNotIn("source ", sh)
            self.assertIn("ENV_PORT=", sh)
            self.assertIn("ENV_HOST=", sh)

    def test_round3_worker_delete_days_and_missing_account(self):
        orig_days = db.setting("delete_after_days")
        db.set_settings({"delete_after_days": "not-an-int"})
        orig_check = worker.check_youtube_published
        orig_sync = worker.sync_account
        orig_refresh = worker.tiktok.refresh
        worker.check_youtube_published = lambda now=None: None
        worker.sync_account = lambda a: False
        worker.tiktok.refresh = lambda a: "tok"
        try:
            worker.maintenance()
        finally:
            worker.check_youtube_published = orig_check
            worker.sync_account = orig_sync
            worker.tiktok.refresh = orig_refresh
            db.set_settings({"delete_after_days": orig_days})

        # check_youtube_published skips missing account row without raising
        orig_one = db.one
        orig_q = db.q
        db.q = lambda sql, args=(): [{"id": 1, "remote_id": "r1", "post_id": 1, "account_id": 999999, "options": "{}"}] if "FROM targets" in sql else orig_q(sql, args)
        db.one = lambda sql, args=(): None if "FROM accounts WHERE id=?" in sql else orig_one(sql, args)
        try:
            worker.check_youtube_published()
        finally:
            db.one = orig_one
            db.q = orig_q

    def test_round4_redact_quoted_spaces_and_escapes_and_prose(self):
        raw = (
            'client_secret="alpha secret tail" '
            "access_token='beta token end' "
            'client_secret="my \\"escaped\\" tailword" '
            '{\\"refresh_token\\":\\"gamma space tok\\"} '
            'Authorization: "Bearer delta spaced jwt" '
            "Authorization: 'OAuth epsilon spaced tok' "
            'Authorization: Basic "zeta spaced pass" '
            'Basic info about OAuth flow stays intact.'
        )
        red = app_secrets.redact(raw)
        expected = (
            'client_secret="[REDACTED]" '
            "access_token='[REDACTED]' "
            'client_secret="[REDACTED]" '
            '{\\"refresh_token\\":\\"[REDACTED]\\"} '
            'Authorization: "[REDACTED]" '
            "Authorization: '[REDACTED]' "
            'Authorization: Basic "[REDACTED]" '
            'Basic info about OAuth flow stays intact.'
        )
        self.assertEqual(red, expected)

    def test_round4_upload_url_hostname_port_userinfo_checks(self):
        from app import youtube
        # YouTube upload URL validation
        for bad_url in (
            "https://evil.example/upload",
            "https://evilgoogleapis.com/upload",
            "https://www.googleapis.com:8443/upload",
            "https://www.googleapis.com:99999/upload",
            "https://user:pass@www.googleapis.com/upload",
            "https://@www.googleapis.com/upload",
            "http://www.googleapis.com/upload",
        ):
            if "99999" in bad_url:
                with self.assertRaises(PermanentError):
                    youtube._query_offset(None, bad_url, "tok", 10)
            else:
                self.assertIsNone(youtube._query_offset(None, bad_url, "tok", 10), bad_url)
            _, yt_tid = make_post("youtube")
            yt_t, yt_post, yt_acc = worker._load(yt_tid)

            class RespBad:
                status_code, headers, text = 200, {"Location": bad_url}, ""

                def json(self):
                    return {}

            class SBad:
                def post(self, *a, **kw):
                    return RespBad()

            orig_ys, orig_yt = youtube.session, youtube.access_token
            youtube.session, youtube.access_token = (lambda: SBad()), (lambda a: "tok")
            try:
                with self.assertRaises(PermanentError, msg=bad_url):
                    youtube.upload(yt_acc, yt_post, yt_t, lambda f: None)
            finally:
                youtube.session, youtube.access_token = orig_ys, orig_yt

        # Meta rupload rejects non-443 port and userinfo
        for bad_meta in (
            "https://rupload.facebook.com:8443/upload",
            "https://rupload.facebook.com:99999/upload",
            "https://user@rupload.facebook.com/upload",
            "https://@rupload.facebook.com/upload",
        ):
            with self.assertRaises(PermanentError, msg=bad_meta):
                meta.rupload(bad_meta, "tok", str(db.DB_PATH), 0, lambda f: None, "test")

        # TikTok upload rejects non-443 port, empty host, and userinfo
        _, tt_tid = make_post("tiktok")
        _, tt_post, tt_acc = worker._load(tt_tid)
        orig_tt_tok, orig_tt_ci, orig_tt_post = tiktok.access_token, tiktok.creator_info, tiktok._post
        tiktok.access_token = lambda a: "tok"
        tiktok.creator_info = lambda t: {"privacy_level_options": ["SELF_ONLY"], "max_video_post_duration_sec": 60}
        self.addCleanup(setattr, tiktok, "access_token", orig_tt_tok)
        self.addCleanup(setattr, tiktok, "creator_info", orig_tt_ci)
        self.addCleanup(setattr, tiktok, "_post", orig_tt_post)
        for bad_tt in (
            "https://open-upload.tiktokapis.com:8443/upload",
            "https://open-upload.tiktokapis.com:99999/upload",
            "https://user:pass@open-upload.tiktokapis.com/upload",
            "https://@open-upload.tiktokapis.com/upload",
            "https:///upload",
        ):
            tiktok._post = lambda *a, u=bad_tt, **kw: {"upload_url": u, "publish_id": "p1"}
            with self.assertRaises(PermanentError, msg=bad_tt):
                tiktok.upload(tt_acc, tt_post | {"options": json.dumps({"tt_privacy": "SELF_ONLY"})}, {"id": tt_tid}, lambda f: None)

    def test_round4_install_sh_env_precedence_and_quotes(self):
        path = Path(main.__file__).resolve().parents[1] / "install.sh"
        if not path.is_file():
            self.skipTest("install.sh not present in container image")
        sh = path.read_text(encoding="utf-8")
        self.assertIn('ENV_PORT_SET=0', sh)
        self.assertIn('HEALTH_PORT="${ENV_PORT:-8790}"', sh)
        self.assertIn('HEALTH_PORT="${PORT}"', sh)
        self.assertIn('HEALTH_HOST="${ENV_HOST:-${HOST}}"', sh)
        self.assertIn('line="${line#"${line%%[![:space:]]*}"}"', sh)
        self.assertIn('if [[ "${val}" == \\"*\\" ]]; then', sh)
        self.assertIn("elif [[ \"${val}\" == \\'*\\' ]]; then", sh)

    def test_round4_series_video_prefix_with_test_and_preview_param(self):
        s = series_scheduler.get(1)
        out = series_scheduler.output_dir(s)
        out.mkdir(parents=True, exist_ok=True)
        orig_prefix = series_scheduler.VIDEO_PREFIX
        series_scheduler.VIDEO_PREFIX = "my-test-show"
        self.addCleanup(setattr, series_scheduler, "VIDEO_PREFIX", orig_prefix)

        reg = out / "my-test-show-2026-12-20.mp4"
        test_copy = out / "my-test-show-2026-12-20-test-abcd1234.mp4"
        prev = out / "my-test-show-2026-12-20-preview.mp4"
        reg.write_bytes(b"regular-mp4")
        test_copy.write_bytes(b"test-mp4")
        prev.write_bytes(b"preview-mp4")
        try:
            st, _ = _asgi_request("GET", "/api/series/1/video")
            self.assertEqual(st, 200)
            self.assertEqual(Path(main.series_video(1, preview=False).path).read_bytes(), b"regular-mp4")
            st_p, _ = _asgi_request("GET", "/api/series/1/video?preview=1")
            self.assertEqual(st_p, 200)
            self.assertEqual(Path(main.series_video(1, preview=True).path).read_bytes(), b"preview-mp4")
        finally:
            for p in (reg, test_copy, prev):
                p.unlink(missing_ok=True)

    def test_round4_preview_aside_missing_file_raises_and_test_copy_cleanup(self):
        from datetime import timedelta
        yt_acc, _ = make_post("youtube")
        s = series_scheduler.get(1) | {"account_ids": [yt_acc]}
        out = series_scheduler.output_dir(s)
        out.mkdir(parents=True, exist_ok=True)
        day = date(2026, 12, 29)
        vid = out / f"{series_scheduler.VIDEO_PREFIX}-{day}.mp4"
        sheet = out / f"{series_scheduler.VIDEO_PREFIX}-{day}-youtube.txt"
        vid.write_bytes(b"orig")
        sheet.write_text("TÍTULO\nR4\n\nDESCRIPCIÓN\nDesc\n", encoding="utf-8")
        publish_at = datetime.now(ZoneInfo(s["timezone"])) + timedelta(hours=1)
        pid = db.x(
            "INSERT INTO posts(video_path, title, scheduled_at, created_at, series_id) VALUES(?,?,?,?,?)",
            (str(vid), "Queued", publish_at.timestamp(), time.time(), s["id"]),
        )
        orig_gen = series_scheduler._generate
        series_scheduler._generate = lambda *a, **kw: None  # produces no MP4
        try:
            series_scheduler.run_series(1, threading.Event(), day=day, publish_at=publish_at, queue=False, test=False)
            updated = series_scheduler.get(1)
            self.assertEqual(updated["status"], "error")
            self.assertIn("MP4", updated["message"])
        finally:
            series_scheduler._generate = orig_gen
            db.x("DELETE FROM posts WHERE id=?", (pid,))
            series_scheduler._status(1, "paused", "")

        # Partial test copy unlinked when chmod fails
        orig_chmod = series_scheduler.os.chmod
        def fail_chmod(p, mode, *a, **kw):
            if "-test-" in str(p):
                raise OSError("chmod failed")
            return orig_chmod(p, mode, *a, **kw)
        series_scheduler.os.chmod = fail_chmod
        before = set(out.glob(f"{series_scheduler.VIDEO_PREFIX}-{day}-test-*.mp4"))
        try:
            with self.assertRaises(OSError):
                series_scheduler._queue_video(day, publish_at, s, test=True)
        finally:
            series_scheduler.os.chmod = orig_chmod
            vid.unlink(missing_ok=True)
            sheet.unlink(missing_ok=True)
        self.assertEqual(before, set(out.glob(f"{series_scheduler.VIDEO_PREFIX}-{day}-test-*.mp4")))

    def test_round4_tiktok_refresh_preserves_scopes_and_worker_continues(self):
        tt_acc, _ = make_post("tiktok")
        db.update(
            "accounts", tt_acc,
            access_token="old_a", refresh_token="old_r",
            scopes="video.upload,user.info.basic",
            token_expires_at=0, refresh_expires_at=time.time() + 100, synced_at=0, enabled=1, status="ok",
        )
        acc = db.one("SELECT * FROM accounts WHERE id=?", (tt_acc,))
        orig_req = tiktok._token_request
        tiktok._token_request = lambda data: {
            "access_token": "new_a", "refresh_token": "new_r",
            "expires_in": 3600, "refresh_expires_in": 86400 * 365, "scope": "",
        }
        try:
            tiktok.refresh(acc)
        finally:
            tiktok._token_request = orig_req
        self.assertEqual(acc["scopes"], "video.upload,user.info.basic")
        self.assertEqual(db.one("SELECT scopes FROM accounts WHERE id=?", (tt_acc,))["scopes"], "video.upload,user.info.basic")

        # Update with non-empty scope updates both DB and in-memory dict
        tiktok._token_request = lambda data: {
            "access_token": "new_a2", "refresh_token": "new_r2",
            "expires_in": 3600, "refresh_expires_in": 86400 * 365, "scope": "video.publish",
        }
        try:
            tiktok.refresh(acc)
        finally:
            tiktok._token_request = orig_req
        self.assertEqual(acc["scopes"], "video.publish")
        self.assertEqual(db.one("SELECT scopes FROM accounts WHERE id=?", (tt_acc,))["scopes"], "video.publish")

        # worker.maintenance continues after transient refresh error (does not sync_account on same tick)
        db.update("accounts", tt_acc, refresh_expires_at=time.time() + 100, synced_at=0)
        synced = []
        orig_sync = worker.sync_account
        orig_ref = worker.tiktok.refresh
        orig_chk = worker.check_youtube_published
        worker.sync_account = lambda a: synced.append(a["id"])
        worker.tiktok.refresh = lambda a: (_ for _ in ()).throw(RuntimeError("temp network"))
        worker.check_youtube_published = lambda now=None: None
        try:
            worker.maintenance()
        finally:
            worker.sync_account = orig_sync
            worker.tiktok.refresh = orig_ref
            worker.check_youtube_published = orig_chk
        self.assertNotIn(tt_acc, synced)

    def test_round4_youtube_publish_at_threshold_consistency(self):
        from app import youtube
        _, tid = make_post("youtube")
        post_id = db.one("SELECT post_id FROM targets WHERE id=?", (tid,))["post_id"]
        # publish_at only 60s in the future (< PUBLISH_AT_MIN_LEAD=120) must NOT set scheduled note
        db.update("posts", post_id, options=json.dumps({"yt_publish_at": time.time() + 60}))
        orig_up = worker.youtube.upload
        orig_thumb = worker.apply_thumbnail
        worker.youtube.upload = lambda *a: ("vid_60", "https://youtube.com/shorts/vid_60")
        worker.apply_thumbnail = lambda _tid: True
        try:
            worker.process(tid)
        finally:
            worker.youtube.upload = orig_up
            worker.apply_thumbnail = orig_thumb
        t = db.one("SELECT error FROM targets WHERE id=?", (tid,))
        self.assertIsNone(t["error"])
        self.assertEqual(youtube.PUBLISH_AT_MIN_LEAD, 120)

    def test_round4_input_validation_and_backup_cross_site(self):
        hdrs = {"content-type": "application/json", "x-autoshorts": "1"}
        acc, _ = make_post("youtube")

        # patch_account: 404 missing, language validation, enabled validation
        st_404, _ = _asgi_request("PATCH", "/api/accounts/999999", headers=hdrs, body=json.dumps({"name": "x"}).encode())
        self.assertEqual(st_404, 404)
        for bad in ({"language": "zz"}, {"language": 123}, {"enabled": 2}, {"enabled": "yes"}, {"enabled": None}):
            st, _ = _asgi_request("PATCH", f"/api/accounts/{acc}", headers=hdrs, body=json.dumps(bad).encode())
            self.assertEqual(st, 400, bad)
        st_ok, _ = _asgi_request("PATCH", f"/api/accounts/{acc}", headers=hdrs, body=json.dumps({"language": "ES", "enabled": True}).encode())
        self.assertEqual(st_ok, 200)
        self.assertEqual(db.one("SELECT language, enabled FROM accounts WHERE id=?", (acc,)), {"language": "es", "enabled": 1})

        # save_settings: reject None/dict/list on non-secret, reject dict/list on secret
        for bad_s in (
            {"slots": None},
            {"slots": ["09:00"]},
            {"app_link": {"url": "x"}},
            {"youtube_client_secret": ["secret"]},
            {"meta_app_secret": {"k": "v"}},
        ):
            st, _ = _asgi_request("POST", "/api/settings", headers=hdrs, body=json.dumps(bad_s).encode())
            self.assertEqual(st, 400, bad_s)

        # save_template: reject id=0, id=False, id="", and dict/list fields
        for bad_tpl in (
            {"id": 0, "name": "T"},
            {"id": False, "name": "T"},
            {"id": "", "name": "T"},
            {"id": -1, "name": "T"},
            {"name": ["bad"]},
            {"title": {"bad": 1}},
        ):
            st, _ = _asgi_request("POST", "/api/templates", headers=hdrs, body=json.dumps(bad_tpl).encode())
            self.assertEqual(st, 400, bad_tpl)

        # series_config: reject dict/list strings, reject non-dict options/content, safe voice_reference
        cur = series_scheduler.get(1)
        for bad_sc in (
            {"name": ["x"]},
            {"timezone": {"a": 1}},
            {"options": None},
            {"options": "bad"},
            {"content": None},
            {"content": ["bad"]},
        ):
            with self.assertRaises(ValueError, msg=str(bad_sc)):
                series_config.validate_series(bad_sc, cur)
        gen_opts = series_config.generation_options(cur | {"content": cur["content"] | {"voice_reference": "../../etc/passwd"}})
        self.assertEqual(gen_opts["voice_reference"], "")

        # GET /api/backup rejects sec-fetch-site: cross-site
        st_b, _ = _asgi_request("GET", "/api/backup", headers={"sec-fetch-site": "cross-site"})
        self.assertEqual(st_b, 403)

    def test_round4_worker_delete_after_days_handles_oserror_and_app_js_guard(self):
        # Worker delete_after_days handles OSError gracefully without crashing maintenance
        old_vid = db.VIDEOS_DIR / "old-r4.mp4"
        old_vid.write_bytes(b"old")
        pid = db.x(
            "INSERT INTO posts(video_path, title, scheduled_at, created_at) VALUES(?,?,?,?)",
            (str(old_vid), "Old", time.time() - 40 * 86400, time.time() - 40 * 86400),
        )
        orig_days = db.setting("delete_after_days")
        db.set_settings({"delete_after_days": "1"})
        orig_check, orig_sync, orig_unlink = worker.check_youtube_published, worker.sync_account, Path.unlink
        worker.check_youtube_published = lambda now=None: None
        worker.sync_account = lambda a: False
        def fail_unlink(self, *a, **kw):
            if self.name == "old-r4.mp4":
                raise PermissionError("denied")
            return orig_unlink(self, *a, **kw)
        Path.unlink = fail_unlink
        try:
            worker.maintenance()
        finally:
            Path.unlink = orig_unlink
            worker.check_youtube_published = orig_check
            worker.sync_account = orig_sync
            db.set_settings({"delete_after_days": orig_days})
            old_vid.unlink(missing_ok=True)
            db.x("DELETE FROM posts WHERE id=?", (pid,))

        js = (Path(main.STATIC) / "app.js").read_text(encoding="utf-8")
        self.assertIn("setTimeout(() => {\n      if (uploading) return;", js)
        self.assertIn("preview=1&t=", js)

    def test_round5_redaction_linear_time_and_schemes_and_unclosed(self):
        import time as _t

        # Linear-time ReDoS defense: large hostile inputs complete in << 50ms
        for payload in (
            'client_secret="' + "a" * 1000,
            'client_secret="' + '\\"' * 500,
            'client_secret="' + "\\\\" * 500,
            'client_secret=\\"' + "a" * 1000,
            'client_secret=\\"' + "\\\\\\\"" * 300,
            'Authorization: Digest ' + 'a="b", ' * 300,
        ):
            t0 = _t.perf_counter()
            app_secrets.redact(payload)
            elapsed_ms = (_t.perf_counter() - t0) * 1000
            self.assertLess(elapsed_ms, 50.0, f"redact took {elapsed_ms:.1f}ms on len={len(payload)}")

        # Escaped backslash before closing quote preserves following text
        self.assertEqual(
            app_secrets.redact('client_secret="abc\\\\" next_ok=1'),
            'client_secret="[REDACTED]" next_ok=1',
        )

        # Double-encoded JSON with escaped quotes and trailing literal backslash
        dbl = '{\\"refresh_token\\":\\"a \\\\\\"b\\\\\\" c\\", \\"other\\":\\"ok\\"}'
        red_dbl = app_secrets.redact(dbl)
        self.assertEqual(red_dbl, '{\\"refresh_token\\":\\"[REDACTED]\\", \\"other\\":\\"ok\\"}')
        dbl_bs = '{\\"refresh_token\\":\\"abc\\\\\\\\\\", \\"other\\":\\"ok\\"}'
        self.assertEqual(
            app_secrets.redact(dbl_bs),
            '{\\"refresh_token\\":\\"[REDACTED]\\", \\"other\\":\\"ok\\"}',
        )

        # Unclosed quotes redact through EOL / EOS without eating next line
        self.assertEqual(app_secrets.redact('client_secret="unclosed_tok'), 'client_secret="[REDACTED]"')
        self.assertEqual(
            app_secrets.redact('client_secret="unclosed_tok\nsafe_line=yes'),
            'client_secret="[REDACTED]"\nsafe_line=yes',
        )

        # All Authorization schemes redacted while ordinary prose stays intact
        auth_cases = [
            ("Authorization: Bearer eyJabc.def.ghi", ("eyJabc.def.ghi",)),
            ("Authorization: OAuth otok_xyz", ("otok_xyz",)),
            ("Authorization: Basic dXNlcjpwYXNz", ("dXNlcjpwYXNz",)),
            ("Authorization: Token tkn_secret_999", ("tkn_secret_999",)),
            (
                'Authorization: Digest username="alice", realm="r,1", response="deadbeef123"',
                ("alice", "deadbeef123"),
            ),
            (
                "Authorization: AWS4-HMAC-SHA256 Credential=AKIA123/20261227/us-east-1/s3/aws4_request, "
                "SignedHeaders=host;x-amz-date, Signature=sig999fff",
                ("AKIA123", "sig999fff"),
            ),
            ("Authorization: CustomAuth secret_xyz", ("secret_xyz",)),
        ]
        for raw, leaks in auth_cases:
            red = app_secrets.redact(raw)
            self.assertIn("Authorization:", red)
            self.assertIn("[REDACTED]", red)
            for leak in leaks:
                self.assertNotIn(leak, red, raw)

        prose = "Basic info about OAuth flow stays intact. status code: 400 error code 190"
        self.assertEqual(app_secrets.redact(prose), prose)

        # status() must reject symlinks before is_file()/stat()
        sym_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, sym_dir, ignore_errors=True)
        real_key = sym_dir / "real.key"
        real_key.write_bytes(Fernet.generate_key() + b"\n")
        os.chmod(real_key, 0o600)
        (sym_dir / app_secrets.KEY_FILENAME).symlink_to(real_key)
        st = app_secrets.status(sym_dir)
        self.assertFalse(st["key_file_present"])
        self.assertIsNone(st["key_file_mode_ok"])

    def test_round5_run_series_test_isolated_temp_dir(self):
        from datetime import datetime as _dt, timedelta, timezone as _tz
        yt_acc, _ = make_post("youtube")
        s = series_scheduler.get(1)
        now_utc = _dt.now(_tz.utc)
        day = now_utc.date()
        publish_at = now_utc + timedelta(minutes=8)
        db.update("series", 1, account_ids=json.dumps([yt_acc]), enabled=1)
        out = series_scheduler.output_dir(s)
        out.mkdir(parents=True, exist_ok=True)
        reg_vid = out / f"{series_scheduler.VIDEO_PREFIX}-{day}.mp4"
        reg_sheet = out / f"{series_scheduler.VIDEO_PREFIX}-{day}-youtube.txt"
        reg_vid.write_bytes(b"ORIGINAL-DAY-VIDEO")
        reg_sheet.write_text("TÍTULO\nOriginal\nDESCRIPCIÓN\nDesc original\n", encoding="utf-8")
        pid = db.x(
            "INSERT INTO posts(series_id, video_path, title, scheduled_at, created_at) VALUES(?,?,?,?,?)",
            (1, str(reg_vid), "Original", publish_at.timestamp(), time.time()),
        )
        orig_gen = series_scheduler._generate
        seen_out_dirs = []

        def fake_gen(d, sr, stop, pt, out_dir=None):
            seen_out_dirs.append(out_dir)
            assert out_dir is not None and out_dir.name.startswith(".test-")
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / f"{series_scheduler.VIDEO_PREFIX}-{d}.mp4").write_bytes(b"TEST-TEMP-VIDEO")
            (out_dir / f"{series_scheduler.VIDEO_PREFIX}-{d}-youtube.txt").write_text(
                "TÍTULO\nPrueba\nDESCRIPCIÓN\nDesc prueba\n", encoding="utf-8"
            )

        series_scheduler._generate = fake_gen
        test_post_ids = []
        try:
            series_scheduler.run_series(1, threading.Event(), day=day, publish_at=publish_at, queue=True, test=True)
            self.assertEqual(len(seen_out_dirs), 1)
            self.assertFalse(seen_out_dirs[0].exists(), ".test-<hex> dir should be cleaned up")
            self.assertEqual(reg_vid.read_bytes(), b"ORIGINAL-DAY-VIDEO")
            self.assertIn("Original", reg_sheet.read_text(encoding="utf-8"))
            tp = db.one("SELECT id, video_path, title FROM posts WHERE title='Prueba' ORDER BY id DESC LIMIT 1")
            self.assertIsNotNone(tp)
            test_post_ids.append(tp["id"])
            tp_path = Path(tp["video_path"])
            self.assertTrue(tp_path.is_file())
            self.assertIn(f"{series_scheduler.VIDEO_PREFIX}-{day}-test-", tp_path.name)
            self.assertEqual(tp_path.read_bytes(), b"TEST-TEMP-VIDEO")
            self.assertEqual(tp_path.stat().st_mode & 0o777, 0o600)
            tp_path.unlink(missing_ok=True)
        finally:
            series_scheduler._generate = orig_gen
            reg_vid.unlink(missing_ok=True)
            reg_sheet.unlink(missing_ok=True)
            db.x("DELETE FROM posts WHERE id=?", (pid,))
            for tpid in test_post_ids:
                db.x("DELETE FROM posts WHERE id=?", (tpid,))
            series_scheduler._status(1, "paused", "")

    def test_round5_series_video_preview_mtime_tiebreak_and_sheet_regex(self):
        s = series_scheduler.get(1)
        out = series_scheduler.output_dir(s)
        out.mkdir(parents=True, exist_ok=True)
        prefix = series_scheduler.VIDEO_PREFIX
        reg = out / f"{prefix}-2035-06-01.mp4"
        prev = out / f"{prefix}-2035-06-01-preview.mp4"
        bad_sheet = out / f"{prefix}-9999-zz-zz-youtube.txt"
        good_sheet = out / f"{prefix}-2035-06-01-youtube.txt"
        reg.write_bytes(b"REGULAR-NEWER")
        prev.write_bytes(b"PREVIEW-OLDER")
        bad_sheet.write_text("TÍTULO\nBad\nDESCRIPCIÓN\nBad\n", encoding="utf-8")
        good_sheet.write_text("TÍTULO\nGood\nDESCRIPCIÓN\nGood\n", encoding="utf-8")
        try:
            os.utime(prev, (1_700_000_000, 1_700_000_000))
            os.utime(reg, (1_700_000_100, 1_700_000_100))
            st, _ = _asgi_request("GET", "/api/series/1/video?preview=1")
            self.assertEqual(st, 200)
            self.assertEqual(Path(main.series_video(1, preview=True).path).read_bytes(), b"REGULAR-NEWER")

            # Now make preview newer than regular on the same date
            os.utime(prev, (1_700_000_200, 1_700_000_200))
            st2, _ = _asgi_request("GET", "/api/series/1/video?preview=1")
            self.assertEqual(st2, 200)
            self.assertEqual(Path(main.series_video(1, preview=True).path).read_bytes(), b"PREVIEW-OLDER")

            # series_sheet ignores non-YYYY-MM-DD filenames
            sh_st, sh_raw = _asgi_request("GET", "/api/series/1/sheet")
            self.assertEqual(sh_st, 200)
            sh_data = json.loads(sh_raw)
            self.assertEqual(sh_data.get("date"), "2035-06-01")
            self.assertEqual(sh_data.get("TÍTULO"), "Good")
        finally:
            for p in (reg, prev, bad_sheet, good_sheet):
                p.unlink(missing_ok=True)

    def test_round5_worker_maintenance_no_fake_delete_log(self):
        ghost = db.VIDEOS_DIR / "already-gone-r5.mp4"
        ghost.unlink(missing_ok=True)
        pid = db.x(
            "INSERT INTO posts(video_path, title, scheduled_at, created_at) VALUES(?,?,?,?)",
            (str(ghost), "Ghost", time.time() - 40 * 86400, time.time() - 40 * 86400),
        )
        orig_days = db.setting("delete_after_days")
        db.set_settings({"delete_after_days": "1"})
        orig_check, orig_sync = worker.check_youtube_published, worker.sync_account
        worker.check_youtube_published = lambda now=None: None
        worker.sync_account = lambda a: False
        try:
            db.x("DELETE FROM logs WHERE post_id=?", (pid,))
            worker.maintenance()
            logs = db.q("SELECT msg FROM logs WHERE post_id=?", (pid,))
            self.assertEqual(logs, [])
        finally:
            worker.check_youtube_published = orig_check
            worker.sync_account = orig_sync
            db.set_settings({"delete_after_days": orig_days})
            db.x("DELETE FROM posts WHERE id=?", (pid,))

    def test_round5_retry_target_clears_resume_and_youtube_bad_resume(self):
        from app import youtube
        hdrs = {"x-autoshorts": "1"}
        _, tid = make_post("youtube")
        db.update("targets", tid, status="error", resume="https://www.googleapis.com/upload/stale", error="boom")
        st, _ = _asgi_request("POST", f"/api/targets/{tid}/retry", headers=hdrs)
        self.assertEqual(st, 200)
        row = db.one("SELECT status, resume FROM targets WHERE id=?", (tid,))
        self.assertEqual(row["status"], "pending")
        self.assertIsNone(row["resume"])

        # Poisoned resume URL in youtube.upload() clears resume and starts fresh from byte 0
        t, post, acc = worker._load(tid)
        db.update("targets", tid, resume="https://www.googleapis.com:99999/upload/bad")
        t = t | {"resume": "https://www.googleapis.com:99999/upload/bad"}
        calls = []

        class Resp:
            def __init__(self, code, headers=None, data=None):
                self.status_code = code
                self.headers = headers or {}
                self._data = data or {}
                self.text = ""

            def json(self):
                return self._data

        class FakeSession:
            def post(self, url, **kw):
                calls.append(("POST", url, kw.get("allow_redirects")))
                return Resp(200, headers={"Location": "https://www.googleapis.com/upload/fresh"})

            def put(self, url, **kw):
                calls.append(("PUT", url, kw.get("allow_redirects")))
                return Resp(200, data={"id": "fresh_vid"})

        orig_s, orig_tok = youtube.session, youtube.access_token
        youtube.session, youtube.access_token = (lambda: FakeSession()), (lambda a: "tok")
        try:
            vid, _ = youtube.upload(acc, post, t, lambda f: None)
        finally:
            youtube.session, youtube.access_token = orig_s, orig_tok
        self.assertEqual(vid, "fresh_vid")
        self.assertEqual(calls[0], ("POST", youtube.UPLOAD, False))
        self.assertEqual(calls[1], ("PUT", "https://www.googleapis.com/upload/fresh", False))
        self.assertIsNone(db.one("SELECT resume FROM targets WHERE id=?", (tid,))["resume"])

    def test_round5_overflow_ids_and_validation_cleanups(self):
        hdrs = {"content-type": "application/json", "x-autoshorts": "1"}
        huge = 10**25

        # save_template: huge ID, null/empty/whitespace name
        for bad_tpl in (
            {"id": huge, "name": "T"},
            {"name": None},
            {"name": ""},
            {"name": "   "},
            {"title": "no name"},
        ):
            st, _ = _asgi_request("POST", "/api/templates", headers=hdrs, body=json.dumps(bad_tpl).encode())
            self.assertEqual(st, 400, bad_tpl)

        # patch_post: 404 missing, options merged not clobbered
        st_404, _ = _asgi_request("PATCH", "/api/posts/999999", headers=hdrs, body=json.dumps({"title": "x"}).encode())
        self.assertEqual(st_404, 404)
        _, tid = make_post("youtube")
        post_id = db.one("SELECT post_id FROM targets WHERE id=?", (tid,))["post_id"]
        db.update("posts", post_id, options=json.dumps({"thumb_at": "3.5", "yt_privacy": "unlisted"}))
        st_m, _ = _asgi_request(
            "PATCH", f"/api/posts/{post_id}", headers=hdrs, body=json.dumps({"options": {"yt_kids": True}}).encode()
        )
        self.assertEqual(st_m, 200)
        opts = db.loads(db.one("SELECT options FROM posts WHERE id=?", (post_id,))["options"])
        self.assertEqual(opts, {"thumb_at": "3.5", "yt_privacy": "unlisted", "yt_kids": True})

        # series ID overflow, copy_from overflow, Formatter spec/conversion, bools, null account_ids
        st_cs, _ = _asgi_request(
            "POST", "/api/series", headers=hdrs, body=json.dumps({"name": "S", "copy_from": huge}).encode()
        )
        self.assertEqual(st_cs, 400)
        st_ps, _ = _asgi_request(
            "PATCH", f"/api/series/{huge}", headers=hdrs, body=json.dumps({"name": "S"}).encode()
        )
        self.assertEqual(st_ps, 400)

        cur = series_scheduler.get(1)
        for bad_sc in (
            {"account_ids": [huge]},
            {"account_ids": [True]},
            {"account_ids": None},
            {"weekdays": [True]},
            {"content": {"title_template": "{topic:100000000}"}},
            {"content": {"title_template": "{topic!r}"}},
        ):
            with self.assertRaises(ValueError, msg=str(bad_sc)):
                series_config.validate_series(bad_sc, cur)

        # transcripcion.txt symlink outside REFERENCE_DIR is ignored
        ref_dir = Path(tempfile.mkdtemp())
        outside = Path(tempfile.mkdtemp()) / "secret.txt"
        self.addCleanup(shutil.rmtree, ref_dir, ignore_errors=True)
        self.addCleanup(shutil.rmtree, outside.parent, ignore_errors=True)
        outside.write_text("LEAKED_TRANSCRIPT", encoding="utf-8")
        (ref_dir / "transcripcion.txt").symlink_to(outside)
        orig_ref = series_config.REFERENCE_DIR
        series_config.REFERENCE_DIR = ref_dir
        try:
            self.assertEqual(series_config.list_references()["default_transcript"], "")
            self.assertEqual(series_config.generation_options(cur | {"content": cur["content"] | {"voice_transcript": ""}})["voice_transcript"], "")
        finally:
            series_config.REFERENCE_DIR = orig_ref

    def test_round5_url_control_chars_port_tiktok_meta_skip_and_frontend(self):
        import subprocess
        from app import youtube

        # Control chars / whitespace rejected before urlparse()
        for bad_url in (
            "https://www.googleapis.com/upload\nX: y",
            "https://www.googleapis.com/\tupload",
            "https://www.googleapis.com/up load",
            "https://www.googleapis.com/upload\x00",
            "https://www.googleapis.com/upload\x7f",
        ):
            with self.assertRaises(PermanentError, msg=repr(bad_url)):
                youtube._validate_upload_url(bad_url, "YouTube")

        for bad_meta in (
            "https://rupload.facebook.com/\nupload",
            "https://rupload.facebook.com/\tupload",
            "https://rupload.facebook.com/up load",
        ):
            with self.assertRaises(PermanentError, msg=repr(bad_meta)):
                meta.rupload(bad_meta, "tok", str(db.DB_PATH), 0, lambda f: None, "test")

        _, tt_tid = make_post("tiktok")
        _, tt_post, tt_acc = worker._load(tt_tid)
        orig_tt_tok, orig_tt_ci, orig_tt_post = tiktok.access_token, tiktok.creator_info, tiktok._post
        tiktok.access_token = lambda a: "tok"
        tiktok.creator_info = lambda t: {"privacy_level_options": ["SELF_ONLY"], "max_video_post_duration_sec": 60}
        self.addCleanup(setattr, tiktok, "access_token", orig_tt_tok)
        self.addCleanup(setattr, tiktok, "creator_info", orig_tt_ci)
        self.addCleanup(setattr, tiktok, "_post", orig_tt_post)
        for bad_tt in ("https://open-upload.tiktokapis.com/\tupload", "https://open-upload.tiktokapis.com/a b"):
            tiktok._post = lambda *a, u=bad_tt, **kw: {"upload_url": u, "publish_id": "p1"}
            with self.assertRaises(PermanentError, msg=repr(bad_tt)):
                tiktok.upload(tt_acc, tt_post | {"options": json.dumps({"tt_privacy": "SELF_ONLY"})}, {"id": tt_tid}, lambda f: None)

        hdrs = {"content-type": "application/json", "x-autoshorts": "1"}
        for bad_pub in ("https://example.com/\tfoo", "https://example.com/a\nb", "https://example.com/a b"):
            st, _ = _asgi_request("POST", "/api/settings", headers=hdrs, body=json.dumps({"public_url": bad_pub}).encode())
            self.assertEqual(st, 400, repr(bad_pub))

        # AUTOSHORTS_PORT parsing
        self.assertEqual(main._parse_port(None), 8790)
        self.assertEqual(main._parse_port(""), 8790)
        self.assertEqual(main._parse_port("   "), 8790)
        self.assertEqual(main._parse_port("9001"), 9001)
        for bad_port in ("0", "65536", "-1", "abc"):
            with self.assertRaises(ValueError, msg=bad_port):
                main._parse_port(bad_port)

        # tiktok._check handles non-dict JSON list cleanly
        class ListResp:
            status_code = 200
            text = "[]"

            def json(self):
                return []

        with self.assertRaises(RuntimeError):
            tiktok._check(ListResp(), "test list")

        # instagram/facebook skip meta.rupload() when offset >= size
        _, ig_tid = make_post("instagram")
        ig_t, ig_post, ig_acc = worker._load(ig_tid)
        ig_size = Path(ig_post["video_path"]).stat().st_size
        _, fb_tid = make_post("facebook")
        fb_t, fb_post, fb_acc = worker._load(fb_tid)
        fb_size = Path(fb_post["video_path"]).stat().st_size
        rupload_called = []
        ig_prog, fb_prog = [], []
        orig_get, orig_post, orig_rup = meta.get, meta.post, meta.rupload
        meta.rupload = lambda *a, **kw: rupload_called.append(a)
        meta.post = lambda *a, **kw: {"ok": True}
        try:
            meta.get = lambda *a, **kw: {"video_status": {"uploading_phase": {"bytes_transferred": ig_size}}}
            instagram.upload(ig_acc, ig_post, ig_t | {"resume": json.dumps({"id": "ig9"})}, ig_prog.append)
            meta.get = lambda *a, **kw: {"status": {"uploading_phase": {"bytes_transferred": fb_size}}}
            facebook.upload(
                fb_acc, fb_post | {"duration": 10},
                fb_t | {"resume": json.dumps({"video_id": "fb9", "upload_url": "https://rupload.facebook.com/video-upload/v26.0/fb9"})},
                fb_prog.append,
            )
        finally:
            meta.get, meta.post, meta.rupload = orig_get, orig_post, orig_rup
        self.assertEqual(rupload_called, [])
        self.assertEqual(ig_prog, [1.0])
        self.assertEqual(fb_prog, [1.0])

        # app.js checks
        js = (Path(main.STATIC) / "app.js").read_text(encoding="utf-8")
        self.assertIn("let chosen = currentThumb;", js)
        self.assertIn('value="MUTUAL_FOLLOW_FRIENDS"', js)

        # install.sh inline comment, trailing whitespace, and IPv6 bracket handling
        sh_path = Path(main.__file__).resolve().parents[1] / "install.sh"
        if sh_path.is_file():
            sh = sh_path.read_text(encoding="utf-8")
            self.assertIn("_strip_env_val()", sh)
            self.assertIn('if [[ "${HEALTH_HOST}" == \\[*\\] ]]; then', sh)
            # Execute extracted _strip_env_val directly in bash
            func_start = sh.index("  _strip_env_val() {")
            func_end = sh.index("\n  }", func_start) + 4
            helper = sh[func_start:func_end]
            probe = subprocess.run(
                [
                    "bash", "-c",
                    helper
                    + '\necho "1=$(_strip_env_val \'8080 # comment\')"'
                    + '\necho "2=$(_strip_env_val \'"8081" # comment\')"'
                    + '\necho "3=$(_strip_env_val "\'8082\'   ")"'
                    + '\necho "4=$(_strip_env_val \'[::1]   \')"',
                ],
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(probe.stdout.strip().splitlines(), ["1=8080", "2=8081", "3=8082", "4=[::1]"])

    def test_round6_redirect_rejection_across_http_helpers(self):
        from app import common, youtube

        class FakeResp:
            def __init__(self, status_code, text="", json_data=None, headers=None):
                self.status_code = status_code
                self.text = text
                self._json = json_data
                self.headers = headers or {}

            def json(self):
                if isinstance(self._json, Exception):
                    raise self._json
                return self._json

        for code in (301, 302, 303, 307, 308):
            with self.assertRaisesRegex(RuntimeError, f"Redirección inesperada \\({code}\\)"):
                common.raise_for(FakeResp(code, "redir"), "op")
            with self.assertRaisesRegex(RuntimeError, f"Redirección inesperada \\({code}\\)"):
                meta.check(FakeResp(code, json_data={"data": []}), "meta op")
            with self.assertRaisesRegex(RuntimeError, f"Redirección inesperada \\({code}\\)"):
                tiktok._check(FakeResp(code, json_data={"error": {"code": "ok"}}), "tt op")

        # youtube.upload(): reject 302 / missing Location on init POST; keep 308 on PUT; reject 302 / missing id on PUT
        acc_id, tid = make_post("youtube")
        db.update("accounts", acc_id, access_token="ya", token_expires_at=time.time() + 3600)
        t, post, acc = worker._load(tid)

        class FakeSess:
            def __init__(self, post_resp, put_resps):
                self.post_resp = post_resp
                self.put_resps = list(put_resps)

            def post(self, *a, **kw):
                return self.post_resp

            def put(self, *a, **kw):
                return self.put_resps.pop(0)

        orig_sess = youtube.session
        try:
            youtube.session = lambda: FakeSess(FakeResp(302, headers={"Location": "https://evil.example"}), [])
            with self.assertRaisesRegex(RuntimeError, r"Redirección inesperada \(302\)"):
                youtube.upload(acc, post, t, lambda _: None)

            youtube.session = lambda: FakeSess(FakeResp(200, headers={}), [])
            with self.assertRaisesRegex(RuntimeError, "Location"):
                youtube.upload(acc, post, t, lambda _: None)

            upload_url = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=abc"
            youtube.session = lambda: FakeSess(
                FakeResp(200, headers={"Location": upload_url}),
                [FakeResp(302, headers={"Location": "https://evil.example"})],
            )
            with self.assertRaisesRegex(RuntimeError, r"Redirección inesperada \(302\)"):
                youtube.upload(acc, post, t, lambda _: None)

            # 308 followed by 200 without id fails cleanly
            youtube.session = lambda: FakeSess(
                FakeResp(200, headers={"Location": upload_url}),
                [
                    FakeResp(308, headers={"Range": "bytes=0-199"}),
                    FakeResp(200, json_data={}),
                ],
            )
            with self.assertRaisesRegex(RuntimeError, "sin id"):
                youtube.upload(acc, post, t | {"resume": None}, lambda _: None)

            # 308 followed by 200 with valid id succeeds
            progress_vals = []
            youtube.session = lambda: FakeSess(
                FakeResp(200, headers={"Location": upload_url}),
                [
                    FakeResp(308, headers={"Range": "bytes=0-499"}),
                    FakeResp(200, json_data={"id": "vid_ok_6"}),
                ],
            )
            vid, url = youtube.upload(acc, post, t | {"resume": None}, progress_vals.append)
            self.assertEqual(vid, "vid_ok_6")
            self.assertIn("vid_ok_6", url)
            self.assertEqual(progress_vals, [0.5])

            # set_thumbnail keeps 307 special handling
            img = db.DATA_DIR / "thumbs" / "r6.jpg"
            img.parent.mkdir(parents=True, exist_ok=True)
            img.write_bytes(b"\xff\xd8\xff")
            youtube.session = lambda: FakeSess(FakeResp(307, "verify"), [])
            with self.assertRaises(PermanentError):
                youtube.set_thumbnail(acc, "vid_ok_6", img)
            youtube.session = lambda: FakeSess(FakeResp(302, "redir"), [])
            with self.assertRaisesRegex(RuntimeError, r"Redirección inesperada \(302\)"):
                youtube.set_thumbnail(acc, "vid_ok_6", img)
        finally:
            youtube.session = orig_sess

    def test_round6_redaction_fixes(self):
        # [REDACTED] prefix bypass
        for raw, leak in (
            ("Authorization: [REDACTED]SUFFIX_SECRET", "SUFFIX_SECRET"),
            ("Authorization: Bearer [REDACTED]SUFFIX_TOK", "SUFFIX_TOK"),
            ("access_token=[REDACTED]EXTRA_KV", "EXTRA_KV"),
            ("Bearer [REDACTED]MORE_BEARER", "MORE_BEARER"),
        ):
            red = app_secrets.redact(raw)
            self.assertNotIn(leak, red, f"Leaked {leak!r} in {red!r}")

        # Exact [REDACTED] with valid delimiters stays intact
        self.assertEqual(app_secrets.redact("access_token=[REDACTED], ok=1"), "access_token=[REDACTED], ok=1")
        self.assertEqual(app_secrets.redact("Bearer [REDACTED]"), "Bearer [REDACTED]")

        # No newline crossing in _REDACT_TOKEN_RE
        nl_auth = app_secrets.redact("Authorization: \nnext=1")
        self.assertIn("next=1", nl_auth)
        nl_kv = app_secrets.redact("access_token=\nnext=1")
        self.assertIn("next=1", nl_kv)

        # Authorization kv-params without scheme (with spaces around =)
        kv_auth = app_secrets.redact('Authorization: realm=test, response="super_secret_resp"')
        self.assertNotIn("super_secret_resp", kv_auth)
        kv_auth_sp = app_secrets.redact('Authorization: realm = "test", response = super_secret_resp2')
        self.assertNotIn("super_secret_resp2", kv_auth_sp)

        # Unicode Bearer token redaction
        uni = app_secrets.redact("Bearer tokéñ_secret_Ω123")
        self.assertNotIn("tokéñ_secret_Ω123", uni)
        self.assertNotIn("Ω123", uni)
        self.assertEqual(uni, "Bearer [REDACTED]")

    def test_round6_loads_dict_and_patch_post_and_template_null(self):
        for bad in ("[]", "123", '"str"', "null", "{bad", ""):
            self.assertEqual(db.loads_dict(bad), {})
        self.assertEqual(db.loads_dict('{"a": 1}'), {"a": 1})

        hdrs = {"content-type": "application/json", "x-autoshorts": "1"}
        # Non-dict stored JSON does not crash patch_post / accounts / _posts / meta._upsert / worker
        acc_id, tid = make_post("youtube")
        db.x("UPDATE accounts SET extra='[]', stats='123' WHERE id=?", (acc_id,))
        post_id = db.one("SELECT post_id FROM targets WHERE id=?", (tid,))["post_id"]
        db.x("UPDATE posts SET options='[\"bad\"]' WHERE id=?", (post_id,))

        st, _ = _asgi_request(
            "PATCH", f"/api/posts/{post_id}", headers=hdrs,
            body=json.dumps({"options": {"yt_privacy": "private", "keep": "yes"}}).encode(),
        )
        self.assertEqual(st, 200)
        opts = db.loads_dict(db.one("SELECT options FROM posts WHERE id=?", (post_id,))["options"])
        self.assertEqual(opts, {"yt_privacy": "private", "keep": "yes"})

        # patch_post pops null keys instead of storing null
        st2, _ = _asgi_request(
            "PATCH", f"/api/posts/{post_id}", headers=hdrs,
            body=json.dumps({"options": {"yt_privacy": None}}).encode(),
        )
        self.assertEqual(st2, 200)
        opts2 = db.loads_dict(db.one("SELECT options FROM posts WHERE id=?", (post_id,))["options"])
        self.assertNotIn("yt_privacy", opts2)
        self.assertEqual(opts2["keep"], "yes")

        # save_template stores "" instead of "None" for JSON null
        st_tpl, raw_tpl = _asgi_request(
            "POST", "/api/templates", headers=hdrs,
            body=json.dumps({"name": "NullTpl", "title": None, "description": None, "tags": None, "tiktok_caption": None}).encode(),
        )
        self.assertEqual(st_tpl, 200)
        tpl = db.one("SELECT * FROM templates WHERE id=?", (json.loads(raw_tpl)["id"],))
        for k in ("title", "description", "tags", "tiktok_caption"):
            self.assertEqual(tpl[k], "")

        # meta._upsert tolerates non-dict stored extra
        ext_id = db.one("SELECT external_id FROM accounts WHERE id=?", (acc_id,))["external_id"]
        meta._upsert("youtube", ext_id, "tok", {"name": "N"}, {"page_id": "p1"})
        extra = db.loads_dict(db.one("SELECT extra FROM accounts WHERE id=?", (acc_id,))["extra"])
        self.assertEqual(extra, {"page_id": "p1"})

        # _posts and accounts tolerate non-dict stored JSON
        db.x("UPDATE posts SET options='null' WHERE id=?", (post_id,))
        accs = main.accounts()
        target_acc = next(a for a in accs if a["id"] == acc_id)
        self.assertEqual(target_acc["stats"], {})
        self.assertEqual(target_acc["extra"], {"page_id": "p1"})
        listed = main._posts("WHERE id=?", (post_id,), "id")
        self.assertEqual(listed[0]["options"], {})

    def test_round6_youtube_query_offset_and_range_parsing(self):
        from app import youtube

        class FakeResp:
            def __init__(self, status_code, headers=None, json_data=None, text=""):
                self.status_code = status_code
                self.headers = headers or {}
                self._json = json_data
                self.text = text

            def json(self):
                if isinstance(self._json, Exception):
                    raise self._json
                return self._json

        class FakeSess:
            def __init__(self, resp):
                self.resp = resp

            def put(self, *a, **kw):
                return self.resp

        url = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=r6"
        self.assertIsNone(youtube._query_offset(FakeSess(FakeResp(404)), url, "t", 100))
        self.assertIsNone(youtube._query_offset(FakeSess(FakeResp(410)), url, "t", 100))
        with self.assertRaises(RuntimeError):
            youtube._query_offset(FakeSess(FakeResp(503, text="down")), url, "t", 100)
        with self.assertRaises(AuthError):
            youtube._query_offset(FakeSess(FakeResp(401, text="unauth")), url, "t", 100)
        with self.assertRaises(RuntimeError):
            youtube._query_offset(FakeSess(FakeResp(302, headers={"Location": "https://evil"})), url, "t", 100)
        with self.assertRaises(RuntimeError):
            youtube._query_offset(FakeSess(FakeResp(200, json_data={})), url, "t", 100)
        self.assertEqual(youtube._query_offset(FakeSess(FakeResp(200, json_data={"id": "done1"})), url, "t", 100), "done1")
        self.assertEqual(youtube._query_offset(FakeSess(FakeResp(308, headers={"Range": "bytes=0-99"})), url, "t", 1000), 100)
        self.assertEqual(youtube._query_offset(FakeSess(FakeResp(308, headers={"Range": "malformed"})), url, "t", 1000), 0)

    def test_round6_port_series_validation_scheduler_and_install(self):
        # _parse_port rejects underscores and non-ASCII digits
        for bad_port in ("8_000", "８０８０", "8080a", "0", "65536"):
            with self.assertRaises(ValueError):
                main._parse_port(bad_port)
        self.assertEqual(main._parse_port("8790"), 8790)

        # series_config rejects bool/int/float on string fields and bool/float on prepare_minutes
        cur = series_scheduler.get(1)
        for bad_val in (True, False, 123, 1.5):
            with self.assertRaises(ValueError):
                series_config.validate_series({"name": bad_val}, cur)
            with self.assertRaises(ValueError):
                series_config.validate_series({"content": {"hook_template": bad_val}}, cur)
        for bad_prep in (True, False, 30.5):
            with self.assertRaises(ValueError):
                series_config.validate_series({"prepare_minutes": bad_prep}, cur)

        # read_sheet handles CRLF cleanly
        crlf_sheet = Path(tempfile.gettempdir()) / f"r6-sheet-{time.time_ns()}.txt"
        try:
            crlf_sheet.write_bytes(b"T\xc3\x8dTULO\r\nHola\r\nDESCRIPCI\xc3\x93N\r\nLinea 1\r\nLinea 2\r\n")
            parsed = series_scheduler.read_sheet(crlf_sheet)
            self.assertEqual(parsed["TÍTULO"], "Hola")
            self.assertEqual(parsed["DESCRIPCIÓN"], "Linea 1\nLinea 2")
        finally:
            crlf_sheet.unlink(missing_ok=True)

        # series_scheduler test=True does not update last_attempt_at and sets status='queued'
        yt_acc, _ = make_post("youtube")
        db.update("accounts", yt_acc, enabled=1, status="ok")
        sid = db.x(
            "INSERT INTO series(name, kind, enabled, country, language, timezone, publish_time, prepare_minutes, "
            "weekdays, account_ids, options, content, status, last_attempt_at, created_at, updated_at) "
            "VALUES('R6Test', 'daily_series', 1, 'ES', 'es', 'Europe/Madrid', '09:00', 30, '0,1,2,3,4,5,6', "
            "?, '{}', '{}', 'waiting', 100.0, ?, ?)",
            (json.dumps([yt_acc]), time.time(), time.time()),
        )
        orig_gen = series_scheduler._generate

        def fake_gen(day, series, stop, publish_time, out_dir=None):
            d = out_dir or series_scheduler.output_dir(series)
            d.mkdir(parents=True, exist_ok=True)
            (d / f"{series_scheduler.VIDEO_PREFIX}-{day}.mp4").write_bytes(b"mp4data")
            (d / f"{series_scheduler.VIDEO_PREFIX}-{day}-youtube.txt").write_text(
                "TÍTULO\nTest Title\nDESCRIPCIÓN\nTest Desc\n", encoding="utf-8"
            )

        series_scheduler._generate = fake_gen
        try:
            series_scheduler.run_series(sid, threading.Event(), queue=False, test=True)
        finally:
            series_scheduler._generate = orig_gen
        s_after = series_scheduler.get(sid)
        self.assertEqual(s_after["last_attempt_at"], 100.0)
        self.assertEqual(s_after["status"], "queued")

        # series_video skips broken preview symlink when regular video exists
        out_dir = series_scheduler.output_dir(s_after)
        out_dir.mkdir(parents=True, exist_ok=True)
        reg = out_dir / f"{series_scheduler.VIDEO_PREFIX}-2026-12-27.mp4"
        reg.write_bytes(b"regular-mp4")
        broken_prev = out_dir / f"{series_scheduler.VIDEO_PREFIX}-2026-12-28-preview.mp4"
        if broken_prev.exists() or broken_prev.is_symlink():
            broken_prev.unlink()
        broken_prev.symlink_to("/nonexistent/r6-missing-preview.mp4")
        st_vid, _ = _asgi_request("GET", f"/api/series/{sid}/video?preview=1")
        self.assertEqual(st_vid, 200)
        self.assertEqual(Path(main.series_video(sid, preview=True).path).read_bytes(), b"regular-mp4")

        # app.js guards duplicate 0.00 and rounded-label thumbnail buttons
        js = (Path(main.STATIC) / "app.js").read_text(encoding="utf-8")
        self.assertIn("const midMoments = dur >= 0.05", js)
        self.assertIn("seenLabels.has(l)", js)

        # install.sh tracks ENV_PORT_SET and normalizes :: / [::] -> ::1
        sh_path = Path(main.__file__).resolve().parents[1] / "install.sh"
        if sh_path.is_file():
            sh = sh_path.read_text(encoding="utf-8")
            self.assertIn("ENV_PORT_SET=0", sh)
            self.assertIn('HEALTH_PORT="${ENV_PORT:-8790}"', sh)
            self.assertIn('elif [ "${HEALTH_HOST}" = "::" ] || [ "${HEALTH_HOST}" = "[::]" ]; then', sh)
            self.assertIn('HEALTH_HOST="::1"', sh)

    def test_round7_common_session_disables_redirects_by_default(self):
        from app import common

        s = common.session()
        self.assertIsInstance(s, requests.Session)
        seen = []

        def fake_super_request(method, url, **kwargs):
            seen.append((method, url, kwargs.get("allow_redirects")))
            return "ok"

        orig_req = requests.Session.request
        requests.Session.request = lambda self, method, url, **kw: fake_super_request(method, url, **kw)
        try:
            s.get("https://example.com/g")
            s.post("https://example.com/p")
            s.put("https://example.com/u")
            s.options("https://example.com/o")
            s.request("DELETE", "https://example.com/d")
            s.get("https://example.com/explicit", allow_redirects=True)
        finally:
            requests.Session.request = orig_req

        self.assertEqual(
            seen,
            [
                ("GET", "https://example.com/g", False),
                ("POST", "https://example.com/p", False),
                ("PUT", "https://example.com/u", False),
                ("OPTIONS", "https://example.com/o", False),
                ("DELETE", "https://example.com/d", False),
                ("GET", "https://example.com/explicit", True),
            ],
        )

    def test_round7_delete_after_days_and_max_attempts_and_bool_guards(self):
        hdrs = {"content-type": "application/json", "x-autoshorts": "1"}
        for bad in (
            {"delete_after_days": 10**400},
            {"delete_after_days": 36501},
            {"delete_after_days": "36501"},
            {"delete_after_days": "1_0"},
            {"delete_after_days": "１０"},
            {"delete_after_days": -1},
            {"delete_after_days": True},
            {"delete_after_days": 1.5},
            {"max_attempts": "1_0"},
            {"max_attempts": "５"},
            {"max_attempts": 1.5},
            {"max_attempts": True},
            {"youtube_client_secret": True},
            {"youtube_client_secret": 123},
            {"meta_app_secret": False},
        ):
            st, _ = _asgi_request("POST", "/api/settings", headers=hdrs, body=json.dumps(bad).encode())
            self.assertEqual(st, 400, f"Should reject {str(bad)[:80]}")

        # Boundary values accepted
        st_ok, _ = _asgi_request(
            "POST", "/api/settings", headers=hdrs,
            body=json.dumps({"delete_after_days": 36500, "max_attempts": 20}).encode(),
        )
        self.assertEqual(st_ok, 200)

        # Worker maintenance clamps huge stored delete_after_days without OverflowError
        orig_days = db.setting("delete_after_days")
        orig_check = worker.check_youtube_published
        orig_sync = worker.sync_account
        orig_refresh = worker.tiktok.refresh
        worker.check_youtube_published = lambda now=None: None
        worker.sync_account = lambda a: False
        worker.tiktok.refresh = lambda a: "tok"
        try:
            db.set_settings({"delete_after_days": str(10**400)})
            worker.maintenance()
            db.set_settings({"delete_after_days": "999999"})
            worker.maintenance()
        finally:
            db.set_settings({"delete_after_days": orig_days})
            worker.check_youtube_published = orig_check
            worker.sync_account = orig_sync
            worker.tiktok.refresh = orig_refresh

        # patch_account name, patch_post title, save_template title bool guards
        acc_id, tid = make_post("youtube")
        post_id = db.one("SELECT post_id FROM targets WHERE id=?", (tid,))["post_id"]
        for bad_name in (True, False, 123):
            st, _ = _asgi_request("PATCH", f"/api/accounts/{acc_id}", headers=hdrs, body=json.dumps({"name": bad_name}).encode())
            self.assertEqual(st, 400)
            st, _ = _asgi_request("PATCH", f"/api/posts/{post_id}", headers=hdrs, body=json.dumps({"title": bad_name}).encode())
            self.assertEqual(st, 400)
        st_tpl_bool, _ = _asgi_request(
            "POST", "/api/templates", headers=hdrs,
            body=json.dumps({"name": "BoolTitle", "title": True}).encode(),
        )
        self.assertEqual(st_tpl_bool, 400)

        # AUTOSHORTS_MAX_UPLOAD_MB="" defaults cleanly to 1024 MB in main module formula
        for empty_val in ("", "   ", None):
            parsed_mb = max(1, int((empty_val or "").strip() or "1024"))
            self.assertEqual(parsed_mb, 1024)
        self.assertEqual(main.MAX_UPLOAD_BYTES, 1024 * 1024 * 1024)

    def test_round7_redaction_code_and_delims_and_auth_comma(self):
        # code= / code%3D reusing _consume_kv_value()
        cases = [
            ("cb?code=[REDACTED]SUFFIX&state=ok", "SUFFIX", "cb?code=[REDACTED]&state=ok"),
            ("cb?code%3D[REDACTED]SUFFIX2&state=ok", "SUFFIX2", "cb?code%3D[REDACTED]&state=ok"),
            ('code="MY_SECRET_CODE"', "MY_SECRET_CODE", 'code="[REDACTED]"'),
            ("code='MY_SINGLE_CODE'", "MY_SINGLE_CODE", "code='[REDACTED]'"),
            ('access_token=[REDACTED]"REAL"', "REAL", "access_token=[REDACTED]"),
            ("access_token=[REDACTED]'REAL2'", "REAL2", "access_token=[REDACTED]"),
            ("access_token=[REDACTED])REAL3", "REAL3", "access_token=[REDACTED]"),
            (r"access_token=[REDACTED]\REAL4", "REAL4", "access_token=[REDACTED]"),
            ('Bearer [REDACTED]"B_REAL"', "B_REAL", "Bearer [REDACTED]"),
            ('Authorization: [REDACTED], response="MY_RESP"', "MY_RESP", "Authorization: [REDACTED]"),
            ("access_token=[REDACTED], other=1", "NEVER", "access_token=[REDACTED], other=1"),
        ]
        for raw, leak, expected in cases:
            red = app_secrets.redact(raw)
            self.assertNotIn(leak, red, f"Leaked {leak!r} in {red!r} from {raw!r}")
            self.assertEqual(red, expected, f"Mismatch for {raw!r}: got {red!r}")

    def test_round7_platform_modules_loads_dict(self):
        from app import youtube

        # Non-dict JSON in options / resume does not raise AttributeError in any platform module
        yt_title, yt_desc, yt_tags = youtube.format_title_description(
            {"title": "Hi", "description": "D", "options": "[]", "tags": "a"},
        )
        self.assertIn("Hi", yt_title)
        self.assertIn("#a", yt_desc)
        self.assertEqual(yt_tags, ["a"])

        # youtube.upload handles non-dict options
        yt_acc, yt_tid = make_post("youtube")
        yt_t, yt_post, yt_a = worker._load(yt_tid)
        orig_ys, orig_yt = youtube.session, youtube.access_token
        youtube.access_token = lambda ac: "tok"

        class StopPost:
            def post(self, *a, **kw):
                raise RuntimeError("stopped-after-opts")

        youtube.session = lambda: StopPost()
        try:
            with self.assertRaisesRegex(RuntimeError, "stopped-after-opts"):
                youtube.upload(yt_a, yt_post | {"options": "[]"}, yt_t, lambda f: None)
        finally:
            youtube.session, youtube.access_token = orig_ys, orig_yt

        # tiktok.upload handles non-dict options
        _, tt_tid = make_post("tiktok")
        _, tt_post, tt_a = worker._load(tt_tid)
        orig_tt_tok, orig_tt_ci = tiktok.access_token, tiktok.creator_info
        tiktok.access_token = lambda ac: "tok"
        tiktok.creator_info = lambda t: (_ for _ in ()).throw(RuntimeError("tt-after-opts"))
        try:
            with self.assertRaisesRegex(RuntimeError, "tt-after-opts"):
                tiktok.upload(tt_a, tt_post | {"options": "123"}, {"id": tt_tid}, lambda f: None)
        finally:
            tiktok.access_token, tiktok.creator_info = orig_tt_tok, orig_tt_ci

        # instagram.upload & facebook.upload handle non-dict options and resume
        _, ig_tid = make_post("instagram")
        ig_t, ig_post, ig_a = worker._load(ig_tid)
        _, fb_tid = make_post("facebook")
        fb_t, fb_post, fb_a = worker._load(fb_tid)
        orig_mp = meta.post
        meta.post = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("meta-after-opts"))
        try:
            with self.assertRaisesRegex(RuntimeError, "meta-after-opts"):
                instagram.upload(ig_a, ig_post | {"options": "[]"}, ig_t | {"resume": "123"}, lambda f: None)
            with self.assertRaisesRegex(RuntimeError, "meta-after-opts"):
                facebook.upload(fb_a, fb_post | {"options": "null", "duration": 10}, fb_t | {"resume": "[]"}, lambda f: None)
        finally:
            meta.post = orig_mp

    def test_round7_route_ids_and_create_post_account_ids_bounded(self):
        big = str(10**25)
        hdrs = {"content-type": "application/json", "x-autoshorts": "1"}
        routes = [
            ("PATCH", f"/api/accounts/{big}", hdrs, b"{}"),
            ("POST", f"/api/accounts/{big}/sync", hdrs, b"{}"),
            ("DELETE", f"/api/accounts/{big}", hdrs, b""),
            ("PATCH", f"/api/posts/{big}", hdrs, b"{}"),
            ("POST", f"/api/posts/{big}/now", hdrs, b"{}"),
            ("DELETE", f"/api/posts/{big}", hdrs, b""),
            ("POST", f"/api/targets/{big}/remote", hdrs, b"{}"),
            ("GET", f"/api/posts/{big}/frame", {}, b""),
            ("POST", f"/api/posts/{big}/thumbnail", hdrs, b'{"at":"start"}'),
            ("POST", f"/api/targets/{big}/retry", hdrs, b"{}"),
            ("POST", f"/api/targets/{big}/cancel", hdrs, b"{}"),
            ("GET", f"/video/{big}", {}, b""),
            ("DELETE", f"/api/templates/{big}", hdrs, b""),
            ("GET", f"/api/series/{big}", {}, b""),
            ("PATCH", f"/api/series/{big}", hdrs, b"{}"),
            ("DELETE", f"/api/series/{big}", hdrs, b""),
            ("POST", f"/api/series/{big}/run", hdrs, b"{}"),
            ("GET", f"/api/series/{big}/video", {}, b""),
            ("GET", f"/api/series/{big}/sheet", {}, b""),
            ("GET", "/api/series/0", {}, b""),
            ("GET", "/api/series/-5", {}, b""),
        ]
        for method, path, h, body in routes:
            st, _ = _asgi_request(method, path, headers=h, body=body)
            self.assertEqual(st, 400, f"Expected 400 for {method} {path}, got {st}")

        # create_post rejects out-of-range account_ids with 400
        boundary = "----autoshorts-r7"
        mp = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"account_ids\"\r\n\r\n{big}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"ok.mp4\"\r\n"
            f"Content-Type: video/mp4\r\n\r\n0123\r\n--{boundary}--\r\n"
        ).encode()
        st_cp, _ = _asgi_request(
            "POST", "/api/posts",
            headers={"content-type": f"multipart/form-data; boundary={boundary}", "x-autoshorts": "1"},
            body=mp,
        )
        self.assertEqual(st_cp, 400)

    def test_round7_youtube_range_bounds_and_stalled_308_cap(self):
        from app import youtube

        self.assertEqual(youtube._parse_range_offset("bytes=0-999", 100), 0)
        self.assertEqual(youtube._parse_range_offset("bytes=0-100", 100), 0)
        self.assertEqual(youtube._parse_range_offset("bytes=10-5", 100), 0)
        self.assertEqual(youtube._parse_range_offset("bytes=0-99", 100), 100)
        self.assertEqual(youtube._parse_range_offset("bytes=0-98", 100), 99)

        # upload() stops after 3 consecutive non-advancing 308 responses
        acc_id, tid = make_post("youtube")
        db.update("accounts", acc_id, access_token="ya", token_expires_at=time.time() + 3600)
        t, post, acc = worker._load(tid)

        class FakeResp:
            def __init__(self, code, headers=None):
                self.status_code, self.headers, self.text = code, headers or {}, ""

            def json(self):
                return {}

        class StalledSess:
            def __init__(self):
                self.puts = 0

            def post(self, *a, **kw):
                return FakeResp(200, {"Location": "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=s308"})

            def put(self, *a, **kw):
                self.puts += 1
                return FakeResp(308, {"Range": "bytes=0-999"})

        sess = StalledSess()
        orig_sess = youtube.session
        youtube.session = lambda: sess
        try:
            with self.assertRaisesRegex(RuntimeError, "no avanza"):
                youtube.upload(acc, post, t | {"resume": None}, lambda _: None)
        finally:
            youtube.session = orig_sess
        self.assertEqual(sess.puts, 3)

    def test_round7_scheduler_errors_read_sheet_symlinks_series_config_and_ui(self):
        # read_sheet strips UTF-8 BOM and ignores U+2028/U+2029 as line breaks
        bom_sheet = Path(tempfile.gettempdir()) / f"r7-sheet-{time.time_ns()}.txt"
        try:
            bom_sheet.write_bytes("\ufeffTÍTULO\r\nHola\u2028mundo\nDESCRIPCIÓN\rL1\u2029L2\r\n".encode("utf-8"))
            parsed = series_scheduler.read_sheet(bom_sheet)
            self.assertEqual(parsed["TÍTULO"], "Hola\u2028mundo")
            self.assertEqual(parsed["DESCRIPCIÓN"], "L1\u2029L2")
        finally:
            bom_sheet.unlink(missing_ok=True)

        # run_series() error path does not mutate last_attempt_at or last_run_date when queue=False or test=True
        sid = db.x(
            "INSERT INTO series(name, kind, enabled, country, language, timezone, publish_time, prepare_minutes, "
            "weekdays, account_ids, options, content, status, last_run_date, last_attempt_at, created_at, updated_at) "
            "VALUES('R7Err', 'daily_series', 0, 'ES', 'es', 'Europe/Madrid', '09:00', 30, '0,1,2,3,4,5,6', "
            "'[]', '{}', '{}', 'paused', '2026-01-01', 42.0, ?, ?)",
            (time.time(), time.time()),
        )
        orig_gen = series_scheduler._generate
        try:
            series_scheduler._generate = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom error"))
            series_scheduler.run_series(sid, threading.Event(), queue=False, test=False)
            s1 = series_scheduler.get(sid)
            self.assertEqual((s1["last_attempt_at"], s1["last_run_date"], s1["status"]), (42.0, "2026-01-01", "error"))

            series_scheduler._generate = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("Connection refused"))
            series_scheduler.run_series(sid, threading.Event(), queue=True, test=True)
            s2 = series_scheduler.get(sid)
            self.assertEqual((s2["last_attempt_at"], s2["last_run_date"], s2["status"]), (42.0, "2026-01-01", "error"))
        finally:
            series_scheduler._generate = orig_gen

        # series_sheet() and download_backup() skip broken symlinks before sorting
        out_dir = series_scheduler.output_dir(series_scheduler.get(sid))
        out_dir.mkdir(parents=True, exist_ok=True)
        good_sheet = out_dir / f"{series_scheduler.VIDEO_PREFIX}-2026-12-20-youtube.txt"
        good_sheet.write_text("TÍTULO\nGood\nDESCRIPCIÓN\nDesc\n", encoding="utf-8")
        broken_sheet = out_dir / f"{series_scheduler.VIDEO_PREFIX}-2026-12-31-youtube.txt"
        if broken_sheet.exists() or broken_sheet.is_symlink():
            broken_sheet.unlink()
        broken_sheet.symlink_to("/nonexistent/r7-missing-sheet.txt")
        self.assertEqual(main.series_sheet(sid)["TÍTULO"], "Good")

        db.backup()
        broken_bk = db.BACKUP_DIR / "autoshorts-20991231.db"
        if broken_bk.exists() or broken_bk.is_symlink():
            broken_bk.unlink()
        broken_bk.symlink_to("/nonexistent/r7-missing-backup.db")
        try:
            st_bk, _ = _asgi_request("GET", "/api/backup")
            self.assertEqual(st_bk, 200)
        finally:
            broken_bk.unlink(missing_ok=True)

        # validate_series() rejects yt_tags list and int/float weekdays; None clears yt_tags
        cur = series_scheduler.get(sid)
        with self.assertRaises(ValueError):
            series_config.validate_series({"options": {"yt_tags": ["a", "b"]}}, cur)
        with self.assertRaises(ValueError):
            series_config.validate_series({"options": {"yt_tags": 123}}, cur)
        cleaned = series_config.validate_series({"options": {"yt_tags": "uno, dos"}}, cur)
        self.assertEqual(db.loads_dict(cleaned["options"])["yt_tags"], "uno, dos")
        cleared = series_config.validate_series({"options": {"yt_tags": None}}, cur | {"options": {"yt_tags": "old"}})
        self.assertNotIn("yt_tags", db.loads_dict(cleared["options"]))
        for bad_wd in (1, 1.5, True):
            with self.assertRaises(ValueError):
                series_config.validate_series({"weekdays": bad_wd}, cur)

        # install.sh trims whitespace-only ENV_PORT and ENV_HOST
        sh_path = Path(main.__file__).resolve().parents[1] / "install.sh"
        if sh_path.is_file():
            sh = sh_path.read_text(encoding="utf-8")
            self.assertIn('ENV_PORT="${ENV_PORT#"${ENV_PORT%%[![:space:]]*}"}"', sh)
            self.assertIn('ENV_HOST="${ENV_HOST#"${ENV_HOST%%[![:space:]]*}"}"', sh)

        # app.js checks for Round 7 & Round 8 UI fixes
        js = (Path(main.STATIC) / "app.js").read_text(encoding="utf-8")
        self.assertIn("if (!S) return toast(", js)
        self.assertIn('synced > 0 && allRemoteOk ? "Guardado y actualizado en YouTube" : "Guardado"', js)
        self.assertIn("dur >= 0.05", js)
        self.assertIn("seenLabels.has(l)", js)
        self.assertIn("const isRunning = !!(SE.running || SE.status === \"running\");", js)
        self.assertIn('["error", "preview", "queued"].includes(SE.status)', js)
        self.assertIn("SE.running = true; SE.status = \"running\";", js)
        self.assertIn("SE.running = !!s.running; SE.status = s.status;", js)
        self.assertIn("if (!CAT || !S) return;", js)
        self.assertIn('b.tags !== (p.tags || "")', js)
        self.assertIn('.includes("Miniatura no aplicada")', js)
        self.assertIn("if (s.running || s.status === \"running\")", js)

    def test_round8_redaction_auth_comma_kv_params(self):
        cases = [
            ('Authorization: Digest [REDACTED], response="MY_RESP1"', ("MY_RESP1",), "Authorization: Digest [REDACTED]"),
            ('Authorization: Digest username=[REDACTED], response="MY_RESP2"', ("MY_RESP2",), "Authorization: Digest [REDACTED]"),
            ('Authorization: Digest username="alice", nonce=[REDACTED], response="MY_RESP3"', ("alice", "MY_RESP3"), "Authorization: Digest [REDACTED]"),
            ("Authorization: AWS4-HMAC-SHA256 [REDACTED], SignedHeaders=host, Signature=SIG_LEAK4", ("SIG_LEAK4",), "Authorization: AWS4-HMAC-SHA256 [REDACTED]"),
            ("Authorization: Custom tok1, sig=SIG_LEAK5, opaque=\"OP_LEAK5\"", ("tok1", "SIG_LEAK5", "OP_LEAK5"), "Authorization: Custom [REDACTED]"),
            ('Authorization: Custom "tok2", sig="SIG_LEAK6"', ("tok2", "SIG_LEAK6"), 'Authorization: Custom "[REDACTED]"'),
            ('Authorization: "tok3", sig="SIG_LEAK7"', ("tok3", "SIG_LEAK7"), 'Authorization: "[REDACTED]"'),
            ("Authorization: rawtok4, response=RESP_LEAK8", ("rawtok4", "RESP_LEAK8"), "Authorization: [REDACTED]"),
            ("Authorization: [REDACTED]EXTRA, response=RESP_LEAK9", ("EXTRA", "RESP_LEAK9"), "Authorization: [REDACTED]"),
        ]
        for raw, leaks, expected in cases:
            red = app_secrets.redact(raw)
            for leak in leaks:
                self.assertNotIn(leak, red, f"Leaked {leak!r} in {red!r} from {raw!r}")
            self.assertEqual(red, expected, f"Mismatch for {raw!r}: got {red!r}")

        # Prose and non-auth kv [REDACTED] followed by unrelated param stay intact
        prose = "Basic info about OAuth flow stays intact."
        self.assertEqual(app_secrets.redact(prose), prose)
        self.assertEqual(app_secrets.redact("access_token=[REDACTED], other=1"), "access_token=[REDACTED], other=1")

    def test_round8_yt_tags_validation_and_format_guard(self):
        from app import youtube
        hdrs = {"content-type": "application/json", "x-autoshorts": "1"}
        acc_id, tid = make_post("youtube")
        post_id = db.one("SELECT post_id FROM targets WHERE id=?", (tid,))["post_id"]

        # create_post rejects non-str/non-None yt_tags and pops None
        boundary = "----autoshorts-r8"

        def mp(opts_json):
            return (
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"account_ids\"\r\n\r\n{acc_id}\r\n"
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"options\"\r\n\r\n{opts_json}\r\n"
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"t.mp4\"\r\n"
                f"Content-Type: video/mp4\r\n\r\n0123\r\n--{boundary}--\r\n"
            ).encode()

        mp_hdrs = {"content-type": f"multipart/form-data; boundary={boundary}", "x-autoshorts": "1"}
        for bad in ('{"yt_tags": ["a", "b"]}', '{"yt_tags": 123}', '{"yt_tags": true}'):
            st, _ = _asgi_request("POST", "/api/posts", headers=mp_hdrs, body=mp(bad))
            self.assertEqual(st, 400, bad)
        st_null, raw_null = _asgi_request("POST", "/api/posts", headers=mp_hdrs, body=mp('{"yt_tags": null}'))
        self.assertEqual(st_null, 200)
        created_id = json.loads(raw_null)["id"]
        self.assertNotIn("yt_tags", db.loads_dict(db.one("SELECT options FROM posts WHERE id=?", (created_id,))["options"]))

        # patch_post rejects non-str yt_tags and pops None
        for bad in (["a"], 123, True, {"k": "v"}):
            st, _ = _asgi_request(
                "PATCH", f"/api/posts/{post_id}", headers=hdrs,
                body=json.dumps({"options": {"yt_tags": bad}}).encode(),
            )
            self.assertEqual(st, 400, repr(bad))
        db.update("posts", post_id, options=json.dumps({"yt_tags": "old"}))
        st_pop, _ = _asgi_request(
            "PATCH", f"/api/posts/{post_id}", headers=hdrs,
            body=json.dumps({"options": {"yt_tags": None}}).encode(),
        )
        self.assertEqual(st_pop, 200)
        self.assertNotIn("yt_tags", db.loads_dict(db.one("SELECT options FROM posts WHERE id=?", (post_id,))["options"]))

        # youtube.format_title_description ignores non-str yt_tags safely
        _, _, tags = youtube.format_title_description({"title": "T", "tags": "one"}, opts={"yt_tags": ["bad"]})
        self.assertEqual(tags, ["one"])
        _, _, tags2 = youtube.format_title_description({"title": "T", "tags": "one"}, opts={"yt_tags": 42})
        self.assertEqual(tags2, ["one"])

    def test_round8_youtube_range_anchor_offset_ge_size_and_empty_or_truncated(self):
        from app import youtube

        # Anchored Range parsing rejects non-zero start
        self.assertEqual(youtube._parse_range_offset("bytes=50-100", 1000), 0)
        self.assertEqual(youtube._parse_range_offset("prefix bytes=0-50", 1000), 0)
        self.assertEqual(youtube._parse_range_offset("  bytes=0-50", 1000), 51)

        class FakeResp:
            def __init__(self, code, headers=None, data=None):
                self.status_code, self.headers, self._data, self.text = code, headers or {}, data or {}, ""

            def json(self):
                return self._data

        class OffsetSess:
            def __init__(self, put_resps):
                self.put_resps = list(put_resps)
                self.posts = 0

            def post(self, *a, **kw):
                self.posts += 1
                return FakeResp(200, {"Location": "https://www.googleapis.com/upload/fresh-r8"})

            def put(self, *a, **kw):
                return self.put_resps.pop(0)

        url = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=r8"
        # _query_offset returns None when offset >= size instead of raising in a loop
        self.assertIsNone(youtube._query_offset(OffsetSess([FakeResp(308, {"Range": "bytes=0-99"})]), url, "t", 100))

        # upload() clears stale resume when offset >= size and starts a fresh upload
        acc_id, tid = make_post("youtube")
        db.update("accounts", acc_id, access_token="ya", token_expires_at=time.time() + 3600)
        db.update("targets", tid, resume=url)
        t, post, acc = worker._load(tid)
        size = Path(post["video_path"]).stat().st_size
        sess = OffsetSess([
            FakeResp(308, {"Range": f"bytes=0-{size - 1}"}),
            FakeResp(200, data={"id": "fresh_r8_vid"}),
        ])
        orig_sess = youtube.session
        youtube.session = lambda: sess
        try:
            vid, _ = youtube.upload(acc, post, t, lambda _: None)
        finally:
            youtube.session = orig_sess
        self.assertEqual(vid, "fresh_r8_vid")
        self.assertEqual(sess.posts, 1)
        self.assertIsNone(db.one("SELECT resume FROM targets WHERE id=?", (tid,))["resume"])

        # Zero-byte video rejected with PermanentError on both YouTube and TikTok
        empty_vid = db.VIDEOS_DIR / f"empty-r8-{time.time_ns()}.mp4"
        empty_vid.write_bytes(b"")
        try:
            with self.assertRaises(PermanentError):
                youtube.upload(acc, post | {"video_path": str(empty_vid)}, t | {"resume": None}, lambda _: None)
            _, tt_tid = make_post("tiktok")
            tt_t, tt_post, tt_acc = worker._load(tt_tid)
            db.update("accounts", tt_acc["id"], access_token="ta", token_expires_at=time.time() + 3600)
            tt_acc["access_token"], tt_acc["token_expires_at"] = "ta", time.time() + 3600
            with self.assertRaises(PermanentError):
                tiktok.upload(tt_acc, tt_post | {"video_path": str(empty_vid)}, tt_t, lambda _: None)
        finally:
            empty_vid.unlink(missing_ok=True)

        # Truncated video file during YouTube PUT loop aborts cleanly
        trunc_vid = db.VIDEOS_DIR / f"trunc-r8-{time.time_ns()}.mp4"
        trunc_vid.write_bytes(b"0" * 100)
        orig_sess = youtube.session

        class TruncSess:
            def post(self, *a, **kw):
                return FakeResp(200, {"Location": "https://www.googleapis.com/upload/trunc-r8"})

            def put(self, *a, **kw):
                trunc_vid.write_bytes(b"0" * 5)
                return FakeResp(308, {"Range": "bytes=0-9"})

        youtube.session = lambda: TruncSess()
        try:
            with self.assertRaisesRegex(RuntimeError, "truncado"):
                youtube.upload(acc, post | {"video_path": str(trunc_vid)}, t | {"resume": None}, lambda _: None)
        finally:
            youtube.session = orig_sess
            trunc_vid.unlink(missing_ok=True)

    def test_round8_get_series_running_and_preview_net_error_and_meta_nondict_error(self):
        # get_series() includes running=True when status=='running' or in RUNNING
        sid = db.x(
            "INSERT INTO series(name, kind, enabled, country, language, timezone, publish_time, prepare_minutes, "
            "weekdays, account_ids, options, content, status, last_run_date, last_attempt_at, created_at, updated_at) "
            "VALUES('R8Run', 'daily_series', 0, 'ES', 'es', 'Europe/Madrid', '09:00', 30, '0,1,2,3,4,5,6', "
            "'[]', '{}', '{}', 'paused', '2026-01-01', 42.0, ?, ?)",
            (time.time(), time.time()),
        )
        st, raw = _asgi_request("GET", f"/api/series/{sid}")
        self.assertEqual(st, 200)
        self.assertFalse(json.loads(raw)["running"])

        with series_scheduler._running_lock:
            series_scheduler.RUNNING[sid] = True
        try:
            st_r, raw_r = _asgi_request("GET", f"/api/series/{sid}")
            self.assertEqual(st_r, 200)
            self.assertTrue(json.loads(raw_r)["running"])
        finally:
            with series_scheduler._running_lock:
                series_scheduler.RUNNING.pop(sid, None)

        # Manual preview network error sets status='error' (not 'waiting')
        orig_gen = series_scheduler._generate
        try:
            series_scheduler._generate = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("Connection timed out"))
            series_scheduler.run_series(sid, threading.Event(), queue=False, test=False)
            s_prev = series_scheduler.get(sid)
            self.assertEqual(s_prev["status"], "error")
            self.assertNotIn("se reintenta cada 3 minutos", s_prev["message"])
            self.assertEqual(s_prev["last_attempt_at"], 42.0)

            # Scheduled run network error still sets status='waiting' with retry message
            from datetime import timedelta
            future_pub = datetime.now(ZoneInfo("Europe/Madrid")) + timedelta(hours=2)
            series_scheduler.run_series(sid, threading.Event(), day=future_pub.date(), publish_at=future_pub, queue=True, test=False)
            s_sched = series_scheduler.get(sid)
            self.assertEqual(s_sched["status"], "waiting")
            self.assertIn("se reintenta cada 3 minutos", s_sched["message"])
        finally:
            series_scheduler._generate = orig_gen

        # meta.check() handles non-dict error field cleanly
        class BadErrResp:
            def __init__(self, status_code, payload, text=""):
                self.status_code, self._payload, self.text = status_code, payload, text

            def json(self):
                return self._payload

        with self.assertRaisesRegex(PermanentError, "plain string boom"):
            meta.check(BadErrResp(400, {"error": "plain string boom"}), "meta str")
        with self.assertRaisesRegex(PermanentError, "raw fallback"):
            meta.check(BadErrResp(400, {"error": None}, text="raw fallback"), "meta null")

    def test_round8_scalar_guards_sheet_encoding_backup_symlink_post_now_404_and_upload_mb(self):
        hdrs = {"content-type": "application/json", "x-autoshorts": "1"}
        _, tid = make_post("youtube")
        post_id = db.one("SELECT post_id FROM targets WHERE id=?", (tid,))["post_id"]

        # patch_post rejects non-str/non-None for description/tags/captions, allows None
        for k in ("description", "tags", "tiktok_caption", "instagram_caption", "facebook_caption"):
            for bad in (123, True, 1.5):
                st, _ = _asgi_request("PATCH", f"/api/posts/{post_id}", headers=hdrs, body=json.dumps({k: bad}).encode())
                self.assertEqual(st, 400, f"{k}={bad!r}")
            st_ok, _ = _asgi_request("PATCH", f"/api/posts/{post_id}", headers=hdrs, body=json.dumps({k: None}).encode())
            self.assertEqual(st_ok, 200, f"{k}=None")

        # save_settings boolean toggles accept bool / "0" / "1" and reject invalid; string keys reject scalars
        st_b, _ = _asgi_request(
            "POST", "/api/settings", headers=hdrs,
            body=json.dumps({"youtube_add_shorts_tag": False, "tiktok_private_fallback": "1"}).encode(),
        )
        self.assertEqual(st_b, 200)
        self.assertEqual(db.setting("youtube_add_shorts_tag"), "0")
        self.assertEqual(db.setting("tiktok_private_fallback"), "1")
        for bad_s in (
            {"youtube_add_shorts_tag": "yes"},
            {"tiktok_private_fallback": 2},
            {"slots": 1200},
            {"app_link": True},
            {"public_url": 8790},
            {"meta_graph_version": 26.0},
        ):
            st_bad, _ = _asgi_request("POST", "/api/settings", headers=hdrs, body=json.dumps(bad_s).encode())
            self.assertEqual(st_bad, 400, bad_s)

        # POST /api/posts/{post_id}/now returns 404 when missing
        st_now_404, _ = _asgi_request("POST", "/api/posts/999999/now", headers=hdrs)
        self.assertEqual(st_now_404, 404)

        # _parse_max_upload_mb()
        self.assertEqual(main._parse_max_upload_mb(None), 1024)
        self.assertEqual(main._parse_max_upload_mb(""), 1024)
        self.assertEqual(main._parse_max_upload_mb("   "), 1024)
        self.assertEqual(main._parse_max_upload_mb("512"), 512)
        for bad_mb in ("0", "-5", "1_0", "abc", "１０", "1.5"):
            with self.assertRaises(ValueError, msg=bad_mb):
                main._parse_max_upload_mb(bad_mb)

        # series_sheet() & read_sheet() handle UTF-8 BOM and invalid UTF-8 bytes
        sid = db.x(
            "INSERT INTO series(name, kind, enabled, country, language, timezone, publish_time, prepare_minutes, "
            "weekdays, account_ids, options, content, status, created_at, updated_at) "
            "VALUES('R8Enc', 'daily_series', 0, 'ES', 'es', 'Europe/Madrid', '09:00', 30, '0,1,2,3,4,5,6', "
            "'[]', '{}', '{}', 'paused', ?, ?)",
            (time.time(), time.time()),
        )
        out_dir = series_scheduler.output_dir(series_scheduler.get(sid))
        out_dir.mkdir(parents=True, exist_ok=True)
        sh = out_dir / f"{series_scheduler.VIDEO_PREFIX}-2026-12-21-youtube.txt"
        guion = out_dir / f"{series_scheduler.VIDEO_PREFIX}-2026-12-21-guion.txt"
        sh.write_bytes(b"\xef\xbb\xbfT\xc3\x8dTULO\nOk \xff\nDESCRIPCI\xc3\x93N\nDesc \xfe\n")
        guion.write_bytes(b"\xef\xbb\xbfGuion \xff")
        data = main.series_sheet(sid)
        self.assertIn("Ok", data["TÍTULO"])
        self.assertIn("\ufffd", data["TÍTULO"])
        self.assertTrue(data["script"].startswith("Guion "))
        self.assertIn("\ufffd", data["script"])

        # download_backup() replaces a symlink at today's backup path
        db.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        today_bk = db.BACKUP_DIR / time.strftime("autoshorts-%Y%m%d.db")
        decoy = db.DATA_DIR / "decoy-r8.db"
        decoy.write_bytes(b"DECOY_BYTES")
        if today_bk.exists() or today_bk.is_symlink():
            today_bk.unlink()
        today_bk.symlink_to(decoy)
        st_bk, bk_bytes = _asgi_request("GET", "/api/backup")
        self.assertEqual(st_bk, 200)
        self.assertFalse(today_bk.is_symlink())
        self.assertNotIn(b"DECOY_BYTES", bk_bytes)
        decoy.unlink(missing_ok=True)

    def test_round9_meta_zero_byte_guard_before_remote_post(self):
        empty_vid = db.VIDEOS_DIR / f"empty-r9-{time.time_ns()}.mp4"
        empty_vid.write_bytes(b"")
        self.addCleanup(empty_vid.unlink, missing_ok=True)

        _, ig_tid = make_post("instagram")
        ig_t, ig_post, ig_acc = worker._load(ig_tid)
        _, fb_tid = make_post("facebook")
        fb_t, fb_post, fb_acc = worker._load(fb_tid)

        calls = []
        orig_post = meta.post
        orig_get = meta.get
        meta.post = lambda *a, **kw: calls.append(("post", a))
        meta.get = lambda *a, **kw: calls.append(("get", a))
        self.addCleanup(setattr, meta, "post", orig_post)
        self.addCleanup(setattr, meta, "get", orig_get)

        with self.assertRaises(PermanentError):
            instagram.upload(ig_acc, ig_post | {"video_path": str(empty_vid)}, ig_t | {"resume": None}, lambda _: None)
        with self.assertRaises(PermanentError):
            facebook.upload(fb_acc, fb_post | {"video_path": str(empty_vid), "duration": 10}, fb_t | {"resume": None}, lambda _: None)
        self.assertEqual(calls, [])

        with self.assertRaises(PermanentError):
            meta.rupload("https://rupload.facebook.com/ig-api-upload/v26.0/123", "tok", str(empty_vid), 0, lambda _: None, "r9")

    def test_round9_redaction_mid_redacted_space_kv_and_unquoted_chars(self):
        cases = [
            (
                'Authorization: Digest username="alice", [REDACTED], response="SECRET_R9A"',
                ("alice", "SECRET_R9A"),
                "Authorization: Digest [REDACTED]",
            ),
            (
                'Authorization: Custom "tok1" sig="SECRET_R9B" nonce=NONCE_R9B',
                ("tok1", "SECRET_R9B", "NONCE_R9B"),
                'Authorization: Custom "[REDACTED]"',
            ),
            (
                "Authorization: [REDACTED] response=SECRET_R9C",
                ("SECRET_R9C",),
                "Authorization: [REDACTED]",
            ),
            (
                "Authorization: Digest username=alice', response=SECRET_R9D",
                ("alice", "SECRET_R9D"),
                "Authorization: Digest [REDACTED]",
            ),
            (
                "Authorization: Digest realm=x&y=1, response=SECRET_R9E",
                ("x&y=1", "SECRET_R9E"),
                "Authorization: Digest [REDACTED]",
            ),
        ]
        for raw, leaks, expected in cases:
            red = app_secrets.redact(raw)
            for leak in leaks:
                self.assertNotIn(leak, red, f"Leaked {leak!r} in {red!r} from {raw!r}")
            self.assertEqual(red, expected, f"Mismatch for {raw!r}: got {red!r}")
        prose = "Ordinary prose after Digest [REDACTED] stays untouched."
        self.assertEqual(app_secrets.redact(prose), prose)

    def test_round9_youtube_range_anchor_end(self):
        from app import youtube
        self.assertEqual(youtube._parse_range_offset("bytes=0-99abc", 1000), 0)
        self.assertEqual(youtube._parse_range_offset("bytes=0-99 trailing", 1000), 0)
        self.assertEqual(youtube._parse_range_offset("  bytes=0-99  ", 1000), 100)

    def test_round9_tiktok_truncated_read_guard(self):
        _, tid = make_post("tiktok")
        t, post, acc = worker._load(tid)
        vid = db.VIDEOS_DIR / f"trunc-tt-r9-{time.time_ns()}.mp4"
        vid.write_bytes(b"0" * 100)
        self.addCleanup(vid.unlink, missing_ok=True)

        class ShortReader:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def seek(self, offset):
                return offset

            def read(self, n):
                return b"0" * 10

        orig_tok, orig_ci, orig_post, orig_open = tiktok.access_token, tiktok.creator_info, tiktok._post, open
        tiktok.access_token = lambda ac: "tok"
        tiktok.creator_info = lambda tok: {"privacy_level_options": ["SELF_ONLY"], "max_video_post_duration_sec": 60}
        tiktok._post = lambda *a, **kw: {"upload_url": "https://upload.tiktok.example/r9", "publish_id": "pub_r9"}
        self.addCleanup(setattr, tiktok, "access_token", orig_tok)
        self.addCleanup(setattr, tiktok, "creator_info", orig_ci)
        self.addCleanup(setattr, tiktok, "_post", orig_post)

        import builtins
        builtins.open = lambda path, mode="r", *a, **kw: ShortReader() if str(path) == str(vid) and "rb" in mode else orig_open(path, mode, *a, **kw)
        self.addCleanup(setattr, builtins, "open", orig_open)

        opts = json.dumps({"tt_mode": "direct", "tt_privacy": "SELF_ONLY"})
        with self.assertRaisesRegex(RuntimeError, "truncado"):
            tiktok.upload(acc, post | {"video_path": str(vid), "options": opts, "duration": 10}, t, lambda _: None)

    def test_round9_raise_for_rate_limit_regex_and_dead_setting_key(self):
        from app import common

        class Resp:
            def __init__(self, status_code, text):
                self.status_code = status_code
                self.text = text

        with self.assertRaises(PermanentError):
            common.raise_for(Resp(400, "Unsupported video bitrate"), "upload")
        for retry_msg in ("Rate limit exceeded", "rate_limit_exceeded", "rate-limit hit", "Too many requests"):
            with self.assertRaises(RuntimeError) as ctx:
                common.raise_for(Resp(400, retry_msg), "upload")
            self.assertNotIsInstance(ctx.exception, PermanentError)

        self.assertNotIn("keep_files", main._BOOL_SETTING_KEYS)

    def test_round9_list_series_running_flag(self):
        sid = db.x(
            "INSERT INTO series(name, kind, enabled, country, language, timezone, publish_time, prepare_minutes, "
            "weekdays, account_ids, options, content, status, created_at, updated_at) "
            "VALUES('R9List', 'daily_series', 0, 'ES', 'es', 'Europe/Madrid', '09:00', 30, '0,1,2,3,4,5,6', "
            "'[]', '{}', '{}', 'paused', ?, ?)",
            (time.time(), time.time()),
        )
        st, raw = _asgi_request("GET", "/api/series")
        self.assertEqual(st, 200)
        row = next(r for r in json.loads(raw) if r["id"] == sid)
        self.assertIn("running", row)
        self.assertFalse(row["running"])

        with series_scheduler._running_lock:
            series_scheduler.RUNNING[sid] = True
        try:
            st_r, raw_r = _asgi_request("GET", "/api/series")
            self.assertEqual(st_r, 200)
            row_r = next(r for r in json.loads(raw_r) if r["id"] == sid)
            self.assertTrue(row_r["running"])
        finally:
            with series_scheduler._running_lock:
                series_scheduler.RUNNING.pop(sid, None)

        db.update("series", sid, status="running")
        st_s, raw_s = _asgi_request("GET", "/api/series")
        self.assertEqual(st_s, 200)
        row_s = next(r for r in json.loads(raw_s) if r["id"] == sid)
        self.assertTrue(row_s["running"])

    def test_round9_series_scheduler_rejects_zero_byte_mp4(self):
        from datetime import timedelta
        sid = db.x(
            "INSERT INTO series(name, kind, enabled, country, language, timezone, publish_time, prepare_minutes, "
            "weekdays, account_ids, options, content, status, created_at, updated_at) "
            "VALUES('R9Zero', 'daily_series', 0, 'ES', 'es', 'Europe/Madrid', '09:00', 30, '0,1,2,3,4,5,6', "
            "'[]', '{}', '{}', 'paused', ?, ?)",
            (time.time(), time.time()),
        )
        series = series_scheduler.get(sid)
        tz = ZoneInfo("Europe/Madrid")
        day = date(2026, 12, 27)
        pub_at = datetime.now(tz) + timedelta(hours=2)

        tmp_src = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp_src, ignore_errors=True)
        (tmp_src / f"{series_scheduler.VIDEO_PREFIX}-{day}.mp4").write_bytes(b"")
        (tmp_src / f"{series_scheduler.VIDEO_PREFIX}-{day}-youtube.txt").write_text(
            "TÍTULO\nTitle\nDESCRIPCIÓN\nDesc\n", encoding="utf-8"
        )
        with self.assertRaisesRegex(RuntimeError, "sin dejar el archivo MP4"):
            series_scheduler._queue_video(day, pub_at, series, source_dir=tmp_src)

        # Preview branch when today's video is already queued also rejects 0-byte preview MP4
        orig_gen = series_scheduler._generate
        orig_q = series_scheduler._queued_post_for_day

        def fake_empty_gen(d, s, stop, pt, out_dir=None):
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / f"{series_scheduler.VIDEO_PREFIX}-{d}.mp4").write_bytes(b"")

        series_scheduler._generate = fake_empty_gen
        series_scheduler._queued_post_for_day = lambda s, d: {"id": 1}
        self.addCleanup(setattr, series_scheduler, "_generate", orig_gen)
        self.addCleanup(setattr, series_scheduler, "_queued_post_for_day", orig_q)
        series_scheduler.run_series(sid, threading.Event(), day=day, publish_at=pub_at, queue=False, test=False)
        after = series_scheduler.get(sid)
        self.assertEqual(after["status"], "error")
        self.assertIn("sin dejar el archivo MP4", after["message"])

    def test_round10_redact_idempotent_on_quoted_and_json(self):
        sample = '{"error": "access_token=abc", "next": "keep"}'
        expected = '{"error": "access_token=[REDACTED]", "next": "keep"}'
        out1 = app_secrets.redact(sample)
        out2 = app_secrets.redact(out1)
        out3 = app_secrets.redact(out2)
        self.assertEqual(out1, expected)
        self.assertEqual(out2, expected)
        self.assertEqual(out3, expected)

        escaped_kv = r'{\"access_token\": \"abc\", \"next\": \"keep\"}'
        escaped_kv_expected = r'{\"access_token\": \"[REDACTED]\", \"next\": \"keep\"}'
        ek1 = app_secrets.redact(escaped_kv)
        self.assertEqual(ek1, escaped_kv_expected)
        self.assertEqual(app_secrets.redact(ek1), escaped_kv_expected)

        escaped_embedded = r'{"msg": "{\"error\": \"access_token=abc\", \"next\": \"keep\"}"}'
        e1 = app_secrets.redact(escaped_embedded)
        self.assertNotIn("abc", e1)
        self.assertIn("[REDACTED]", e1)
        self.assertIn("keep", e1)
        self.assertEqual(app_secrets.redact(e1), e1)

        self.assertEqual(app_secrets.redact('access_token=[REDACTED]"REAL"'), "access_token=[REDACTED]")
        self.assertEqual(app_secrets.redact('Authorization: Bearer [REDACTED]"REAL"'), "Authorization: Bearer [REDACTED]")
        self.assertEqual(app_secrets.redact('access_token=[REDACTED]"'), 'access_token=[REDACTED]"')
        self.assertEqual(app_secrets.redact('access_token=[REDACTED]": "x"'), 'access_token=[REDACTED]": "x"')

    def test_round10_tiktok_and_meta_retry_http_429(self):
        class Resp:
            def __init__(self, status_code, text="", json_data=None, json_err=False):
                self.status_code = status_code
                self.text = text
                self._json_data = json_data
                self._json_err = json_err

            def json(self):
                if self._json_err:
                    raise ValueError("not json")
                return self._json_data

        for resp in (
            Resp(429, json_data={"error": {"code": "custom_throttle", "message": "slow down"}}),
            Resp(429, json_data=["unexpected"]),
            Resp(429, text="Too Many Requests", json_err=True),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                tiktok._check(resp, "tiktok-test")
            self.assertNotIsInstance(ctx.exception, (PermanentError, AuthError))

        for resp in (
            Resp(429, json_data={"error": {"code": 999, "message": "slow down"}}),
            Resp(429, text="Too Many Requests", json_err=True),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                meta.check(resp, "meta-test")
            self.assertNotIsInstance(ctx.exception, (PermanentError, AuthError))

    def test_round10_create_and_patch_series_running_flag(self):
        headers = {"x-autoshorts": "1", "content-type": "application/json"}
        st, raw = _asgi_request(
            "POST",
            "/api/series",
            headers=headers,
            body=json.dumps({"name": "R10Series", "country": "ES", "language": "es"}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        created = json.loads(raw)
        self.assertIn("running", created)
        self.assertFalse(created["running"])
        sid = created["id"]

        st_p, raw_p = _asgi_request(
            "PATCH",
            f"/api/series/{sid}",
            headers=headers,
            body=json.dumps({"name": "R10SeriesUpdated"}).encode("utf-8"),
        )
        self.assertEqual(st_p, 200)
        patched = json.loads(raw_p)
        self.assertIn("running", patched)
        self.assertFalse(patched["running"])

        with series_scheduler._running_lock:
            series_scheduler.RUNNING[sid] = True
        try:
            st_r, raw_r = _asgi_request(
                "PATCH",
                f"/api/series/{sid}",
                headers=headers,
                body=json.dumps({"name": "R10SeriesRunning"}).encode("utf-8"),
            )
            self.assertEqual(st_r, 200)
            self.assertTrue(json.loads(raw_r)["running"])
        finally:
            with series_scheduler._running_lock:
                series_scheduler.RUNNING.pop(sid, None)

        db.update("series", sid, status="running")
        st_s, raw_s = _asgi_request(
            "PATCH",
            f"/api/series/{sid}",
            headers=headers,
            body=json.dumps({"name": "R10SeriesStatus"}).encode("utf-8"),
        )
        self.assertEqual(st_s, 200)
        self.assertTrue(json.loads(raw_s)["running"])

    def test_round10_rate_limit_regex_underscore_and_too_many_requests(self):
        from app import common

        class Resp:
            def __init__(self, status_code, text):
                self.status_code = status_code
                self.text = text

        for msg in ("api_rate_limit_exceeded", "too_many_requests", "too-many-requests", "TOO_MANY_REQUESTS"):
            with self.assertRaises(RuntimeError) as ctx:
                common.raise_for(Resp(400, msg), "upload")
            self.assertNotIsInstance(ctx.exception, PermanentError)

        with self.assertRaises(PermanentError):
            common.raise_for(Resp(400, "invalid_video_codec"), "upload")

    def test_round10_standard_preview_rejects_missing_or_zero_byte_mp4(self):
        from datetime import timedelta
        sid = db.x(
            "INSERT INTO series(name, kind, enabled, country, language, timezone, publish_time, prepare_minutes, "
            "weekdays, account_ids, options, content, status, created_at, updated_at) "
            "VALUES('R10Preview', 'daily_series', 0, 'ES', 'es', 'Europe/Madrid', '09:00', 30, '0,1,2,3,4,5,6', "
            "'[]', '{}', '{}', 'paused', ?, ?)",
            (time.time(), time.time()),
        )
        series = series_scheduler.get(sid)
        tz = ZoneInfo("Europe/Madrid")
        day = date(2026, 12, 27)
        pub_at = datetime.now(tz) + timedelta(hours=2)
        out = series_scheduler.output_dir(series)
        mp4 = out / f"{series_scheduler.VIDEO_PREFIX}-{day}.mp4"

        orig_gen = series_scheduler._generate
        orig_q = series_scheduler._queued_post_for_day
        series_scheduler._queued_post_for_day = lambda s, d: None
        self.addCleanup(setattr, series_scheduler, "_generate", orig_gen)
        self.addCleanup(setattr, series_scheduler, "_queued_post_for_day", orig_q)

        # Missing MP4
        series_scheduler._generate = lambda d, s, stop, pt, out_dir=None: None
        series_scheduler.run_series(sid, threading.Event(), day=day, publish_at=pub_at, queue=False, test=False)
        after_missing = series_scheduler.get(sid)
        self.assertEqual(after_missing["status"], "error")
        self.assertIn("sin dejar el archivo MP4", after_missing["message"])

        # 0-byte MP4
        def fake_zero(d, s, stop, pt, out_dir=None):
            out.mkdir(parents=True, exist_ok=True)
            mp4.write_bytes(b"")

        series_scheduler._generate = fake_zero
        series_scheduler.run_series(sid, threading.Event(), day=day, publish_at=pub_at, queue=False, test=False)
        after_zero = series_scheduler.get(sid)
        self.assertEqual(after_zero["status"], "error")
        self.assertIn("sin dejar el archivo MP4", after_zero["message"])

        # Non-empty MP4 succeeds
        def fake_ok(d, s, stop, pt, out_dir=None):
            out.mkdir(parents=True, exist_ok=True)
            mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")

        series_scheduler._generate = fake_ok
        series_scheduler.run_series(sid, threading.Event(), day=day, publish_at=pub_at, queue=False, test=False)
        after_ok = series_scheduler.get(sid)
        self.assertEqual(after_ok["status"], "preview")


if __name__ == "__main__":
    unittest.main()
