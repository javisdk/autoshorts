"""Respaldo opcional de DNS: si el resolvedor del sistema falla, se resuelve el nombre por DNS sobre HTTPS
contra 1.1.1.1 y 8.8.8.8, accesibles por IP. Solo actúa cuando el sistema falla y con AUTOSHORTS_DNS_FALLBACK=1;
el certificado TLS del servicio final se sigue comprobando igual."""
import ipaddress
import json
import socket
import ssl
import threading
import time
import urllib.request
from urllib.parse import quote

_original = socket.getaddrinfo
_cache = {}  # host -> (caduca, [ips])
_lock = threading.Lock()
PROVIDERS = ("https://1.1.1.1/dns-query?name={}&type={}", "https://8.8.8.8/resolve?name={}&type={}")


def _doh(host):
    encoded = quote(host, safe="")
    ips = []
    for qtype in ("A", "AAAA"):
        for url in PROVIDERS:
            try:
                req = urllib.request.Request(url.format(encoded, qtype), headers={"Accept": "application/dns-json"})
                # Llamada por IP: no pasa por getaddrinfo con nombre, así que no hay recursión.
                with urllib.request.urlopen(req, timeout=8, context=ssl.create_default_context()) as r:
                    data = json.load(r)
                got_any = False
                for ans in data.get("Answer", []):
                    if ans.get("type") in (1, 28):
                        raw_ip = str(ans.get("data", "")).strip()
                        try:
                            ipaddress.ip_address(raw_ip)
                        except ValueError:
                            continue
                        ips.append(raw_ip)
                        got_any = True
                if got_any:
                    break
            except Exception:
                continue
    return ips


def _getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    try:
        return _original(host, port, family, type, proto, flags)
    except socket.gaierror:
        if (not isinstance(host, str) or not host or any(c.isspace() or ord(c) < 32 for c in host)
                or host.replace(".", "").isdigit() or ":" in host):
            raise
        with _lock:
            hit = _cache.get(host)
        if not hit or hit[0] < time.time():
            ips = _doh(host)
            if not ips:
                raise
            hit = (time.time() + 300, ips)
            with _lock:
                if len(_cache) >= 512:
                    oldest_key = min(_cache, key=lambda k: _cache[k][0])
                    _cache.pop(oldest_key, None)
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
