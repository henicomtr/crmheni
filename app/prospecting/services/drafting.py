"""Mail taslağı: dil önerisi, Claude ile yazım, kod kontrolleri, sürümler.

- Model yalnızca konu + gövde + Türkçe çeviri önerir. İmza ve "bir daha yazmayalım"
  cümlesini kod ekler (compose_full_body).
- Modele yalnızca bilgi kartındaki gerçekler ve kodla doğrulanmış tespitler verilir;
  modelin "kullandım" dediği tespit kimlikleri kodla süzülür.
- Gövde 90–140 kelime ister; şemadaki sınırın dışındaki yanıt bir kez tekrar istenir.
- Kod taslağı ayrıca tarar: bilgi kartında olmayan rakam/link, yasak ifade, imza
  tekrarı gibi şeyler kartta uyarı olarak görünür (gönderimi kullanıcı onaylar).
- Her üretim, elle düzenleme veya eski sürüme dönüş yeni bir sürüm açar.
"""
import re
from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, field_validator
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import EmailDraft, Prospect, ProspectFinding, ProspectSettings, utcnow
from .scoring import FINDING_LABELS, normalize_for_match

# ── Seçenekler ────────────────────────────────────────────────────────────────

LANGUAGE_LABELS = {
    "en": "İngilizce", "de": "Almanca", "fr": "Fransızca", "es": "İspanyolca", "it": "İtalyanca",
    "pl": "Lehçe", "nl": "Felemenkçe", "pt": "Portekizce", "ro": "Romence", "ru": "Rusça",
    "ar": "Arapça", "tr": "Türkçe",
}
# Modele dilin İngilizce adı verilir
LANGUAGE_NAMES_EN = {
    "en": "English", "de": "German", "fr": "French", "es": "Spanish", "it": "Italian", "pl": "Polish",
    "nl": "Dutch", "pt": "Portuguese", "ro": "Romanian", "ru": "Russian", "ar": "Arabic", "tr": "Turkish",
}

# Ülke → önerilen dil (listede olmayan ülke İngilizce). Kullanıcı kartta değiştirebilir.
_COUNTRY_LANGUAGE = {
    "DE": "de", "AT": "de", "CH": "de", "LI": "de",
    "FR": "fr", "BE": "fr", "LU": "fr", "MC": "fr", "MA": "fr", "TN": "fr", "DZ": "fr", "SN": "fr", "CI": "fr",
    "ES": "es", "MX": "es", "AR": "es", "CL": "es", "CO": "es", "PE": "es", "EC": "es", "UY": "es", "PY": "es",
    "BO": "es", "VE": "es", "CR": "es", "PA": "es", "GT": "es", "DO": "es",
    "IT": "it", "SM": "it", "PL": "pl", "NL": "nl", "PT": "pt", "BR": "pt", "AO": "pt", "MZ": "pt",
    "RO": "ro", "MD": "ro", "RU": "ru", "BY": "ru", "KZ": "ru", "KG": "ru",
    "SA": "ar", "AE": "ar", "QA": "ar", "KW": "ar", "BH": "ar", "OM": "ar", "JO": "ar", "LB": "ar",
    "IQ": "ar", "EG": "ar", "LY": "ar", "YE": "ar", "SY": "ar", "PS": "ar",
    "TR": "tr", "CY": "tr",
}

OFFER_LABELS = {
    "ice_fresh": "Ice Fresh (kendi markamız)",
    "private_label": "Private label üretim",
    "ikisi": "İkisi birden",
}

ASK_LABELS = {
    "otomatik": "Otomatik (alıcıya göre)",
    "fiyat_listesi": "Fiyat listesi / ürün bilgisi gönderme izni",
    "numune": "Numune",
    "dogru_kisi": "Doğru kişiyi sormak",
}

ORIGIN_LABELS = {"ai": "Claude", "elle": "elle düzenlendi", "geri_al": "eski sürüme dönüldü"}

