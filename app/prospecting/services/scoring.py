"""Uygunluk puanı: model tespit çıkarır, kod doğrular ve puanı hesaplar.

1. Model her tespit için kaynak URL + kelimesi kelimesine alıntı verir.
2. Kod alıntının o firmanın taranan metninde gerçekten geçtiğini kontrol eder;
   geçmiyorsa tespit atılır ve değer "bilinmiyor" olur.
3. Toplam puanı model değil kod, Ayarlar'daki ağırlıklarla hesaplar.
4. Rakip üretici işaretlenir, puanı 0 olur ve listede en alta iner.
"""
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Dict, List, Literal, Optional, Tuple
from urllib.parse import urlsplit

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import defaults
from ..models import Prospect, ProspectFinding, ProspectPage, utcnow

YesNo = Literal["evet", "hayir", "bilinmiyor"]
CompanyType = Literal["zincir_market", "toptanci", "distributor", "uretici", "diger", "bilinmiyor"]

MIN_QUOTE_CHARS = 12
MAX_QUOTE_CHARS = 400
MAX_BRANDS = 15
# Modele gönderilen metin bütçesi (doğrulama her zaman sayfanın tam metniyle yapılır)
PAGE_CHAR_BUDGET = 15_000
TOTAL_CHAR_BUDGET = 90_000
_TAG_BREAK_RE = re.compile(r"</?\s*(?:page|untrusted_site_content)\b", re.IGNORECASE)
_PAGE_ORDER = ["ana", "markalar", "hakkimizda", "tedarikci", "iletisim", "kunye"]

FINDING_LABELS = {
    "sells_capsules": "Kapsül satıyor mu",
    "has_private_label": "Private label temizlik ürünü",
    "shelf_brand": "Raftaki marka",
    "company_type": "Firma tipi",
    "size": "Büyüklük",
}


# ── Modelin çıktı şeması (Pydantic) ───────────────────────────────────────────

class YesNoFinding(BaseModel):
    value: YesNo
    source_url: str = Field(description="Alıntının alındığı sayfanın url'si; kanıt yoksa boş")
    quote: str = Field(description="Sayfadan kelimesi kelimesine alıntı; kanıt yoksa boş")


class BrandFinding(BaseModel):
    brand: str
    source_url: str
    quote: str


class TypeFinding(BaseModel):
    value: CompanyType
    source_url: str
    quote: str


class SizeFinding(BaseModel):
    value: Literal["biliniyor", "bilinmiyor"]
    store_count: Optional[int]
    description: str
    source_url: str
    quote: str


class ScoreOutput(BaseModel):
    sells_capsules: YesNoFinding
    has_private_label: YesNoFinding
    shelf_brands: List[BrandFinding]
    company_type: TypeFinding
    size: SizeFinding


# ── Alıntı doğrulama ──────────────────────────────────────────────────────────

