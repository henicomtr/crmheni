"""Mükerrer kontrolü: ad/alan adı normalizasyonu ve eşleşme kuralları."""
import pytest

from app.prospecting.models import Prospect
from app.prospecting.services.dedupe import (
    extract_domain, find_duplicate, normalize_company_name, normalize_website,
)


@pytest.mark.parametrize("raw, expected", [
    ("Müller GmbH & Co. KG", "muller"),
    ("MÜLLER gmbh", "muller"),
    ("Carrefour S.A.", "carrefour"),
    ("Biedronka Sp. z o.o.", "biedronka"),
    ("Şok Marketler Ticaret A.Ş.", "sok marketler"),
    ("Tesco PLC", "tesco"),
    ("  Lidl  Stiftung ", "lidl stiftung"),
    ("AB Group", "ab group"),          # tamamen eklerden oluşan ad korunur
    ("", ""),
    (None, ""),
])
def test_normalize_company_name(raw, expected):
    assert normalize_company_name(raw) == expected


@pytest.mark.parametrize("raw, expected", [
    ("https://www.Example.co.uk/tr/iletisim", "example.co.uk"),
    ("example.com", "example.com"),
    ("http://shop.example.de:8080", "shop.example.de"),
    ("www.müller.de", "xn--mller-kva.de"),
    ("https://www.facebook.com/somestore", None),
    ("linkedin.com/company/x", None),
    ("not a url", None),
    ("", None),
    (None, None),
])
def test_extract_domain(raw, expected):
    assert extract_domain(raw) == expected


def test_normalize_website_adds_scheme():
    assert normalize_website("example.com") == "https://example.com"
    assert normalize_website("http://example.com") == "http://example.com"
    assert normalize_website("  ") is None


def _add(db, name, country, domain=None):
    prospect = Prospect(name=name, name_normalized=normalize_company_name(name), country=country,
                        domain=domain, website=f"https://{domain}" if domain else None, status="yeni",
                        source="elle")
    db.add(prospect)
    db.commit()
    return prospect


def test_duplicate_by_domain_ignores_name_and_country(db):
    existing = _add(db, "Alpha Market", "DE", "alpha.de")
    assert find_duplicate(db, "alpha.de", "tamamen baska", "FR").id == existing.id


def test_duplicate_by_name_and_country_when_no_domain(db):
    existing = _add(db, "Beta Handel GmbH", "AT")
    assert find_duplicate(db, None, normalize_company_name("BETA HANDEL"), "AT").id == existing.id
    # Farklı ülke: mükerrer değil
    assert find_duplicate(db, None, normalize_company_name("Beta Handel"), "DE") is None


def test_name_match_with_one_side_missing_domain_is_duplicate(db):
    existing = _add(db, "Gamma Stores", "GB")          # mevcut kaydın sitesi yok
    assert find_duplicate(db, "gamma.co.uk", "gamma stores", "GB").id == existing.id


def test_same_name_different_domains_is_not_duplicate(db):
    _add(db, "Delta", "NL", "delta-food.nl")
    assert find_duplicate(db, "delta-clean.nl", "delta", "NL") is None


def test_exclude_self_when_editing(db):
    existing = _add(db, "Epsilon", "BE", "epsilon.be")
    assert find_duplicate(db, "epsilon.be", "epsilon", "BE", exclude_id=existing.id) is None
