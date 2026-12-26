"""Mail adresi çıkarma, sınıflandırma ve doğrulama.

Yalnızca sayfada gerçekten yazan adresler alınır (mailto, düz metin, "[at]" gibi
gizlemeler, Cloudflare e-posta koruması). Ad.soyad@ gibi kalıptan adres
TÜRETİLMEZ; bulunamazsa sonuç boştur.
"""
import re
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from bs4 import BeautifulSoup

from .dedupe import fold_text

# Kategori → öncelik (küçük = önce yazılır)
CATEGORY_PRIORITY = {
    "satin_alma_kisi": 1,
    "satin_alma_departman": 2,
    "genel": 3,
    "kisi": 4,
    "diger": 5,
    "ilgisiz": 6,
}
CATEGORY_LABELS = {
    "satin_alma_kisi": "Satın alma / private label kişisi",
    "satin_alma_departman": "Satın alma departmanı",
    "genel": "Genel adres",
    "kisi": "Kişi (satın alma dışı)",
    "diger": "Diğer departman",
    "ilgisiz": "İlgisiz (İK, basın, KVKK…)",
}
# Elle eklemede seçilebilen kategoriler
MANUAL_CATEGORIES = ["satin_alma_kisi", "satin_alma_departman", "genel", "kisi", "diger"]

