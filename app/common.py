"""Errores compartidos y utilidades HTTP para las integraciones."""
import re

import requests

from . import secrets as app_secrets

TIMEOUT = (15, 120)  # (conexión, lectura) en segundos
_RATE_LIMIT_RE = re.compile(r"(?<![A-Za-z0-9])rate[\s_-]*limit|(?<![A-Za-z0-9])too[\s_-]+many[\s_-]+requests(?![A-Za-z0-9])", re.I)


class AuthError(Exception):
    """El token ya no sirve: hay que reconectar la cuenta. No se reintenta."""


class PermanentError(Exception):
    """Error que no se arregla reintentando (vídeo inválido, permiso denegado...)."""


class _NoRedirectSession(requests.Session):
    """Session subclass that disables HTTP redirects by default."""

    def request(self, method, url, **kwargs):
        kwargs.setdefault("allow_redirects", False)
        return super().request(method, url, **kwargs)

    def get(self, url, **kwargs):
        kwargs.setdefault("allow_redirects", False)
        return super().get(url, **kwargs)

    def options(self, url, **kwargs):
        kwargs.setdefault("allow_redirects", False)
        return super().options(url, **kwargs)


def session():
    s = _NoRedirectSession()
    s.headers["User-Agent"] = "autoshorts/1.0"
    return s


def raise_for(resp, what):
    """Clasifica errores HTTP: 3xx -> reintentable, 401 -> AuthError, 4xx -> PermanentError, resto -> reintentable."""
    if 300 <= resp.status_code < 400:
        raise RuntimeError(f"Redirección inesperada ({resp.status_code}) en {what}")
    if resp.status_code < 400:
        return
    body = app_secrets.redact(resp.text[:600])
    if resp.status_code == 401:
        raise AuthError(f"{what}: no autorizado ({body})")
    if (
        resp.status_code in (400, 403, 404, 413, 422)
        and "quota" not in body.lower()
        and not _RATE_LIMIT_RE.search(body)
    ):
        raise PermanentError(f"{what}: HTTP {resp.status_code} {body}")
    raise RuntimeError(f"{what}: HTTP {resp.status_code} {body}")
