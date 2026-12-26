"""SSRF koruması: yalnızca http/https, özel ağ ve localhost engeli (yönlendirmeler dahil)."""
import httpx
import pytest

from app.prospecting.services.netguard import SafeFetcher, UnsafeUrlError, check_public_ip, check_url


def _public_resolver(host, port):
    return ["93.184.216.34"]


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.0.0.5", "172.16.3.4", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0",
    "224.0.0.1", "::1", "fc00::1", "fe80::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1", "2002:7f00:1::",
])
def test_private_addresses_are_not_public(address):
    assert check_public_ip(address) is False


@pytest.mark.parametrize("address", ["93.184.216.34", "8.8.8.8", "2606:4700::6810:84e5"])
def test_public_addresses(address):
    assert check_public_ip(address) is True


@pytest.mark.parametrize("url", [
    "ftp://example.com/", "file:///etc/passwd", "gopher://example.com/", "javascript:alert(1)",
    "http://localhost/", "http://intranet.local/", "http://127.0.0.1/", "http://[::1]/",
    "http://example.com:8080/", "http://user:pass@example.com/", "http://169.254.169.254/latest/meta-data",
])
def test_check_url_rejects_unsafe(url):
    with pytest.raises(UnsafeUrlError):
        check_url(url, _public_resolver)


def test_check_url_rejects_host_resolving_to_private():
    with pytest.raises(UnsafeUrlError):
        check_url("https://sneaky.example/", lambda host, port: ["10.1.2.3"])
    # Adreslerden biri bile özelse reddedilir
    with pytest.raises(UnsafeUrlError):
        check_url("https://mixed.example/", lambda host, port: ["93.184.216.34", "127.0.0.1"])


def test_check_url_accepts_public():
    scheme, host, port, ip = check_url("https://www.example.com/kontakt", _public_resolver)
    assert (scheme, host, port, ip) == ("https", "www.example.com", 443, "93.184.216.34")


def _make_fetcher(handler, resolver=_public_resolver, **kwargs):
    return SafeFetcher(resolver=resolver, transport=httpx.MockTransport(handler), **kwargs)


def test_fetch_connects_to_pinned_ip_with_host_header():
    seen = {}

    def handler(request):
        seen["host"] = request.url.host
        seen["header"] = request.headers["host"]
        seen["sni"] = request.extensions.get("sni_hostname")
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, content=b"<p>ok</p>")

    result = _make_fetcher(handler).fetch("https://www.example.com/a?b=1")
    assert result.ok and result.content == b"<p>ok</p>"
    assert seen == {"host": "93.184.216.34", "header": "www.example.com", "sni": "www.example.com"}
    assert result.url == "https://www.example.com/a?b=1"


def test_redirect_to_private_address_is_blocked():
    def handler(request):
        return httpx.Response(302, headers={"location": "http://127.0.0.1:80/admin"})

    result = _make_fetcher(handler).fetch("https://www.example.com/")
    assert result.error == "Adres özel ağa veya yerel makineye çıkıyor; engellendi."
    assert not result.ok


def test_redirect_to_host_resolving_private_is_blocked():
    def resolver(host, port):
        return ["10.0.0.9"] if host == "internal.example" else ["93.184.216.34"]

    def handler(request):
        if request.headers["host"] == "www.example.com":
            return httpx.Response(301, headers={"location": "https://internal.example/"})
        raise AssertionError("özel ağa istek yapılmamalıydı")

    result = _make_fetcher(handler, resolver=resolver).fetch("https://www.example.com/")
    assert result.error and not result.ok


def test_redirect_to_other_scheme_is_blocked():
    def handler(request):
        return httpx.Response(302, headers={"location": "file:///etc/passwd"})

    result = _make_fetcher(handler).fetch("https://www.example.com/")
    assert result.error == "Yalnızca http/https adreslerine gidilir."


def test_safe_redirect_is_followed():
    def handler(request):
        if request.url.path == "/":
            return httpx.Response(301, headers={"location": "/en/"})
        return httpx.Response(200, headers={"content-type": "text/html"}, content=b"en")

    result = _make_fetcher(handler).fetch("https://www.example.com/")
    assert result.ok and result.url == "https://www.example.com/en/"


def test_redirect_loop_stops():
    def handler(request):
        return httpx.Response(302, headers={"location": "/loop"})

    result = _make_fetcher(handler, max_redirects=3).fetch("https://www.example.com/")
    assert result.error == "Çok fazla yönlendirme."


def test_response_size_is_limited():
    def handler(request):
        return httpx.Response(200, headers={"content-type": "text/html"}, content=b"x" * 5000)

    result = _make_fetcher(handler, max_bytes=1000).fetch("https://www.example.com/")
    assert len(result.content) <= 1000


def test_network_error_message_hides_details():
    def handler(request):
        raise httpx.ConnectError("secret-host details", request=request)

    result = _make_fetcher(handler).fetch("https://www.example.com/")
    assert result.error == "Bağlantı hatası (ConnectError)."
