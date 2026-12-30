"""Sayfadan telefon numarası çıkarma.

Yalnızca sayfada yazan numaralar alınır: "tel:" bağlantıları ve "Tel / Telefon /
Phone" gibi bir etiketin hemen ardından gelen numaralar. Etiketsiz sayılar
(vergi no, posta kodu vb.) ve faks numaraları alınmaz.
"""
import re
from typing import List, Optional
from urllib.parse import unquote

MAX_PHONES = 5

_LABELED_RE = re.compile(
    r"(?<!\w)(?:tel(?:efon|efono|éfono|éphone|ephone|efoon|efone)?|phone|fon|mobile?|gsm|тел(?:ефон)?|هاتف)"
    r"\s*(?:no|nr|number)?\s*[.:/]{0,2}\s*(\+?[(\d][\d\s()/.\-–]{5,28}\d)",
    re.IGNORECASE,
)


def normalize_phone(value: Optional[str]) -> Optional[str]:
    # Numarayı sadeleştir; 7–15 rakam dışındaysa None
    if not value:
        return None
    text = re.sub(r"[^\d+()\s/.\-]", " ", value.replace("–", "-"))
    text = re.sub(r"\s+", " ", text).strip(" .-/")
    if not 7 <= len(get_phone_key(text)) <= 15:
        return None
    return text[:40]


def get_phone_key(value: str) -> str:
    # Aynı numaranın farklı yazımlarını karşılaştırmak için yalnızca rakamlar
    return re.sub(r"\D", "", value).lstrip("0")


def merge_phones(*groups: List[str]) -> List[str]:
    # Numaraları sıra korunarak birleştir; "+49 30 123456" ile "030 123456" aynı sayılır
    merged: List[str] = []
    for group in groups:
        for raw in group:
            phone = normalize_phone(raw)
            if not phone:
                continue
            key = get_phone_key(phone.replace("(0)", ""))
            if any(key.endswith(other) or other.endswith(key)
                   for other in (get_phone_key(item.replace("(0)", "")) for item in merged)):
                continue
            merged.append(phone)
    return merged[:MAX_PHONES]


def extract_phones(tel_links: List[str], text: str) -> List[str]:
    # "tel:" bağlantıları + metindeki etiketli numaralar
    from_links = [unquote(link.split(":", 1)[1]).split(";")[0].split("?")[0] for link in tel_links if ":" in link]
    return merge_phones(from_links, [match.group(1) for match in _LABELED_RE.finditer(text)])
