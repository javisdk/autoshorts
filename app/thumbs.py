"""Miniaturas: fotogramas del vídeo para elegirlas en el panel y para subirlas a YouTube.
Por defecto se usa el último fotograma como cierre."""
import subprocess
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
    return min(max(0.0, t), max(0.0, duration - 0.05)) if duration else max(0.0, t)


def frame(video_path, at, duration, width=1280):
    """Extrae un JPEG (<2 MB, ancho máx. `width`) del momento pedido y devuelve su ruta en caché."""
    t = resolve(at, duration)
    CACHE.mkdir(parents=True, exist_ok=True)
    src = Path(video_path)
    key = f"{src.stem}-{src.stat().st_size}-{'end' if t is None else f'{t:.2f}'}-{width}.jpg"
    out = CACHE / key
    if out.is_file():
        return out
    seek = ["-sseof", "-0.2"] if t is None else ["-ss", f"{t:.3f}"]
    for q in (2, 5, 9):
        subprocess.run(["ffmpeg", "-v", "error", "-y", *seek, "-i", str(src), "-frames:v", "1",
                        "-vf", f"scale='min({width},iw)':-2", "-q:v", str(q), str(out)],
                       check=True, capture_output=True, timeout=60)
        if out.stat().st_size < 2_000_000:
            break
    for old in sorted(CACHE.glob("*.jpg"), key=lambda p: p.stat().st_mtime)[:-300]:
        old.unlink()
    return out