# Modele verilen İngilizce açıklamalar
_OFFER_BRIEFS = {
    "ice_fresh": "Offer our own brand Ice Fresh dishwasher and laundry capsules for their shelves.",
    "private_label": "Offer private-label (their own brand) capsule production.",
    "ikisi": "Offer private-label capsule production; mention briefly that our own brand Ice Fresh is also "
             "available. Keep one main message.",
}
_ASK_BRIEFS = {
    "otomatik": "Choose the ask from the recipient: for a general address (info@, office@) ask who the right "
                "person for detergent / household-care purchasing is; for a purchasing contact ask whether we "
                "may send our price list and product details.",
    "fiyat_listesi": "Ask whether we may send our price list and product details.",
    "numune": "Ask whether they would be interested in samples. Describe samples only as the samples policy "
              "in the company card allows; do not promise free samples beyond it.",
    "dogru_kisi": "Ask who the right person for detergent / household-care purchasing is.",
}

MIN_WORDS, MAX_WORDS = 90, 140
# Şema sınırı biraz geniş: sayım yöntemi farkı yüzünden iyi taslak boşa reddedilmesin
_SCHEMA_MIN_WORDS, _SCHEMA_MAX_WORDS = 80, 155
MAX_SUBJECT_CHARS = 150
MAX_INSTRUCTION_CHARS = 500
MAX_BODY_CHARS = 5000

_WORD_RE = re.compile(r"[^\W_]+(?:['’\-][^\W_]+)*", re.UNICODE)


def count_words(text: str) -> int:
    # Kelime sayısı (harf/rakam dizileri; tire ve kesme işareti kelimeyi bölmez)
    return len(_WORD_RE.findall(text or ""))


def suggest_language(country: Optional[str]) -> str:
    # Ülkeye göre önerilen mail dili
    return _COUNTRY_LANGUAGE.get((country or "").upper(), "en")


# ── Modelin çıktı şeması ──────────────────────────────────────────────────────

class DraftOutput(BaseModel):
    subject: str
    body: str
    subject_tr: str
    body_tr: str
    used_finding_ids: List[int]
    opening: Literal["bulgu", "notr"]

    @field_validator("subject")
    @classmethod
    def _check_subject(cls, value: str) -> str:
        # Tek satır, makul uzunlukta konu
        value = " ".join((value or "").split())
        if not value or len(value) > MAX_SUBJECT_CHARS:
            raise ValueError("konu boş veya çok uzun")
        return value

    @field_validator("body")
    @classmethod
    def _check_body(cls, value: str) -> str:
        # Gövde kelime sınırı (dışındaysa model bir kez daha denenir)
        value = (value or "").strip()
        words = count_words(value)
        if not (_SCHEMA_MIN_WORDS <= words <= _SCHEMA_MAX_WORDS):
            raise ValueError(f"gövde {words} kelime")
        return value


# ── Modele gidecek girdiler ───────────────────────────────────────────────────

def get_card_facts(settings: ProspectSettings) -> List[dict]:
    # Bilgi kartının dolu ve tamamlanmış satırları ([DOLDUR] kalanlar taslağa girmez)
    facts = []
    for item in settings.company_card or []:
        value = (item.get("value") or "").strip()
        if value and "[" not in value:
            facts.append({"key": item.get("key", ""), "label": item.get("label", ""), "value": value})
    return facts


def get_usable_findings(prospect: Prospect) -> List[ProspectFinding]:
    # Taslakta kullanılabilecek tespitler: yalnızca kodla doğrulanmış olanlar
    return sorted([finding for finding in prospect.findings if finding.verified and finding.quote],
                  key=lambda finding: finding.id or 0)


def describe_finding(finding: ProspectFinding) -> str:
    # Tespitin kısa İngilizce özeti (model girdisi için)
    value = (finding.value or {}).get("value")
    if finding.key == "sells_capsules":
        return "Sells detergent capsules: " + ("yes" if value == "evet" else "no")
    if finding.key == "has_private_label":
        return "Has own-brand cleaning products: " + ("yes" if value == "evet" else "no")
    if finding.key == "shelf_brand":
        return f"Sells the detergent brand: {value}"
    if finding.key == "company_type":
        return f"Company type: {value}"
    if finding.key == "size":
        count = (finding.value or {}).get("store_count")
        return f"Size: {count} stores" if count else "Size is stated on the site"
    return FINDING_LABELS.get(finding.key, finding.key)


def _escape_untrusted(text: str) -> str:
    # Site kaynaklı metin etiketlerimizi kapatamasın
    return re.sub(r"</?\s*(?:finding|untrusted_findings|previous_draft|user_note)\b",
                  lambda match: match.group(0).replace("<", "‹"), text or "", flags=re.IGNORECASE)


