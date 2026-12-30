"""Firma sitesi tarayıcı.

Ana sayfa + iletişim / künye (Impressum) / tedarikçi / hakkımızda sayfaları,
en fazla MAX_PAGES sayfa. robots.txt'ye uyar (RFC 9309: 4xx → serbest,
5xx/erişilemez → tamamen yasak). Ağ erişimi yalnızca SafeFetcher üzerinden.

Taranan içerik GÜVENİLMEZ veridir: burada yalnızca metin ve bağlantı çıkarılır,
içindeki hiçbir talimat yorumlanmaz.
"""
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urldefrag, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup

from .dedupe import fold_text
from .emails import FoundEmail, extract_emails, merge_found_emails
from .netguard import ROBOTS_AGENT, FetchResult, SafeFetcher
from .phones import extract_phones, merge_phones

MAX_PAGES = 10
MAX_TEXT_CHARS = 100_000
MAX_PER_KIND = 2
CRAWL_DEADLINE_SECONDS = 120

# Sayfa türü → bağlantı adresinde/metninde aranan anahtarlar (katlanmış, küçük harf)
_KIND_KEYWORDS: List[Tuple[str, Tuple[str, ...]]] = [
    ("iletisim", ("contact", "kontakt", "contatti", "contacto", "contato", "iletisim", "kontakty", "contactez",
                  "contact-us", "kapcsolat", "kontaktai", "epikoinonia")),
    ("kunye", ("impressum", "imprint", "legal-notice", "legal notice", "mentions-legales", "mentions legales",
               "aviso-legal", "aviso legal", "colofon", "note-legali", "note legali", "kunye", "nota-legal",
               "stopka-redakcyjna", "dane-firmy")),
    ("tedarikci", ("supplier", "lieferant", "fournisseur", "proveedor", "fornitor", "dostawc", "leverancier",
                   "vendor", "tedarikci", "procurement", "einkauf", "purchasing", "achats", "compras", "acquisti",
                   "zakupy", "inkoop")),
    ("hakkimizda", ("about", "ueber-uns", "uber-uns", "unternehmen", "company", "chi-siamo", "chi siamo",
                    "quienes-somos", "quienes somos", "o-nas", "o nas", "qui-sommes", "qui sommes", "hakkimizda",
                    "over-ons", "over ons", "sobre", "azienda", "empresa", "firma", "entreprise")),
    # Kendi markaları / private label sayfaları (4. adımda puanlama kanıtı için)
    ("markalar", ("private-label", "private label", "eigenmarke", "eigenmarken", "own-brand", "own brand",
                  "our-brands", "unsere-marken", "nos-marques", "marque-distributeur", "marcas-propias",
                  "marca-propia", "marchi-propri", "marki-wlasne", "huismerk", "handelsmarke")),
]
_KIND_ORDER = [kind for kind, _ in _KIND_KEYWORDS]
# Link bulunamazsa denenecek yaygın yollar
_FALLBACK_PATHS = {"iletisim": ["/contact", "/kontakt"], "kunye": ["/impressum"]}
_FALLBACK_COUNTRIES_FOR_KUNYE = {"DE", "AT", "CH", "LI", "LU"}

# Tedarikçi ol / tedarikçi formu bağlantısı
_SUPPLIER_PHRASES = (
    "become a supplier", "become-a-supplier", "supplier registration", "supplier-registration", "supplier portal",
    "supplier-portal", "for suppliers", "suppliers", "supplier", "vendor registration", "vendor-registration",
    "become a vendor", "lieferant werden", "lieferanten", "lieferantenportal", "fur lieferanten", "devenir fournisseur",
    "fournisseurs", "espace fournisseur", "proveedores", "alta de proveedor", "alta proveedores", "fornitori",
    "diventa fornitore", "dostawcy", "dla dostawcow", "zostan dostawca", "leveranciers", "leverancier worden",
    "tedarikci ol", "tedarikci", "fornecedores", "seja um fornecedor",
)
_SUPPLIER_STRONG = ("become", "werden", "devenir", "registration", "register", "portal", "form", "anmeld", "alta",
                    "diventa", "zostan", "ol", "seja", "apply", "bewerb")
_SKIP_EXTENSIONS = (".pdf", ".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".zip", ".doc", ".docx", ".xls",
                    ".xlsx", ".mp4", ".mp3", ".css", ".js", ".xml", ".ico")


_CHALLENGE_PHRASES = ("client challenge", "captcha", "are you a robot", "not a robot", "pas un robot",
                      "verify you are human", "checking your browser", "enable javascript", "javascript aktivieren",
                      "access denied", "zugriff verweigert", "ddos protection", "attention required")
_BLOCKED_CODES = {401, 403, 429, 503}
THIN_TEXT_CHARS = 200


