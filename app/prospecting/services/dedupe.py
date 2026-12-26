"""Mükerrer kontrolü.

Kural: önce web alan adı; alan adı yoksa normalize edilmiş firma adı + ülke.
İki kaydın da alan adı varsa ve farklıysa aynı ada rağmen farklı firma sayılır
(ör. aynı adlı iki farklı ülke şubesi zaten ülkeyle ayrılır).
Ayrıca mevcut CRM kayıtlarıyla (customers, quote_requests) benzerlik uyarısı üretir;
bu uyarı kaydı engellemez.
"""
import re
import unicodedata
from typing import Optional
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from ..models import Prospect

# Firma sitesi olamayacak ortak alan adları (sosyal medya, pazar yeri, harita vb.)
_SHARED_HOSTS = {
    "facebook.com", "instagram.com", "linkedin.com", "twitter.com", "x.com", "youtube.com",
    "google.com", "maps.google.com", "goo.gl", "bit.ly", "wa.me", "whatsapp.com",
    "amazon.com", "ebay.com", "alibaba.com", "europages.com", "kompass.com", "yelp.com",
    "sites.google.com", "wixsite.com", "blogspot.com", "wordpress.com", "tiktok.com",
}

# Ad karşılaştırmasında atılan şirket türü ekleri (normalize edilmiş, noktasız hâlleri)
_LEGAL_SUFFIXES = {
    "gmbh", "mbh", "ag", "kg", "ohg", "ug", "co", "kgaa", "ltd", "limited", "llc", "inc", "corp",
    "corporation", "plc", "lp", "llp", "sa", "sas", "sarl", "sl", "slu", "srl", "spa", "snc",
    "bv", "nv", "vof", "ab", "as", "asa", "oy", "oyj", "aps", "sp", "z", "oo", "zoo", "spzoo",
    "sro", "as", "doo", "dd", "ad", "ood", "eood", "kft", "zrt", "nyrt", "ou", "uab", "sia",
    "sti", "anonim", "sirketi", "ve", "tic", "san", "ticaret", "sanayi", "ltdsti", "pty",
    "company", "group", "the", "and", "und", "et", "y", "e", "srls", "sae", "wll", "fze", "fzco",
    "fzc", "est", "jsc", "pjsc", "ooo", "zao", "tov", "pvt", "bhd", "sdn", "kk", "cv",
}


def fold_text(text: str) -> str:
    # Aksanları ve Türkçe harf farklarını kaldır, küçük harfe çevir
    text = text.replace("İ", "i").replace("I", "ı").lower().replace("ı", "i")
    text = text.replace("ß", "ss").replace("ø", "o").replace("æ", "ae").replace("ł", "l")
    text = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def normalize_company_name(name: Optional[str]) -> str:
    # "Müller GmbH & Co. KG" → "muller"; boş girdide boş string
    if not name:
        return ""
    text = fold_text(name).replace("&", " ")
    # "S.A.", "Sp. z o.o." gibi noktalı kısaltmaları birleştir
    text = re.sub(r"\b([a-z])\.(?=[a-z]\.)", r"\1", text)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    words = text.split()
    kept = [word for word in words if word not in _LEGAL_SUFFIXES]
    # Ad tamamen eklerden oluşuyorsa (ör. "AB Group") orijinal kelimeleri koru
    return " ".join(kept or words)


def extract_domain(url: Optional[str]) -> Optional[str]:
    # "https://www.Example.co.uk/tr/" → "example.co.uk"; ortak site veya geçersizse None
    if not url:
        return None
    raw = url.strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = "http://" + raw
    try:
        host = urlsplit(raw).hostname or ""
    except ValueError:
        return None
    host = host.strip(".").lower()
    if host.startswith("www."):
        host = host[4:]
    try:
        # Türkçe/aksanlı alan adlarını punycode'a çevir (müller.de → xn--mller-kva.de)
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        return None
    if "." not in host or not re.fullmatch(r"[a-z0-9.-]+", host):
        return None
    if host in _SHARED_HOSTS or host in _FREE_MAIL or any(host.endswith("." + shared) for shared in _SHARED_HOSTS):
        return None
    return host


def normalize_website(url: Optional[str]) -> Optional[str]:
    # Kaydedilecek site adresi: şema eklenmiş, boşluksuz
    if not url or not url.strip():
        return None
    raw = url.strip()
    if "://" not in raw:
        raw = "https://" + raw
    return raw


def find_duplicate(db: Session, domain: Optional[str], name_normalized: str,
                   country: str, exclude_id: Optional[int] = None) -> Optional[Prospect]:
    # Mevcut aday firmalar içinde mükerrer kaydı bul
    query = db.query(Prospect)
    if exclude_id:
        query = query.filter(Prospect.id != exclude_id)
    if domain:
        match = query.filter(Prospect.domain == domain).first()
        if match:
            return match
    if not name_normalized:
        return None
    candidates = query.filter(Prospect.name_normalized == name_normalized,
                              Prospect.country == country).all()
    for candidate in candidates:
        # İki tarafta da farklı alan adı varsa aynı ad tek başına mükerrer saymaz
        if not domain or not candidate.domain:
            return candidate
    return None


class CrmIndex:
    """Mevcut CRM kayıtlarının (müşteri, talep) alan adı ve ad dizini; bir kez yüklenir."""

    def __init__(self, db: Session):
        # Ana uygulamanın modelleri; tablo yoksa (ör. test) dizin boş kalır
        self.by_domain = {}
        self.by_name = {}
        try:
            from ...models import Customer, QuoteRequest
            customers = db.query(Customer.id, Customer.name, Customer.email).all()
            requests = db.query(QuoteRequest.id, QuoteRequest.company_name, QuoteRequest.email).all()
        except Exception:  # noqa: BLE001 — tablo yoksa uyarı üretmemek yeterli
            db.rollback()
            return
        for record_id, name, email in customers:
            self._add("Müşteri", record_id, name, email)
        for record_id, name, email in requests:
            self._add("Talep", record_id, name, email)

    def _add(self, kind: str, record_id: int, name: Optional[str], email: Optional[str]) -> None:
        # Kayıt, e-posta alan adı ve normalize ad ile dizine eklenir
        entry = {"kind": kind, "id": record_id, "name": name or ""}
        if email and "@" in email:
            domain = extract_domain(email.split("@", 1)[1])
            if domain and not _is_free_mail(domain):
                self.by_domain.setdefault(domain, []).append(entry)
        normalized = normalize_company_name(name)
        if normalized:
            self.by_name.setdefault(normalized, []).append(entry)

    def find(self, domain: Optional[str], name_normalized: str) -> list:
        # Eşleşen CRM kayıtları (tekrarsız)
        found = []
        for entry in (self.by_domain.get(domain, []) if domain else []) + self.by_name.get(name_normalized, []):
            if entry not in found:
                found.append(entry)
        return found


_FREE_MAIL = {"gmail.com", "hotmail.com", "outlook.com", "yahoo.com", "icloud.com", "yandex.com",
              "yandex.ru", "mail.ru", "gmx.de", "gmx.net", "web.de", "live.com", "aol.com",
              "hotmail.fr", "orange.fr", "libero.it", "wp.pl", "o2.pl", "proton.me", "protonmail.com"}


def _is_free_mail(domain: str) -> bool:
    # Ücretsiz mail sağlayıcısı alan adı firma eşleşmesinde kullanılmaz
    return domain in _FREE_MAIL