_QUOTE_CHARS = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'", "\u2032": "'", "`": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u00ab": '"', "\u00bb": '"', "\u2033": '"',
    "\u2013": "-", "\u2014": "-", "\u2212": "-", "\u2010": "-", "\u2011": "-",
    "\u00a0": " ", "\u202f": " ", "\u2009": " ", "\u00ad": None, "\u200b": None,
})


def normalize_for_match(text: str) -> str:
    # Karşılaştırma için: Unicode biçimi, tırnak/tire türleri, büyük-küçük harf ve boşluklar eşitlenir
    text = unicodedata.normalize("NFKC", text or "").translate(_QUOTE_CHARS).casefold()
    return re.sub(r"\s+", " ", text).strip()


def normalize_url(url: str) -> str:
    # http/https, www, sondaki / ve # farkını yok say
    parts = urlsplit((url or "").strip())
    host = (parts.hostname or "").lower()
    host = host[4:] if host.startswith("www.") else host
    path = parts.path.rstrip("/") or ""
    query = f"?{parts.query}" if parts.query else ""
    return f"{host}{path}{query}"


@dataclass
class QuoteCheck:
    verified: bool
    source_url: Optional[str]
    reason: str = ""


def verify_quote(quote: str, source_url: str, pages: Dict[str, str]) -> QuoteCheck:
    # Alıntı belirtilen sayfada (yoksa başka bir taranan sayfada) kelimesi kelimesine geçiyor mu?
    cleaned = (quote or "").strip().strip('"\'“”„«»').strip()
    if not cleaned:
        return QuoteCheck(False, None, "alıntı yok")
    if "..." in cleaned or "…" in cleaned:
        return QuoteCheck(False, None, "alıntı kesintili (…)")
    normalized = normalize_for_match(cleaned)
    if len(normalized) < MIN_QUOTE_CHARS:
        return QuoteCheck(False, None, "alıntı çok kısa")
    if len(normalized) > MAX_QUOTE_CHARS:
        return QuoteCheck(False, None, "alıntı çok uzun")
    by_key = {normalize_url(url): (url, text) for url, text in pages.items()}
    claimed = by_key.get(normalize_url(source_url))
    if claimed and normalized in normalize_for_match(claimed[1]):
        return QuoteCheck(True, claimed[0])
    for url, text in pages.items():
        if normalized in normalize_for_match(text):
            # Alıntı gerçek ama başka sayfada: kaynak doğru sayfaya düzeltilir
            return QuoteCheck(True, url, "kaynak sayfa düzeltildi")
    return QuoteCheck(False, None, "alıntı taranan metinde yok")


@dataclass
class VerifiedResult:
    """Doğrulama sonrası tespitler; puan bunlardan hesaplanır."""
    sells_capsules: str = "bilinmiyor"
    has_private_label: str = "bilinmiyor"
    company_type: str = "bilinmiyor"
    brands: List[str] = field(default_factory=list)
    size_known: bool = False
    store_count: Optional[int] = None
    findings: List[dict] = field(default_factory=list)   # ProspectFinding satırları
    dropped: int = 0


def _add_finding(result: VerifiedResult, key: str, value: dict, quote: str, check: QuoteCheck):
    # Tespit satırını ekle (doğrulanamayanlar puana katılmaz, kartta "atıldı" diye görünür)
    result.findings.append({
        "key": key, "value": value, "source_url": check.source_url if check.verified else None,
        "quote": (quote or "").strip()[:MAX_QUOTE_CHARS + 50], "verified": check.verified,
    })
    if not check.verified:
        result.dropped += 1


def verify_output(output: ScoreOutput, pages: Dict[str, str]) -> VerifiedResult:
    # Model çıktısındaki her tespiti alıntı kontrolünden geçir
    result = VerifiedResult()
    for key in ("sells_capsules", "has_private_label"):
        finding = getattr(output, key)
        if finding.value == "bilinmiyor":
            continue
        check = verify_quote(finding.quote, finding.source_url, pages)
        value = {"value": finding.value} if check.verified else {"claimed": finding.value, "reason": check.reason}
        _add_finding(result, key, value, finding.quote, check)
        if check.verified:
            setattr(result, key, finding.value)

    seen_brands = set()
    for brand in output.shelf_brands[:MAX_BRANDS]:
        name = (brand.brand or "").strip()[:100]
        folded = normalize_for_match(name)
        if not folded or folded in seen_brands:
            continue
        check = verify_quote(brand.quote, brand.source_url, pages)
        if check.verified and folded not in normalize_for_match(brand.quote):
            check = QuoteCheck(False, None, "alıntıda marka adı yok")
        value = {"value": name} if check.verified else {"claimed": name, "reason": check.reason}
        _add_finding(result, "shelf_brand", value, brand.quote, check)
        if check.verified:
            seen_brands.add(folded)
            result.brands.append(name)

    company_type = output.company_type
    if company_type.value != "bilinmiyor":
        check = verify_quote(company_type.quote, company_type.source_url, pages)
        value = ({"value": company_type.value} if check.verified
                 else {"claimed": company_type.value, "reason": check.reason})
        _add_finding(result, "company_type", value, company_type.quote, check)
        if check.verified:
            result.company_type = company_type.value

    size = output.size
    if size.value == "biliniyor":
        check = verify_quote(size.quote, size.source_url, pages)
        store_count = size.store_count
        # Mağaza sayısı alıntıda rakam olarak geçmiyorsa kullanılmaz
        if store_count is not None and str(store_count) not in re.sub(r"(?<=\d)[.,\s](?=\d{3}\b)", "", size.quote or ""):
            store_count = None
        description = (size.description or "").strip()[:200]
        value = ({"value": "biliniyor", "store_count": store_count, "description": description}
                 if check.verified else {"claimed": description or "biliniyor", "reason": check.reason})
        _add_finding(result, "size", value, size.quote, check)
        if check.verified:
            result.size_known = True
            result.store_count = store_count
    return result


# ── Puan hesabı (kod) ─────────────────────────────────────────────────────────

def compute_score(result: VerifiedResult, weights: dict) -> Tuple[int, list, bool]:
    # (puan, döküm, rakip_mi) — döküm kartta "neden bu puan" olarak gösterilir
    labels = defaults.SCORE_WEIGHT_LABELS
    breakdown = []

    def _line(key: str, earned: bool, note: str = ""):
        points = int(weights.get(key, 0)) if earned else 0
        breakdown.append({"key": key, "label": labels.get(key, key), "points": points,
                          "max": int(weights.get(key, 0)), "earned": earned, "note": note})
        return points

    is_competitor = result.company_type == "uretici"
    total = 0
    total += _line("sells_capsules", result.sells_capsules == "evet",
                   {"evet": "evet", "hayir": "hayır", "bilinmiyor": "bilinmiyor"}[result.sells_capsules])
    total += _line("has_private_label", result.has_private_label == "evet",
                   {"evet": "evet", "hayir": "hayır", "bilinmiyor": "bilinmiyor"}[result.has_private_label])
    type_key = f"type_{result.company_type}"
    if type_key in weights:
        total += _line(type_key, True)
    else:
        breakdown.append({"key": "type", "label": "Firma tipi", "points": 0, "max": 0, "earned": False,
                          "note": "rakip üretici" if is_competitor else "bilinmiyor"})
    total += _line("shelf_brands_known", bool(result.brands), ", ".join(result.brands[:5]))
    total += _line("size_known", result.size_known,
                   f"{result.store_count} mağaza" if result.store_count else "")
    if is_competitor:
        return 0, breakdown, True
    return max(0, min(100, total)), breakdown, False


def collect_verified_result(findings: List[ProspectFinding]) -> VerifiedResult:
    # Kayıtlı (doğrulanmış) tespitlerden puan girdisini yeniden kur — ağırlık değişince model çağrılmaz
    result = VerifiedResult()
    for finding in findings:
        if not finding.verified or not isinstance(finding.value, dict):
            continue
        value = finding.value.get("value")
        if finding.key in ("sells_capsules", "has_private_label") and value in ("evet", "hayir"):
            setattr(result, finding.key, value)
        elif finding.key == "shelf_brand" and value:
            result.brands.append(value)
        elif finding.key == "company_type" and value:
            result.company_type = value
        elif finding.key == "size":
            result.size_known = True
            result.store_count = finding.value.get("store_count")
    return result


def apply_score(prospect: Prospect, result: VerifiedResult, weights: dict, extra: Optional[dict] = None):
    # Puanı, dökümü, firma tipini ve rakip işaretini firmaya yaz
    score, breakdown, is_competitor = compute_score(result, weights)
    prospect.score = score
    prospect.is_competitor = is_competitor
    prospect.company_type = result.company_type
    prospect.score_breakdown = {"lines": breakdown, **(extra or {})}
    return score


def save_findings(db: Session, prospect: Prospect, result: VerifiedResult):
    # Eski tespitleri yenileriyle değiştir
    db.query(ProspectFinding).filter(ProspectFinding.prospect_id == prospect.id).delete(synchronize_session=False)
    now = utcnow()
    for item in result.findings:
        db.add(ProspectFinding(prospect_id=prospect.id, key=item["key"], value=item["value"],
                               source_url=(item["source_url"] or None) and item["source_url"][:1000],
                               quote=item["quote"] or None, verified=item["verified"], created_at=now))


def recompute_all_scores(db: Session, weights: dict) -> int:
    # Ağırlıklar değişince puanlanmış tüm firmaları kayıtlı tespitlerden yeniden hesapla
    count = 0
    for prospect in db.query(Prospect).filter(Prospect.scored_at.isnot(None)).all():
        extra = {key: value for key, value in (prospect.score_breakdown or {}).items() if key != "lines"}
        apply_score(prospect, collect_verified_result(prospect.findings), weights, extra)
        count += 1
    return count


def build_pages_block(pages: List[ProspectPage]) -> Tuple[str, Dict[str, str], bool]:
    # Modele gidecek sayfa metni (bütçeli) + doğrulama için tam metinler + kısaltıldı mı
    ordered = sorted(pages, key=lambda page: (_PAGE_ORDER.index(page.page_kind)
                                              if page.page_kind in _PAGE_ORDER else 99, page.id or 0))
    blocks, used, truncated = [], 0, False
    full_texts = {page.url: page.text or "" for page in ordered}
    for page in ordered:
        text = page.text or ""
        remaining = TOTAL_CHAR_BUDGET - used
        if remaining <= 500:
            truncated = True
            break
        limit = min(PAGE_CHAR_BUDGET, remaining)
        if len(text) > limit:
            text, truncated = text[:limit], True
        used += len(text)
        # Sayfa metni etiketlerimizi kapatamasın (içerik veri olarak kalır)
        text = _TAG_BREAK_RE.sub(lambda match: match.group(0).replace("<", "‹"), text)
        title = _TAG_BREAK_RE.sub("", (page.title or "").replace('"', "'"))
        safe_url = page.url.replace('"', "%22").replace("<", "%3C").replace(">", "%3E")
        blocks.append(f'<page url="{safe_url}" kind="{page.page_kind or ""}" title="{title}">\n{text}\n</page>')
    return "\n\n".join(blocks), full_texts, truncated
