"""Ülke kodları ve adları (Babel CLDR verisi).

Firma kayıtlarında ülke ISO 3166-1 alpha-2 kodu olarak tutulur. Excel'den gelen
"Almanya", "Germany", "Deutschland" veya "DE" gibi yazımlar koda çevrilir.
"""
import unicodedata
from functools import lru_cache
from typing import Optional

from babel import Locale

# Ad eşleştirmede kullanılan diller (Türkçe arayüz + yaygın ihracat dilleri)
_NAME_LOCALES = ["tr", "en", "de", "fr", "es", "it", "pl", "nl", "pt", "ro", "ru", "ar"]

# CLDR'de bölge/alan kodları (ülke olmayanlar) — listeden çıkarılır
_NON_COUNTRY = {"EU", "EZ", "UN", "QO", "XA", "XB", "ZZ"}

# Yaygın ama CLDR'de farklı yazılan ek adlar
_EXTRA_ALIASES = {
    "usa": "US", "abd": "US", "amerika": "US", "uk": "GB", "ingiltere": "GB", "england": "GB",
    "great britain": "GB", "birlesik krallik": "GB", "holland": "NL", "hollanda": "NL",
    "uae": "AE", "bae": "AE", "birlesik arap emirlikleri": "AE", "kktc": "CY",
    "czech republic": "CZ", "cek cumhuriyeti": "CZ", "south korea": "KR", "guney kore": "KR",
    "russia": "RU", "rusya": "RU", "kosova": "XK", "kosovo": "XK",
}


def _fold(text: str) -> str:
    # Büyük/küçük harf, aksan ve Türkçe harf farklarını kaldır
    text = text.replace("İ", "i").replace("I", "ı").lower().replace("ı", "i")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return " ".join(text.replace(".", " ").replace("-", " ").split())


@lru_cache(maxsize=1)
def _get_territories() -> dict:
    # İki harfli ülke kodları → Türkçe ad
    names = Locale("tr").territories
    return {code: name for code, name in names.items()
            if len(code) == 2 and code.isalpha() and code not in _NON_COUNTRY}


@lru_cache(maxsize=1)
def _get_alias_index() -> dict:
    # Tüm dillerdeki adlar + alpha-3 kodlar → alpha-2
    index = {}
    codes = set(_get_territories())
    for loc in _NAME_LOCALES:
        for code, name in Locale(loc).territories.items():
            if code in codes:
                index.setdefault(_fold(name), code)
    for code in codes:
        index.setdefault(code.lower(), code)
    index.update(_EXTRA_ALIASES)
    return index


def get_country_choices() -> list:
    # Seçim kutusu için (kod, Türkçe ad) listesi, Türkçe ada göre sıralı
    items = list(_get_territories().items())
    return sorted(items, key=lambda item: _fold(item[1]))


def get_country_name(code: Optional[str]) -> str:
    # Kodun Türkçe adı; bilinmiyorsa kodun kendisi
    if not code:
        return ""
    return _get_territories().get(code.upper(), code.upper())


def get_country_name_en(code: Optional[str]) -> str:
    # Kodun İngilizce adı (arama sorguları için); bilinmiyorsa boş
    if not code:
        return ""
    return Locale("en").territories.get(code.upper(), "")


def normalize_country(value: Optional[str]) -> Optional[str]:
    # Serbest yazılmış ülkeyi ISO-2 koda çevir; tanınmazsa None
    if not value:
        return None
    raw = value.strip()
    if len(raw) == 2 and raw.upper() in _get_territories():
        return raw.upper()
    return _get_alias_index().get(_fold(raw))
