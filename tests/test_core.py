"""Offline unit and smoke tests: python -m unittest discover tests"""
import json
import os
import shutil
import tempfile
import threading
import time
import unittest

os.environ["AUTOSHORTS_DATA"] = tempfile.mkdtemp()
os.environ["AUTOSHORTS_APP_LINK"] = "https://play.google.com/store/apps/details?id=com.example.app"

import requests  # noqa: E402

from app import db, facebook, instagram, main, meta, series_config, series_scheduler, tiktok, worker  # noqa: E402
from app.common import AuthError, PermanentError  # noqa: E402


def _asgi_request(method, path, headers=None, body=b""):
    """Minimal dependency-free ASGI caller so tests run without httpx."""
    import asyncio
    hdrs = {k.lower(): v for k, v in (headers or {}).items()}
    hdrs.setdefault("host", "127.0.0.1:8790")
    raw_headers = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in hdrs.items()]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8790),
    }
    sent = False
    status = 500
    chunks = []

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    asyncio.run(main.app(scope, receive, send))
    return status, b"".join(chunks)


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

    def test_migration_creates_first_series(self):
        s = db.one("SELECT * FROM series WHERE id=1")
        self.assertEqual((s["country"], s["language"], s["kind"]), ("ES", "es", "daily_electricity"))
        db.init()  # repetible: no duplica la serie ni falla al añadir columnas
        self.assertEqual(db.one("SELECT COUNT(*) AS n FROM series")["n"], 1)

    def test_series_validation(self):
        acc, _ = make_post("instagram")
        cur = series_scheduler.get(1)
        ok = series_config.validate_series({"enabled": 1, "account_ids": [acc]}, cur)
        self.assertEqual(ok["enabled"], 1)
        with self.assertRaises(ValueError):  # sin cuentas no se puede activar
            series_config.validate_series({"enabled": 1, "account_ids": []}, cur)
        with self.assertRaises(ValueError):  # país sin generador todavía
            series_config.validate_series({"enabled": 1, "account_ids": [acc], "country": "FR", "language": "fr"}, cur)
        with self.assertRaises(ValueError):
            series_config.validate_series({"content": {"title_template": "{nope}"}}, cur)

    def test_series_due_window(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        s = series_scheduler.get(1) | {"publish_time": "19:00", "prepare_minutes": 30, "weekdays": "0,1,2,3,4,5,6",
                                       "last_attempt_at": 0, "last_run_date": "", "timezone": "Pacific/Auckland"}
        nz = ZoneInfo("Pacific/Auckland")
        self.assertIsNone(series_scheduler.due(s, datetime(2026, 11, 10, 18, 0, tzinfo=nz)))
        day, at = series_scheduler.due(s, datetime(2026, 11, 10, 18, 40, tzinfo=nz))
        self.assertEqual((str(day), at.hour, at.tzinfo.key), ("2026-11-10", 19, "Pacific/Auckland"))
        catch_up = datetime(2026, 11, 10, 21, 0, tzinfo=nz)  # PC encendido tarde: se recupera y publica ya
        day, at = series_scheduler.due(s, catch_up)
        self.assertEqual(str(day), "2026-11-10")
        self.assertGreater(at, catch_up)
        late = datetime(2026, 11, 10, 23, 30, tzinfo=nz)
        self.assertIsNone(series_scheduler.due(s | {"updated_at": late.timestamp()}, late))  # activada tarde: sin aviso
        self.assertEqual(series_scheduler.get(1)["status"], "paused")

    def test_series_eve_mode(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        mad = ZoneInfo("Europe/Madrid")
        s = series_scheduler.get(1) | {"publish_time": "08:00", "prepare_mode": "eve", "prepare_time": "21:00",
                                       "weekdays": "0,1,2,3,4,5,6", "last_attempt_at": 0, "timezone": "Europe/Madrid"}
        self.assertIsNone(series_scheduler.due(s, datetime(2026, 11, 10, 20, 0, tzinfo=mad)))
        day, at = series_scheduler.due(s, datetime(2026, 11, 10, 21, 5, tzinfo=mad))  # la víspera: vídeo de mañana
        self.assertEqual((str(day), at.hour), ("2026-11-11", 8))
        day, at = series_scheduler.due(s, datetime(2026, 11, 11, 6, 0, tzinfo=mad))  # PC apagado por la noche
        self.assertEqual((str(day), at.hour), ("2026-11-11", 8))
        with self.assertRaises(ValueError):  # antes de que Red Eléctrica publique los precios de mañana
            series_config.validate_series({"prepare_mode": "eve", "prepare_time": "19:00"}, series_scheduler.get(1))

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
            series_scheduler._generate(
                __import__("datetime").date(2026, 11, 10), s, threading.Event(), "08:00"
            )
        self.assertIn("AUTOSHORTS_GENERATOR_SCRIPT", str(ctx.exception))

    def test_health_and_security_middleware(self):
        status, raw = _asgi_request("GET", "/api/health")
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertTrue(body["ok"])
        self.assertTrue(body["db_ok"])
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
        self.assertEqual(thumbs.frame(video, "end", 2, width=160), jpg)  # en caché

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
        self.assertNotIn("#Shorts", sn["title"])  # horizontal: no es un Short

    def test_youtube_edit_needs_scope(self):
        from app import youtube
        with self.assertRaises(PermanentError):
            youtube.update_video({"scopes": youtube.SCOPES.replace(youtube.EDIT_SCOPE, "")}, "x", privacy="public")
        self.assertIn(youtube.EDIT_SCOPE, youtube.SCOPES)

    def test_youtube_tags_fit_limit(self):
        from app import youtube
        tags = youtube._fit_tags(["precio de la luz hoy"] * 2 + [f"etiqueta{i}" for i in range(80)])
        self.assertEqual(tags[0], "precio de la luz hoy")
        self.assertLessEqual(sum(len(t) + (2 if " " in t else 0) for t in tags) + len(tags) - 1, 500)

    def test_meta_caption_drops_shorts_tag(self):
        post = {"title": "Precio hoy #Shorts", "description": "", "tags": "luz, ahorro", "tiktok_caption": "",
                "instagram_caption": ""}
        self.assertEqual(meta.caption(post, "instagram"), "Precio hoy\n\n#luz #ahorro")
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


if __name__ == "__main__":
    unittest.main()