def build_findings_block(findings: List[ProspectFinding]) -> str:
    # Doğrulanmış tespitler (alıntılar siteden geldiği için güvenilmez veri olarak işaretlenir)
    if not findings:
        return "(no verified findings)"
    lines = []
    for finding in findings:
        url = (finding.source_url or "").replace('"', "%22").replace("<", "%3C").replace(">", "%3E")
        lines.append(f'<finding id="{finding.id}" source="{url}">\n{describe_finding(finding)}\n'
                     f'Quote from their site: "{_escape_untrusted(finding.quote)}"\n</finding>')
    return "\n".join(lines)


def describe_recipient(contact) -> str:
    # Alıcı bilgisi (selamlama ve istek seçimi için)
    if contact is None:
        return "No address selected yet; write to a general company inbox."
    from .emails import CATEGORY_LABELS
    parts = [f"Address type: {contact.category} ({CATEGORY_LABELS.get(contact.category, '')})"]
    if contact.person_name:
        parts.append(f"Person name: {_escape_untrusted(contact.person_name)}")
    if contact.person_title:
        parts.append(f"Person title: {_escape_untrusted(contact.person_title)}")
    return "\n".join(parts)


def get_primary_contact(prospect: Prospect):
    # Birincil adres; yoksa öncelik sırasındaki ilk adres
    contacts = sorted(prospect.contacts, key=lambda contact: (not contact.is_primary, contact.priority, contact.id or 0))
    return contacts[0] if contacts else None


# ── Kod kontrolleri ───────────────────────────────────────────────────────────

# Yasak iddiaları yakalayan basit terimler (dil bağımsız kökler). Uyarıdır; karar kullanıcınındır.
_FORBIDDEN_TERMS = [
    ("ecolabel", "EU Ecolabel iddiası (henüz yok)"),
    ("öko-label", "EU Ecolabel iddiası (henüz yok)"),
    ("tablet", "Tablet üretimi iddiası"),
    ("pastiglie", "Tablet üretimi iddiası"),
    ("pastillas", "Tablet üretimi iddiası"),
    ("liquid detergent", "Sıvı deterjan üretimi iddiası"),
    ("flüssigwaschmittel", "Sıvı deterjan üretimi iddiası"),
    ("biodegradable", "Kanıtsız çevre iddiası"),
    ("biologisch abbaubar", "Kanıtsız çevre iddiası"),
    ("eco-friendly", "Kanıtsız çevre iddiası"),
    ("environmentally friendly", "Kanıtsız çevre iddiası"),
    ("umweltfreundlich", "Kanıtsız çevre iddiası"),
    ("iso certified", "'ISO sertifikalı ürün' ifadesi"),
    ("iso-zertifiziert", "'ISO sertifikalı ürün' ifadesi"),
    ("13485", "ISO 13485 deterjanı kapsamaz"),
]
_NUMBER_RE = re.compile(r"\d{1,3}(?:[ \u00a0]\d{3})+(?!\d)|\d[\d.,]*\d|\d")
_URL_RE = re.compile(r"(?:https?://|www\.)[^\s)>\]]+", re.IGNORECASE)
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PRICE_RE = re.compile(r"[€$£₺]|\b(?:eur|euro|usd|try|pln|zł)\b", re.IGNORECASE)


def _normalize_number(raw: str) -> str:
    # "15,552" / "15.552" / "15 552" → "15552"
    return re.sub(r"[.,\s]", "", raw)


