"""Güvenli sayfa indirici (SSRF koruması).

Kurallar:
- Yalnızca http/https ve 80/443 portları.
- Ana bilgisayar adı çözülür; çözülen adreslerden biri bile özel ağ, localhost,
  link-local, çoklu yayın veya ayrılmış aralıktaysa istek yapılmaz.
- Bağlantı, doğrulanan IP adresine kurulur (Host başlığı + TLS SNI asıl adla),
  böylece kontrol ile bağlantı arasında DNS değişse bile (DNS rebinding) özel
  ağa gidilemez.
- Yönlendirmeler otomatik izlenmez; her adım aynı kontrolden geçer.
- Yanıt boyutu ve süresi sınırlıdır.
"""
import ipaddress
import socket
import time
from dataclasses import dataclass
from typing import Callable, List, Optional
from urllib.parse import urljoin, urlsplit

import httpx

USER_AGENT = "Mozilla/5.0 (compatible; ProspectBot/1.0)"
ROBOTS_AGENT = "ProspectBot"

ALLOWED_SCHEMES = {"http", "https"}
ALLOWED_PORTS = {80, 443}
_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home", ".intranet", ".corp")
_REDIRECT_CODES = {301, 302, 303, 307, 308}


class UnsafeUrlError(Exception):
    """Adres güvenlik kurallarına uymuyor (şema, port, özel ağ vb.)."""


@dataclass
class FetchResult:
    url: str                       # Yönlendirmelerden sonraki son adres
    status_code: Optional[int]
    content_type: str
    content: bytes
    charset: Optional[str]
    error: Optional[str] = None    # Ağ/güvenlik hatası (kullanıcıya gösterilebilir, gizli bilgi içermez)

    @property
    def ok(self) -> bool:
        return self.error is None and self.status_code is not None and 200 <= self.status_code < 300


def check_public_ip(value: str) -> bool:
    # IP adresi herkese açık internette mi? (özel, loopback, link-local, ayrılmış değil)
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped:
            address = address.ipv4_mapped
        elif address.sixtofour:
            address = address.sixtofour
    if address.is_multicast or address.is_reserved or address.is_unspecified:
        return False
    return address.is_global


def resolve_host(host: str, port: int) -> List[str]:
    # Ana bilgisayar adını IP adreslerine çöz (sıra korunur, tekrarlar atılır)
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    seen = []
    for info in infos:
        address = info[4][0].split("%")[0]
        if address not in seen:
            seen.append(address)
    return seen


def check_url(url: str, resolver: Callable[[str, int], List[str]] = resolve_host):
    # Adresi doğrula; (şema, host, port, güvenli IP) döndür, uygun değilse UnsafeUrlError
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise UnsafeUrlError("Adres çözümlenemedi.") from exc
    scheme = (parts.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        raise UnsafeUrlError("Yalnızca http/https adreslerine gidilir.")
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        raise UnsafeUrlError("Adreste ana bilgisayar adı yok.")
    if parts.username or parts.password:
        raise UnsafeUrlError("Kullanıcı adı/şifre içeren adreslere gidilmez.")
    port = port or (443 if scheme == "https" else 80)
    if port not in ALLOWED_PORTS:
        raise UnsafeUrlError("Yalnızca 80 ve 443 portlarına gidilir.")
    if host == "localhost" or host.endswith(_BLOCKED_SUFFIXES):
        raise UnsafeUrlError("Yerel ağ adreslerine gidilmez.")
    try:
        ipaddress.ip_address(host)
        addresses = [host]
    except ValueError:
        try:
            addresses = resolver(host, port)
        except (OSError, UnicodeError) as exc:
            raise UnsafeUrlError("Alan adı çözülemedi.") from exc
    if not addresses:
        raise UnsafeUrlError("Alan adı çözülemedi.")
    if not all(check_public_ip(address) for address in addresses):
        raise UnsafeUrlError("Adres özel ağa veya yerel makineye çıkıyor; engellendi.")
    return scheme, host, port, addresses[0]


def _build_pinned_url(scheme: str, ip: str, port: int, url: str) -> str:
    # İsteği doğrulanmış IP'ye yönlendiren adres (yol ve sorgu aynen korunur)
    parts = urlsplit(url)
    host = f"[{ip}]" if ":" in ip else ip
    default_port = 443 if scheme == "https" else 80
    netloc = host if port == default_port else f"{host}:{port}"
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    return f"{scheme}://{netloc}{path}"


class SafeFetcher:
    """Tek tek sayfa indiren, her adımda SSRF kontrolü yapan istemci."""

    def __init__(self, timeout: float = 10.0, max_bytes: int = 2_000_000, max_redirects: int = 5,
                 resolver: Callable[[str, int], List[str]] = resolve_host,
                 transport: Optional[httpx.BaseTransport] = None):
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.max_redirects = max_redirects
        self.resolver = resolver
        # trust_env=False: ortamdaki proxy ayarları kontrolü atlatmasın
        self.client = httpx.Client(follow_redirects=False, trust_env=False, transport=transport,
                                   timeout=httpx.Timeout(timeout, connect=min(timeout, 5.0)))

    def close(self):
        self.client.close()

    def fetch(self, url: str, accept: str = "text/html,application/xhtml+xml") -> FetchResult:
        # Sayfayı indir; yönlendirmeleri tek tek doğrulayarak izle
        current = url
        for _hop in range(self.max_redirects + 1):
            try:
                scheme, host, port, ip = check_url(current, self.resolver)
            except UnsafeUrlError as exc:
                return FetchResult(current, None, "", b"", None, str(exc))
            default_port = 443 if scheme == "https" else 80
            headers = {
                "Host": host if port == default_port else f"{host}:{port}",
                "User-Agent": USER_AGENT,
                "Accept": accept,
                "Accept-Language": "en;q=0.9,*;q=0.5",
            }
            target = _build_pinned_url(scheme, ip, port, current)
            extensions = {"sni_hostname": host} if scheme == "https" else {}
            started = time.monotonic()
            try:
                with self.client.stream("GET", target, headers=headers, extensions=extensions) as response:
                    if response.status_code in _REDIRECT_CODES:
                        location = response.headers.get("location")
                        if not location:
                            return FetchResult(current, response.status_code, "", b"", None,
                                               "Yönlendirme adresi yok.")
                        current = urljoin(current, location.strip())
                        continue
                    content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
                    chunks, size = [], 0
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > self.max_bytes:
                            break
                        chunks.append(chunk)
                        if time.monotonic() - started > self.timeout * 2:
                            return FetchResult(current, response.status_code, content_type, b"", None,
                                               "Sayfa zaman aşımına uğradı.")
                    return FetchResult(current, response.status_code, content_type, b"".join(chunks),
                                       response.charset_encoding)
            except httpx.TimeoutException:
                return FetchResult(current, None, "", b"", None, "Sayfa zaman aşımına uğradı.")
            except httpx.HTTPError as exc:
                # Hata metni adres içerebilir; yalnızca türünü bildir
                if "CERTIFICATE" in str(exc).upper():
                    return FetchResult(current, None, "", b"", None, "SSL sertifikası doğrulanamadı.")
                return FetchResult(current, None, "", b"", None, f"Bağlantı hatası ({type(exc).__name__}).")
        return FetchResult(current, None, "", b"", None, "Çok fazla yönlendirme.")
