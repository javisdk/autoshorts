"""Miniaturas: fotogramas del vídeo para elegirlas en el panel y para subirlas a YouTube.
Por defecto se usa el último fotograma como cierre."""
import hashlib
import math
import os
import subprocess
import tempfile
from pathlib import Path

from . import db

CACHE = db.DATA_DIR / "thumbs"


def resolve(at, duration):
    """'end' / 'start' / segundos -> segundo concreto dentro del vídeo."""
    duration = float(duration or 0)
    if at in (None, "", "end"):
        return max(0.0, duration - 0.15) if duration else None
    if at == "start":
        return 0.0
    t = float(at)
    if not math.isfinite(t):
        raise ValueError("Momento no válido")
    return min(max(0.0, t), max(0.0, duration - 0.05)) if duration else max(0.0, t)


def frame(video_path, at, duration, width=1280):
    """Extrae un JPEG (<2 MB, ancho máx. `width`) del momento pedido y devuelve su ruta en caché."""
    t = resolve(at, duration)
    width = min(max(int(width), 160), 1280)
    CACHE.mkdir(parents=True, exist_ok=True)
    os.chmod(CACHE, 0o700)
    src = Path(video_path).resolve()
    st = src.stat()
    digest = hashlib.sha256(
        f"{src}:{st.st_size}:{st.st_mtime_ns}:{'end' if t is None else f'{t:.2f}'}:{width}".encode("utf-8")
    ).hexdigest()[:24]
    key = f"{digest}.jpg"
    out = db.safe_child_path(CACHE, CACHE / key)
    if out is None:
        raise ValueError("Ruta de miniatura no válida")
    if out.is_file() and out.stat().st_size > 0:
        return out
    seek = ["-sseof", "-0.2"] if t is None else ["-ss", f"{t:.3f}"]
    fd, tmp_name = tempfile.mkstemp(prefix=".thumb-", suffix=".jpg", dir=str(CACHE))
    if hasattr(os, "fchmod"):
        os.fchmod(fd, 0o600)
    os.close(fd)
    try:
        for q in (2, 5, 9):
            subprocess.run(["ffmpeg", "-v", "error", "-y", *seek, "-i", str(src), "-frames:v", "1",
                            "-vf", f"scale='min({width},iw)':-2", "-q:v", str(q), tmp_name],
                           check=True, capture_output=True, timeout=60)
            sz = os.path.getsize(tmp_name)
            if sz == 0:
                raise RuntimeError("ffmpeg generó una miniatura vacía")
            if sz < 2_000_000:
                break
        if os.path.getsize(tmp_name) == 0:
            raise RuntimeError("ffmpeg generó una miniatura vacía")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, out)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    candidates = []
    for p in CACHE.glob("*.jpg"):
        try:
            candidates.append((p.stat().st_mtime, p))
        except FileNotFoundError:
            continue
    for _, old in sorted(candidates)[:-300]:
        old.unlink(missing_ok=True)
    return out
