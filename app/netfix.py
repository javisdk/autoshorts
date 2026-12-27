"""Respaldo de DNS: si el resolvedor del sistema falla (en este PC se cae a ratos durante horas), se resuelve
el nombre por DNS sobre HTTPS contra 1.1.1.1 y 8.8.8.8, que se alcanzan por IP sin necesitar DNS.
Solo actúa cuando el sistema falla; el certificado TLS del servicio final se sigue comprobando igual."""
import json
import socket
import ssl
import threading
import time
import urllib.request

_original = socket.getaddrinfo
_cache = {}  # host -> (caduca, [ips])
_lock = threading.Lock()
PROVIDERS = ("https://1.1.1.1/dns-query?name={}&type={}", "https://8.8.8.8/resolve?name={}&type={}")


def _doh(host):
    ips = []
    for qtype in ("A", "AAAA"):
        for url in PROVIDERS:
            try:
                req = urllib.request.Request(url.format(host, qtype), headers={"Accept": "application/dns-json"})
                # Llamada por IP: no pasa por getaddrinfo con nombre, así que no hay recursión.
                with urllib.request.urlopen(req, timeout=8, context=ssl.create_default_context()) as r:
                    data = json.load(r)
                ips += [a["data"] for a in data.get("Answer", []) if a.get("type") in (1, 28)]
                break
            except Exception:
                continue
    return ips


def _getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    try:
        return _original(host, port, family, type, proto, flags)
    except socket.gaierror:
        if not isinstance(host, str) or not host or host.replace(".", "").isdigit() or ":" in host:
            raise
        with _lock:
            hit = _cache.get(host)
        if not hit or hit[0] < time.time():
            ips = _doh(host)
            if not ips:
                raise
            hit = (time.time() + 300, ips)
            with _lock:
                _cache[host] = hit
        out = []
        for ip in hit[1]:
            try:
                out += _original(ip, port, family, type, proto, flags | socket.AI_NUMERICHOST)
            except socket.gaierror:
                continue
        if not out:
            raise
        return out


def install():
    socket.getaddrinfo = _getaddrinfo
