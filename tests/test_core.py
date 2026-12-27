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
            raw = _raw_db_bytes(legacy_db)
            for plain in (plain_secret, plain_token, plain_refresh):
                self.assertNotIn(plain.encode("utf-8"), raw)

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
            status_code, headers, text = 200, {"Location": "https://upload/x"}, ""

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


if __name__ == "__main__":
    unittest.main()