def review_draft(subject: str, body: str, card_facts: List[dict], findings: List[ProspectFinding],
                 signature: str = "", extra_allowed: str = "") -> List[str]:
    # Taslağı bilgi kartı ve tespitlerle karşılaştır; kullanıcıya gösterilecek uyarılar
    warnings = []
    text = f"{subject}\n{body}"
    folded = normalize_for_match(text)
    words = count_words(body)
    if not (MIN_WORDS <= words <= MAX_WORDS):
        warnings.append(f"Gövde {words} kelime (hedef {MIN_WORDS}–{MAX_WORDS}).")

    reasons = []
    for term, reason in _FORBIDDEN_TERMS:
        if normalize_for_match(term).strip() in folded and reason not in reasons:
            reasons.append(reason)
    warnings.extend(f"Yasak iddia olabilir: {reason}." for reason in reasons)

    allowed_text = " ".join([fact["value"] for fact in card_facts] + [finding.quote or "" for finding in findings]
                            + [signature or "", extra_allowed or ""])
    allowed_numbers = {_normalize_number(match) for match in _NUMBER_RE.findall(allowed_text)}
    unknown = []
    for raw in _NUMBER_RE.findall(text):
        number = _normalize_number(raw)
        if number not in allowed_numbers and number not in unknown:
            unknown.append(number)
    if unknown:
        warnings.append("Bilgi kartında ve tespitlerde olmayan rakam: " + ", ".join(unknown[:6]) + ".")

    allowed_folded = normalize_for_match(allowed_text)
    for url in _URL_RE.findall(text):
        clean = url.rstrip(".,;:!?").lower()
        bare = re.sub(r"^(?:https?://)?(?:www\.)?", "", clean).rstrip("/")
        if bare and bare not in allowed_folded:
            warnings.append(f"Bilgi kartında olmayan link: {clean}.")
    if _PRICE_RE.search(text):
        warnings.append("Taslakta fiyat/para birimi geçiyor; bilgi kartında fiyat yok.")
    if _EMAIL_RE.search(body):
        warnings.append("Gövdede mail adresi var; iletişim bilgileri zaten imzada.")
    if signature:
        first_line = next((line.strip() for line in signature.splitlines() if line.strip()), "")
        if first_line and normalize_for_match(first_line) in normalize_for_match(body):
            warnings.append("Gövdede imza tekrarlanmış olabilir; imzayı kod ekler.")
    return warnings


def filter_used_findings(ids: List[int], findings: List[ProspectFinding]) -> List[dict]:
    # Modelin "kullandım" dediği kimliklerden yalnızca verilen doğrulanmış tespitler kalır
    by_id = {finding.id: finding for finding in findings}
    used, seen = [], set()
    for finding_id in ids or []:
        finding = by_id.get(finding_id)
        if finding is None or finding_id in seen:
            continue
        seen.add(finding_id)
        used.append({"finding_id": finding.id, "key": finding.key, "label": FINDING_LABELS.get(finding.key, finding.key),
                     "value": (finding.value or {}).get("value"), "source_url": finding.source_url,
                     "quote": finding.quote})
    return used


# ── Son hal ───────────────────────────────────────────────────────────────────

def compose_full_body(body: str, signature: str, optout_line: str) -> str:
    # Gönderilecek düz metin: gövde + imza + tek çıkış cümlesi (imza ve cümleyi model yazmaz)
    parts = [(body or "").strip()]
    if (signature or "").strip():
        parts.append(signature.strip())
    if (optout_line or "").strip():
        parts.append(optout_line.strip())
    return "\n\n".join(parts) + "\n"


# ── Sürümler ──────────────────────────────────────────────────────────────────

def get_latest_draft(db: Session, prospect_id: int) -> Optional[EmailDraft]:
    # Firmanın en son taslak sürümü (gönderilecek olan)
    return (db.query(EmailDraft).filter(EmailDraft.prospect_id == prospect_id)
            .order_by(EmailDraft.version.desc()).first())


def save_draft_version(db: Session, prospect_id: int, **fields) -> EmailDraft:
    # Yeni sürüm numarasıyla kaydet; aynı anda iki kayıt çakışırsa bir kez daha dene
    for attempt in range(2):
        current = (db.query(func.max(EmailDraft.version))
                   .filter(EmailDraft.prospect_id == prospect_id).scalar()) or 0
        draft = EmailDraft(prospect_id=prospect_id, version=current + 1, created_at=utcnow(), **fields)
        db.add(draft)
        try:
            db.flush()
            return draft
        except IntegrityError:
            db.rollback()
            if attempt:
                raise
    raise RuntimeError("unreachable")


def copy_draft_fields(draft: EmailDraft) -> Dict:
    # Eski sürümü yeni sürüm olarak açmak için alanlar
    return {"language": draft.language, "offer_type": draft.offer_type, "ask_type": draft.ask_type,
            "subject": draft.subject, "body": draft.body, "subject_tr": draft.subject_tr,
            "body_tr": draft.body_tr, "used_findings": draft.used_findings, "model": draft.model}
