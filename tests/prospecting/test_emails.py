"""Mail adresi çıkarma: yalnızca sayfada yazan adresler; kalıptan adres türetilmez."""
from bs4 import BeautifulSoup

from app.prospecting.services.emails import (
    MxCache, check_plausible, classify_email, extract_emails, merge_found_emails, normalize_email,
)


def _extract(html, url="https://shop.example.de/kontakt", kind="iletisim"):
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ", strip=True)
    return {item.email: item for item in merge_found_emails([extract_emails(soup, text, url, kind)])}


def test_mailto_and_plain_text_are_found():
    found = _extract("""
        <p>Schreiben Sie uns: <a href="mailto:Info@Shop.Example.de?subject=Hallo">E-Mail</a></p>
        <p>Einkauf Drogerie: Anna Müller, a.mueller@shop.example.de</p>
    """)
    assert set(found) == {"info@shop.example.de", "a.mueller@shop.example.de"}
    assert found["info@shop.example.de"].category == "genel"
    assert found["a.mueller@shop.example.de"].category == "satin_alma_kisi"
    assert found["a.mueller@shop.example.de"].source_url == "https://shop.example.de/kontakt"


def test_obfuscated_and_cloudflare_addresses():
    # "einkauf [at] firma [dot] de" sayfada yazılıdır; çözmek tahmin değildir
    key = 0x42
    encoded = "%02x" % key + "".join("%02x" % (ord(char) ^ key) for char in "buyer@market.example.pl")
    found = _extract(f"""
        <p>Purchasing: einkauf [at] firma-example [dot] de</p>
        <span class="__cf_email__" data-cfemail="{encoded}">[email protected]</span>
    """)
    assert "einkauf@firma-example.de" in found
    assert found["einkauf@firma-example.de"].category == "satin_alma_departman"
    assert "buyer@market.example.pl" in found


def test_no_address_is_invented_from_names():
    # Sayfada kişi adı ve alan adı var ama adres yok → sonuç boş olmalı
    found = _extract("<p>Head of Purchasing: Jan Kowalski. Website: www.market-example.pl</p>",
                     url="https://www.market-example.pl/o-nas", kind="hakkimizda")
    assert found == {}


def test_junk_addresses_are_skipped():
    found = _extract("""
        <img src="logo@2x.png"> logo@2x.png sprite@3x.webp
        <p>noreply@shop.example.de user@example.com 1a2b3c4d5e6f7a8b9c0d1e2f@sentry.wixpress.com</p>
    """)
    assert found == {}


def test_best_category_wins_across_pages():
    page_one = extract_emails(BeautifulSoup("", "html.parser"), "Kontakt: m.schulz@shop.example.de",
                              "https://shop.example.de/", "ana")
    page_two = extract_emails(BeautifulSoup("", "html.parser"),
                              "Category Manager Private Label: m.schulz@shop.example.de",
                              "https://shop.example.de/team", "hakkimizda")
    merged = merge_found_emails([page_one, page_two])
    assert len(merged) == 1
    assert merged[0].category == "satin_alma_kisi"
    assert merged[0].source_url == "https://shop.example.de/team"
    assert set(merged[0].sources) == {"https://shop.example.de/", "https://shop.example.de/team"}


def test_mailto_anchor_name_is_kept():
    found = _extract('<a href="mailto:p.nowak@market.example.pl">Piotr Nowak</a>')
    assert found["p.nowak@market.example.pl"].person_name == "Piotr Nowak"


def test_classification_rules():
    assert classify_email("einkauf@x.de") == "satin_alma_departman"
    assert classify_email("procurement@x.com") == "satin_alma_departman"
    assert classify_email("info@x.de") == "genel"
    assert classify_email("sales@x.de") == "diger"
    assert classify_email("jobs@x.de") == "ilgisiz"
    assert classify_email("datenschutz@x.de") == "ilgisiz"
    assert classify_email("j.smith@x.com") == "kisi"
    assert classify_email("j.smith@x.com", "Buyer household & cleaning") == "satin_alma_kisi"


def test_normalize_email():
    assert normalize_email(" Info@Example.DE. ") == "info@example.de"
    assert normalize_email("mailto:a@b.co") == "a@b.co"
    assert normalize_email("a..b@x.de") is None
    assert normalize_email("no-at-sign.de") is None
    assert normalize_email("a@b@c.de") is None
    assert normalize_email("x@localhost") is None
    assert check_plausible("info@firma.de") is True
    assert check_plausible("logo@2x.png") is False


def test_mx_cache_asks_once_per_domain():
    calls = []

    def checker(domain):
        calls.append(domain)
        return domain != "dead.example"

    cache = MxCache(checker)
    assert cache.check("a@firma.de") is True
    assert cache.check("b@firma.de") is True
    assert cache.check("c@dead.example") is False
    assert calls == ["firma.de", "dead.example"]