def detect_blocked_content(status_code: Optional[int], text: str) -> Optional[str]:
    # Sayfa bot koruması / JavaScript yüzünden okunamıyorsa açıklama döndür
    folded = fold_text(text[:3000])
    if status_code in _BLOCKED_CODES:
        return (f"Site otomatik erişimi engelliyor (HTTP {status_code}). Bilgileri elle girin "
                "veya telefon / tedarikçi formu kullanın.")
    if any(phrase in folded for phrase in _CHALLENGE_PHRASES) and len(text) < 3000:
        return "Site bot doğrulaması istiyor; içerik okunamadı. Bilgileri elle girin."
    if len(text) < THIN_TEXT_CHARS:
        return "Sayfa neredeyse boş geldi (içerik JavaScript ile yükleniyor olabilir); bilgiler eksik kalabilir."
    return None


@dataclass
class CrawledPage:
    url: str
    kind: str
    title: str
    text: str
    status_code: Optional[int]


@dataclass
class CrawlResult:
    pages: List[CrawledPage] = field(default_factory=list)
    emails: List[FoundEmail] = field(default_factory=list)
    phones: List[str] = field(default_factory=list)
    supplier_form_url: Optional[str] = None
    supplier_form_found_on: Optional[str] = None
    errors: List[str] = field(default_factory=list)
    blocked_by_robots: bool = False
    final_home_url: Optional[str] = None


def _strip_www(host: str) -> str:
    return host[4:] if host.startswith("www.") else host


def check_same_site(url: str, site_hosts: List[str]) -> bool:
    # Bağlantı firmanın kendi sitesinde mi? (alt alan adları dahil)
    host = _strip_www((urlsplit(url).hostname or "").lower())
    return any(host == base or host.endswith("." + base) for base in site_hosts)


def classify_link(url: str, anchor: str) -> Optional[str]:
    # Bağlantının sayfa türü (iletisim, kunye, tedarikci, hakkimizda) veya None
    path = fold_text(urlsplit(url).path.replace("_", "-"))
    text = fold_text(anchor or "")
    for kind, keywords in _KIND_KEYWORDS:
        if any(keyword in path or keyword in text for keyword in keywords):
            return kind
    return None


def _score_supplier_link(url: str, anchor: str) -> int:
    # Tedarikçi bağlantısı ne kadar "tedarikçi ol / form" gibi? 0 = değil
    haystack = fold_text(f"{anchor} {urlsplit(url).path}".replace("_", " "))
    if not any(phrase in haystack or phrase.replace(" ", "-") in haystack for phrase in _SUPPLIER_PHRASES):
        return 0
    return 1 + sum(1 for word in _SUPPLIER_STRONG if re.search(rf"\b{word}", haystack))


def extract_page_text(soup: BeautifulSoup) -> str:
    # Görünür metni çıkar (script/style hariç), boşlukları sadeleştir
    for element in soup(["script", "style", "noscript", "svg", "template", "iframe"]):
        element.decompose()
    text = soup.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", text)[:MAX_TEXT_CHARS]


def parse_html(result: FetchResult) -> BeautifulSoup:
    # Ham baytları karakter kodlamasını tahmin ederek ayrıştır
    return BeautifulSoup(result.content, "html.parser", from_encoding=result.charset)


def load_robots(fetcher: SafeFetcher, home_url: str) -> Optional[RobotFileParser]:
    # robots.txt'yi oku; None = her şey serbest, disallow_all=True olan parser = tamamen yasak
    parts = urlsplit(home_url)
    robots_url = f"{parts.scheme}://{parts.netloc}/robots.txt"
    result = fetcher.fetch(robots_url, accept="text/plain,*/*;q=0.5")
    parser = RobotFileParser(robots_url)
    if result.error or result.status_code is None or result.status_code >= 500:
        parser.disallow_all = True
        return parser
    if 400 <= result.status_code < 500:
        return None
    try:
        body = result.content.decode(result.charset or "utf-8", errors="replace")
    except LookupError:
        body = result.content.decode("utf-8", errors="replace")
    parser.parse(body.splitlines())
    return parser


def check_robots_allowed(parser: Optional[RobotFileParser], url: str) -> bool:
    # robots.txt bu adrese izin veriyor mu?
    if parser is None:
        return True
    return parser.can_fetch(ROBOTS_AGENT, url)