_EMAIL_RE = re.compile(r"(?<![\w.%+-])([A-Za-z0-9][A-Za-z0-9._%+-]{0,63}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24})(?![\w-])")
_SYNTAX_RE = re.compile(r"^[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*@"
                        r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")
_AT_RE = re.compile(r"\s*[\[\(\{<]\s*(?:at|@|ät)\s*[\]\)\}>]\s*", re.IGNORECASE)
_DOT_RE = re.compile(r"\s*[\[\(\{<]\s*(?:dot|punkt|point|punto|kropka)\s*[\]\)\}>]\s*", re.IGNORECASE)

_FILE_TLDS = {"png", "jpg", "jpeg", "gif", "svg", "webp", "avif", "css", "js", "ico", "bmp", "tif", "tiff", "pdf", "mp4"}
_JUNK_DOMAINS = {
    "example.com", "example.org", "example.net", "domain.com", "email.com", "yourdomain.com",
    "yourcompany.com", "company.com", "mysite.com", "test.com", "sentry.io", "wixpress.com",
    "sentry-next.wixpress.com", "sentry.wixpress.com", "godaddy.com", "w3.org", "schema.org",
}
_NOREPLY_PREFIXES = ("noreply", "no-reply", "no_reply", "donotreply", "do-not-reply", "mailer-daemon", "postmaster")

# Yerel parça (@ öncesi) parçalarına göre roller
_PURCHASE_ROLES = {
    "einkauf", "purchasing", "purchase", "purchases", "procurement", "buying", "buyer", "buyers", "sourcing",
    "achat", "achats", "compras", "compra", "acquisti", "acquisto", "zakupy", "zaopatrzenie", "inkoop",
    "satinalma", "supplier", "suppliers", "lieferanten", "lieferant", "vendor", "vendors", "privatelabel",
    "eigenmarke", "eigenmarken", "category", "categories", "einkaeufer", "aprovisionamiento", "approvisionnement",
}
_GENERAL_ROLES = {
    "info", "infos", "information", "contact", "contacts", "kontakt", "office", "mail", "email", "hello", "hallo",
    "post", "zentrale", "biuro", "bureau", "contacto", "contatti", "contato", "contact-us", "contactus",
    "service", "kundenservice", "customerservice", "customer", "support", "general", "reception", "iletisim",
    "bilgi", "welcome", "enquiries", "enquiry", "inquiries", "inquiry", "headoffice", "sekretariat", "secretariat",
}
_OTHER_ROLES = {
    "sales", "vertrieb", "export", "marketing", "verkauf", "ventas", "vendite", "sprzedaz", "orders", "order",
    "bestellung", "logistics", "logistik", "shop", "onlineshop", "webshop", "quality", "qualitaet", "qm",
    "technik", "tech", "it", "admin", "management", "gf", "geschaeftsfuehrung", "direction", "ceo",
}
_IRRELEVANT_ROLES = {
    "jobs", "job", "career", "careers", "karriere", "hr", "personal", "bewerbung", "bewerbungen", "recruiting",
    "press", "presse", "media", "pr", "datenschutz", "privacy", "gdpr", "dsgvo", "dpo", "rodo", "abuse",
    "webmaster", "newsletter", "invoice", "invoices", "rechnung", "rechnungen", "accounting", "buchhaltung",
    "billing", "factures", "facturas", "legal", "compliance", "investor", "ir", "kvkk",
}
# Bağlam metninde satın alma / private label işaretleri (katlanmış metin)
_PURCHASE_CONTEXT = (
    "einkauf", "purchasing", "procurement", "buyer", "category manager", "kategoriemanager", "category management",
    "private label", "eigenmarke", "handelsmarke", "achat", "acheteur", "marque de distributeur", "compras",
    "comprador", "marca blanca", "marca propia", "acquisti", "buyer", "zakup", "marka wlasna", "inkoop", "inkoper",
    "huismerk", "satin alma", "satinalma", "sourcing", "supplier relations", "lieferanten",
)


@dataclass
class FoundEmail:
    email: str
    source_url: str
    category: str
    priority: int
    context: str = ""
    person_name: Optional[str] = None
    sources: List[str] = field(default_factory=list)


def normalize_email(value: str) -> Optional[str]:
    # Adresi küçük harfe çevir ve sözdizimini doğrula; geçersizse None
    if not value:
        return None
    email = value.strip().strip(".,;:<>()[]'\"").lower()
    if email.startswith("mailto:"):
        email = email[7:]
    if len(email) > 254 or email.count("@") != 1:
        return None
    local, domain = email.split("@")
    if not local or len(local) > 64 or ".." in email:
        return None
    try:
        domain = domain.encode("idna").decode("ascii")
    except UnicodeError:
        return None
    email = f"{local}@{domain}"
    if not _SYNTAX_RE.match(email):
        return None
    return email


def check_plausible(email: str) -> bool:
    # Dosya adı (logo@2x.png), örnek adres veya no-reply gibi işe yaramaz adresleri ele
    local, domain = email.split("@")
    tld = domain.rsplit(".", 1)[-1]
    if tld in _FILE_TLDS:
        return False
    if domain in _JUNK_DOMAINS or any(domain.endswith("." + junk) for junk in _JUNK_DOMAINS):
        return False
    if local.startswith(_NOREPLY_PREFIXES):
        return False
    if re.fullmatch(r"[0-9a-f]{20,}", local):     # izleme/hash adresleri
        return False
    return True


def _split_local(local: str) -> List[str]:
    # "j.mueller-einkauf" → ["j", "mueller", "einkauf"]
    return [part for part in re.split(r"[._+\-0-9]+", local) if part]


def classify_email(email: str, context: str = "", page_kind: str = "") -> str:
    # Adresin kategorisini yerel parça ve çevresindeki metne göre belirle
    local = email.split("@")[0]
    parts = _split_local(local)
    joined = local.replace(".", "").replace("-", "").replace("_", "")
    folded_context = fold_text(context or "")
    has_purchase_context = any(keyword in folded_context for keyword in _PURCHASE_CONTEXT) or page_kind == "tedarikci"

    if any(part in _PURCHASE_ROLES for part in parts) or joined in _PURCHASE_ROLES:
        return "satin_alma_departman"
    if any(part in _IRRELEVANT_ROLES for part in parts) or joined in _IRRELEVANT_ROLES:
        return "ilgisiz"
    if any(part in _GENERAL_ROLES for part in parts) or joined in _GENERAL_ROLES:
        return "genel"
    if any(part in _OTHER_ROLES for part in parts) or joined in _OTHER_ROLES:
        return "diger"
    # Rol adresi değil → büyük olasılıkla kişisel adres
    return "satin_alma_kisi" if has_purchase_context else "kisi"


def _decode_cfemail(hex_value: str) -> Optional[str]:
    # Cloudflare e-posta korumasını çöz (sayfada yazan adresin kendisidir, tahmin değildir)
    try:
        data = bytes.fromhex(hex_value)
        key = data[0]
        return bytes(byte ^ key for byte in data[1:]).decode("utf-8")
    except (ValueError, IndexError, UnicodeDecodeError):
        return None


def _looks_like_name(text: str) -> bool:
    # mailto bağlantı metni bir kişi adı gibi mi? ("Anna Müller")
    words = text.split()
    return 2 <= len(words) <= 4 and all(word[:1].isupper() and word.replace("-", "").replace(".", "").isalpha()
                                        for word in words)


def _context_around(text: str, start: int, end: int, width: int = 160) -> str:
    # Eşleşmenin çevresindeki metin
    return text[max(0, start - width):min(len(text), end + width)]


def extract_emails(soup: BeautifulSoup, text: str, page_url: str, page_kind: str = "") -> List[FoundEmail]:
    # Sayfadaki tüm gerçek adresleri bul ve sınıflandır
    found: Dict[str, FoundEmail] = {}

    def _add(raw: str, context: str, person_name: Optional[str] = None):
        email = normalize_email(raw)
        if not email or not check_plausible(email):
            return
        category = classify_email(email, context, page_kind)
        candidate = FoundEmail(email=email, source_url=page_url, category=category,
                               priority=CATEGORY_PRIORITY[category], context=context.strip()[:400],
                               person_name=person_name, sources=[page_url])
        current = found.get(email)
        if current is None or candidate.priority < current.priority:
            found[email] = candidate
        elif person_name and not current.person_name:
            current.person_name = person_name

    for link in soup.find_all("a", href=True):
        href = link["href"].strip()
        anchor = link.get_text(" ", strip=True)
        parent_text = link.parent.get_text(" ", strip=True) if link.parent else anchor
        if href.lower().startswith("mailto:"):
            address = href[7:].split("?")[0]
            name = anchor if anchor and "@" not in anchor and _looks_like_name(anchor) else None
            _add(address, parent_text[:400], name)
        elif "/cdn-cgi/l/email-protection#" in href:
            decoded = _decode_cfemail(href.split("#", 1)[1])
            if decoded:
                _add(decoded, parent_text[:400])
    for element in soup.find_all(attrs={"data-cfemail": True}):
        decoded = _decode_cfemail(element["data-cfemail"])
        if decoded:
            parent = element.parent.get_text(" ", strip=True) if element.parent else ""
            _add(decoded, parent[:400])

    deobfuscated = _DOT_RE.sub(".", _AT_RE.sub("@", text))
    for source_text in (text, deobfuscated):
        for match in _EMAIL_RE.finditer(source_text):
            _add(match.group(1), _context_around(source_text, match.start(), match.end()))
    return list(found.values())


def merge_found_emails(groups: List[List[FoundEmail]]) -> List[FoundEmail]:
    # Sayfalardan gelen sonuçları birleştir; aynı adres için en öncelikli kategori kalır
    merged: Dict[str, FoundEmail] = {}
    for group in groups:
        for item in group:
            current = merged.get(item.email)
            if current is None:
                merged[item.email] = item
                continue
            if item.source_url not in current.sources:
                current.sources.append(item.source_url)
            if item.priority < current.priority:
                item.sources = current.sources
                item.person_name = item.person_name or current.person_name
                merged[item.email] = item
            elif item.person_name and not current.person_name:
                current.person_name = item.person_name
    return sorted(merged.values(), key=lambda item: (item.priority, item.email))


def check_mx(domain: str, timeout: float = 5.0) -> Optional[bool]:
    # Alan adının MX kaydı var mı? True / False; DNS'e ulaşılamazsa None
    import dns.exception
    import dns.resolver

    try:
        answers = dns.resolver.resolve(domain, "MX", lifetime=timeout)
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer, dns.resolver.NoNameservers):
        return False
    except (dns.exception.Timeout, dns.exception.DNSException):
        return None
    hosts = [str(answer.exchange).rstrip(".") for answer in answers]
    # "Null MX" (RFC 7505): alan adı mail kabul etmiyor
    return any(hosts) and hosts != [""]


class MxCache:
    """Aynı alan adı için DNS'i bir kez sor."""

    def __init__(self, checker: Callable[[str], Optional[bool]] = check_mx):
        self.checker = checker
        self.results: Dict[str, Optional[bool]] = {}

    def check(self, email: str) -> Optional[bool]:
        domain = email.split("@")[1]
        if domain not in self.results:
            self.results[domain] = self.checker(domain)
        return self.results[domain]
