"""Tarayıcı: robots.txt, sayfa seçimi, 10 sayfa sınırı, tedarikçi formu."""
from app.prospecting.services.crawler import classify_link, crawl_site
from app.prospecting.services.netguard import FetchResult


class FakeFetcher:
    """Adres → (durum kodu, içerik) sözlüğünden yanıt veren sahte indirici."""

    def __init__(self, pages, robots=(404, "")):
        self.pages = dict(pages)
        self.robots = robots
        self.requested = []

    def fetch(self, url, accept="text/html"):
        self.requested.append(url)
        if url.endswith("/robots.txt"):
            status, body = self.robots
            return FetchResult(url, status, "text/plain", body.encode(), "utf-8")
        if url not in self.pages:
            return FetchResult(url, 404, "text/html", b"", "utf-8")
        status, body = self.pages[url]
        return FetchResult(url, status, "text/html", body.encode("utf-8"), "utf-8")


HOME = "https://www.drogerie-example.de/"
HOME_HTML = """
<html><head><title>Drogerie Example</title></head><body>
<a href="/kontakt">Kontakt</a> <a href="/impressum">Impressum</a> <a href="/ueber-uns">Über uns</a>
<a href="/lieferanten">Für Lieferanten</a> <a href="/produkte/spuelmaschine">Spülmaschine</a>
<a href="https://www.facebook.com/drogerie">Facebook</a> <a href="https://other-site.example/kontakt">Partner</a>
<a href="/katalog.pdf">Katalog</a>
<script>var x = "ignore@script.example";</script>
</body></html>
"""


def _site():
    return {
        HOME: (200, HOME_HTML),
        HOME + "kontakt": (200, "<p>Fragen? <a href='mailto:info@drogerie-example.de'>Schreiben</a></p>"),
        HOME + "impressum": (200, "<p>Geschäftsführer ... E-Mail: office@drogerie-example.de</p>"),
        HOME + "ueber-uns": (200, "<p>Wir sind eine Drogeriekette mit 120 Filialen.</p>"),
        HOME + "lieferanten": (200, "<h1>Lieferant werden</h1><p>Einkauf: einkauf@drogerie-example.de</p>"
                                    "<form action='/lieferanten/anmelden'><input name='firma'></form>"),
    }


def test_crawl_collects_pages_emails_and_supplier_form():
    fetcher = FakeFetcher(_site())
    result = crawl_site(HOME, fetcher, country="DE")
    kinds = {page.url: page.kind for page in result.pages}
    assert kinds[HOME] == "ana"
    assert kinds[HOME + "kontakt"] == "iletisim"
    assert kinds[HOME + "impressum"] == "kunye"
    assert kinds[HOME + "lieferanten"] == "tedarikci"
    assert kinds[HOME + "ueber-uns"] == "hakkimizda"
    emails = {item.email: item for item in result.emails}
    assert set(emails) == {"info@drogerie-example.de", "office@drogerie-example.de", "einkauf@drogerie-example.de"}
    assert result.emails[0].email == "einkauf@drogerie-example.de"   # öncelik sırası
    assert emails["einkauf@drogerie-example.de"].source_url == HOME + "lieferanten"
    assert result.supplier_form_url == HOME + "lieferanten"
    # Dış siteler, sosyal medya ve PDF taranmaz; script içeriği metne girmez
    assert not any("facebook" in url or "other-site" in url or url.endswith(".pdf") for url in fetcher.requested)
    assert all("ignore@script.example" not in page.text for page in result.pages)


def test_robots_disallow_blocks_crawl():
    fetcher = FakeFetcher(_site(), robots=(200, "User-agent: *\nDisallow: /\n"))
    result = crawl_site(HOME, fetcher)
    assert result.blocked_by_robots and result.pages == []
    assert fetcher.requested == [HOME + "robots.txt"]


def test_robots_disallowed_path_is_skipped():
    fetcher = FakeFetcher(_site(), robots=(200, "User-agent: *\nDisallow: /impressum\n"))
    result = crawl_site(HOME, fetcher)
    assert HOME + "impressum" not in fetcher.requested
    assert any(page.url == HOME + "kontakt" for page in result.pages)


def test_robots_server_error_means_disallow_all():
    fetcher = FakeFetcher(_site(), robots=(503, ""))
    result = crawl_site(HOME, fetcher)
    assert result.blocked_by_robots and result.pages == []


def test_page_limit_is_respected():
    links = "".join(f'<a href="/kontakt-{i}">Kontakt {i}</a><a href="/about-{i}">About {i}</a>'
                    f'<a href="/impressum-{i}">Impressum</a><a href="/supplier-{i}">Supplier</a>' for i in range(10))
    pages = {HOME: (200, f"<body>{links}</body>")}
    for kind in ("kontakt", "about", "impressum", "supplier"):
        for i in range(10):
            pages[f"{HOME}{kind}-{i}"] = (200, f"<p>{kind} {i}</p>")
    fetcher = FakeFetcher(pages)
    result = crawl_site(HOME, fetcher, max_pages=10)
    page_requests = [url for url in fetcher.requested if not url.endswith("robots.txt")]
    assert len(result.pages) <= 10 and len(page_requests) <= 10


def test_home_page_failure_stops_crawl():
    fetcher = FakeFetcher({})
    result = crawl_site(HOME, fetcher)
    assert result.pages == [] and result.errors


def test_fallback_paths_when_no_links():
    pages = {HOME: (200, "<p>Willkommen</p>"), HOME + "impressum": (200, "<p>kontakt@drogerie-example.de</p>")}
    fetcher = FakeFetcher(pages)
    result = crawl_site(HOME, fetcher, country="DE")
    assert HOME + "impressum" in fetcher.requested
    assert [item.email for item in result.emails] == ["kontakt@drogerie-example.de"]


def test_external_supplier_portal_link_is_recorded_not_crawled():
    pages = {HOME: (200, '<a href="https://supplier.ariba-example.com/register">Become a supplier</a>')}
    fetcher = FakeFetcher(pages)
    result = crawl_site(HOME, fetcher)
    assert result.supplier_form_url == "https://supplier.ariba-example.com/register"
    assert result.supplier_form_found_on == HOME
    assert "https://supplier.ariba-example.com/register" not in fetcher.requested


def test_classify_link():
    assert classify_link("https://x.de/de/kontakt/", "") == "iletisim"
    assert classify_link("https://x.fr/mentions-legales", "") == "kunye"
    assert classify_link("https://x.pl/strona", "Dla dostawców") == "tedarikci"
    assert classify_link("https://x.it/chi-siamo", "") == "hakkimizda"
    assert classify_link("https://x.de/produkte", "Produkte") is None


def test_private_label_page_with_contact_form_is_not_supplier_form():
    pages = {
        HOME: (200, '<a href="/private-label-capsules">Private label</a>'),
        HOME + "private-label-capsules": (200, "<title>Private label</title><form><input name='mail'></form>"),
    }
    result = crawl_site(HOME, FakeFetcher(pages))
    assert any(page.kind == "markalar" for page in result.pages)
    assert result.supplier_form_url is None


def test_bot_protection_is_reported():
    blocked = FakeFetcher({HOME: (403, "<p>Bitte bestätigen</p>")})
    result = crawl_site(HOME, blocked)
    assert result.pages == [] and "engelliyor (HTTP 403)" in result.errors[0]
    challenge = FakeFetcher({HOME: (200, "<p>Client Challenge — please verify you are human</p>")})
    result = crawl_site(HOME, challenge)
    assert result.pages == [] and "bot doğrulaması" in result.errors[0]