def crawl_site(home_url: str, fetcher: SafeFetcher, country: str = "",
               progress: Optional[Callable[[int, str], None]] = None,
               max_pages: int = MAX_PAGES, deadline_seconds: int = CRAWL_DEADLINE_SECONDS) -> CrawlResult:
    # Siteyi tara: sayfa metinleri, mail adresleri ve tedarikçi formu bağlantısı
    result = CrawlResult()
    started = time.monotonic()
    report = progress or (lambda _percent, _message: None)
    home_url = urldefrag(home_url)[0]

    robots = load_robots(fetcher, home_url)
    if not check_robots_allowed(robots, home_url):
        result.blocked_by_robots = True
        result.errors.append("robots.txt bu sitenin taranmasına izin vermiyor.")
        return result

    site_hosts = [_strip_www((urlsplit(home_url).hostname or "").lower())]
    queue: List[Tuple[str, str]] = [(home_url, "ana")]
    visited: set = set()
    kind_counts: Dict[str, int] = {}
    queued_urls = {home_url}
    candidates: Dict[str, List[str]] = {kind: [] for kind in _KIND_ORDER}
    supplier_links: List[Tuple[int, str, str]] = []
    email_groups: List[List[FoundEmail]] = []
    fallbacks_added = False

    while queue and len(result.pages) < max_pages:
        if time.monotonic() - started > deadline_seconds:
            result.errors.append("Tarama süre sınırına ulaştı; bulunanlar kaydedildi.")
            break
        url, kind = queue.pop(0)
        if url in visited:
            continue
        visited.add(url)
        if not check_robots_allowed(robots, url):
            result.errors.append(f"robots.txt engelledi: {url}")
            continue
        report(10 + int(80 * len(result.pages) / max_pages), f"Taranıyor: {url}")
        fetched = fetcher.fetch(url)
        if fetched.error:
            result.errors.append(f"{url}: {fetched.error}")
            if kind == "ana":
                return result
            continue
        if not fetched.ok or fetched.content_type not in ("text/html", "application/xhtml+xml", ""):
            if kind == "ana":
                blocked = detect_blocked_content(fetched.status_code, "")
                if fetched.status_code in _BLOCKED_CODES and blocked:
                    result.errors.append(blocked)
                else:
                    result.errors.append(f"Ana sayfa açılamadı (HTTP {fetched.status_code}).")
                return result
            continue
        final_url = urldefrag(fetched.url)[0]
        if kind == "ana":
            result.final_home_url = final_url
            final_host = _strip_www((urlsplit(final_url).hostname or "").lower())
            if final_host and final_host not in site_hosts:
                site_hosts.append(final_host)
        elif not check_same_site(final_url, site_hosts):
            continue

        soup = parse_html(fetched)
        title = (soup.title.get_text(" ", strip=True) if soup.title else "")[:500]
        links, tel_links = [], []
        for link in soup.find_all("a", href=True):
            href = link["href"].strip()
            if href.lower().startswith("tel:"):
                tel_links.append(href)
                continue
            if href.startswith(("mailto:", "tel:", "javascript:", "#")):
                continue
            absolute = urldefrag(urljoin(final_url, href))[0]
            if urlsplit(absolute).scheme not in ("http", "https"):
                continue
            links.append((absolute, link.get_text(" ", strip=True)[:200]))
        email_groups.append(extract_emails(soup, "", final_url, kind))  # bağlantılar (mailto, cfemail)
        text = extract_page_text(soup)
        if kind == "ana":
            warning = detect_blocked_content(fetched.status_code, text)
            if warning:
                result.errors.append(warning)
                if "bot doğrulaması" in warning:
                    return result
        email_groups.append(extract_emails(BeautifulSoup("", "html.parser"), text, final_url, kind))
        result.phones = merge_phones(result.phones, extract_phones(tel_links, text))
        page_has_form = bool(soup.find("form"))
        result.pages.append(CrawledPage(url=final_url, kind=kind, title=title, text=text,
                                        status_code=fetched.status_code))
        if kind == "tedarikci" and page_has_form and _score_supplier_link(final_url, title):
            supplier_links.append((10, final_url, final_url))

        for absolute, anchor in links:
            supplier_score = _score_supplier_link(absolute, anchor)
            if supplier_score:
                supplier_links.append((supplier_score, absolute, final_url))
            if not check_same_site(absolute, site_hosts) or absolute.lower().endswith(_SKIP_EXTENSIONS):
                continue
            link_kind = classify_link(absolute, anchor)
            if link_kind and absolute not in queued_urls and len(candidates[link_kind]) < MAX_PER_KIND:
                candidates[link_kind].append(absolute)
                queued_urls.add(absolute)

        # Ana sayfadan sonra sırayı tür önceliğine göre kur
        if kind == "ana":
            for link_kind in _KIND_ORDER:
                for candidate in candidates[link_kind]:
                    queue.append((candidate, link_kind))
                    kind_counts[link_kind] = kind_counts.get(link_kind, 0) + 1
            if not fallbacks_added:
                fallbacks_added = True
                base = f"{urlsplit(final_url).scheme}://{urlsplit(final_url).netloc}"
                for link_kind, paths in _FALLBACK_PATHS.items():
                    if candidates[link_kind]:
                        continue
                    if link_kind == "kunye" and country not in _FALLBACK_COUNTRIES_FOR_KUNYE:
                        continue
                    for path in paths[:1]:
                        fallback = base + path
                        if fallback not in queued_urls:
                            queued_urls.add(fallback)
                            queue.append((fallback, link_kind))
        else:
            # Alt sayfalarda bulunan yeni iletişim/künye bağlantıları da kuyruğa
            for link_kind in _KIND_ORDER:
                for candidate in candidates[link_kind]:
                    if candidate not in visited and all(candidate != queued for queued, _ in queue):
                        if kind_counts.get(link_kind, 0) < MAX_PER_KIND:
                            queue.append((candidate, link_kind))
                            kind_counts[link_kind] = kind_counts.get(link_kind, 0) + 1

    result.emails = merge_found_emails(email_groups)
    if supplier_links:
        supplier_links.sort(key=lambda item: -item[0])
        result.supplier_form_url = supplier_links[0][1][:1000]
        result.supplier_form_found_on = supplier_links[0][2][:1000]
    return result
