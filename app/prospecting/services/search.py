"""Web sitesi bilinmeyen firma için SerpAPI (Google) araması.

Emin olunursa (ilk sonuç firma adını taşıyor ve başka güçlü aday yok) site
otomatik seçilir; değilse ilk 3 aday kullanıcıya gösterilir.
SERPAPI_KEY hata mesajlarına ve loglara yazılmaz.
"""
import os
import re
from dataclasses import dataclass
from typing import Callable, List, Optional

import httpx

from ..countries import get_country_name_en
from .dedupe import extract_domain, fold_text, normalize_company_name

SERPAPI_URL = "https://serpapi.com/search.json"
MAX_CANDIDATES = 3


class SearchError(Exception):
    """Arama yapılamadı (anahtar yok, servis hatası)."""


@dataclass
class SearchResult:
    candidates: List[dict]          # [{url, domain, title, snippet, strong}]
    chosen: Optional[dict] = None   # emin olunan aday


def get_serpapi_key() -> Optional[str]:
    # Anahtar env'den okunur; tanımlı değilse None
    return (os.getenv("SERPAPI_KEY") or "").strip() or None


def query_serpapi(query: str, country: str, api_key: str, timeout: float = 15.0,
                  engine: str = "google", start: int = 0) -> dict:
    # SerpAPI'ye istek at; hata metnine anahtar sızmaması için yalnızca durum kodu bildirilir
    params = {"engine": engine, "q": query, "hl": "en", "api_key": api_key}
    if engine == "google":
        params["num"] = 10
    else:
        params["type"] = "search"
    if start:
        params["start"] = start
    if country:
        # Google Birleşik Krallık için "gb" yerine "uk" kodunu kullanır
        params["gl"] = "uk" if country.upper() == "GB" else country.lower()
    try:
        response = httpx.get(SERPAPI_URL, params=params, timeout=timeout, trust_env=False)
    except httpx.TimeoutException:
        raise SearchError("Arama servisi zaman aşımına uğradı.") from None
    except httpx.HTTPError as exc:
        raise SearchError(f"Arama servisine ulaşılamadı ({type(exc).__name__}).") from None
    if response.status_code == 401:
        raise SearchError("SERPAPI_KEY geçersiz.")
    if response.status_code == 429:
        raise SearchError("Arama kotası doldu.")
    if response.status_code != 200:
        raise SearchError(f"Arama servisi hata verdi (HTTP {response.status_code}).")
    try:
        data = response.json()
    except ValueError:
        raise SearchError("Arama servisi geçersiz yanıt verdi.") from None
    if data.get("error") and not any(
            data.get(key) for key in ("organic_results", "local_results", "place_results")):
        # "Google hasn't returned any results" gibi durumlar boş sonuçtur
        if "results" in str(data.get("error")).lower():
            return {"organic_results": []}
        raise SearchError("Arama servisi hata verdi.")
    return data


def _name_tokens(name: str) -> List[str]:
    # Firma adının ayırt edici parçaları (3+ harf)
    normalized = normalize_company_name(name)
    return [token for token in re.split(r"[^a-z0-9]+", fold_text(normalized)) if len(token) >= 3]


def check_strong_match(domain: str, name: str) -> bool:
    # Alan adı firma adını taşıyor mu? ("rossmann.de" ↔ "Dirk Rossmann GmbH")
    label = fold_text(domain.split(".")[0]).replace("-", "")
    tokens = _name_tokens(name)
    if not tokens:
        return False
    compact = "".join(tokens)
    if compact in label or (len(label) >= 4 and label in compact):
        return True
    return any(token in label for token in tokens if len(token) >= 4)


def search_company_website(name: str, country: str,
                           search_fn: Optional[Callable[[str, str], dict]] = None) -> SearchResult:
    # Firmanın sitesini ara; aday listesi + (eminse) seçilen aday döndür
    if search_fn is None:
        api_key = get_serpapi_key()
        if not api_key:
            raise SearchError("SERPAPI_KEY tanımlı değil; web sitesini elle girin.")

        def search_fn(query, country_code):
            return query_serpapi(query, country_code, api_key)

    country_name = get_country_name_en(country)
    data = search_fn(f"{name} {country_name}".strip(), country)
    candidates, seen = [], set()
    for item in data.get("organic_results") or []:
        link = item.get("link") or ""
        if not link.startswith(("http://", "https://")):
            continue
        domain = extract_domain(link)
        if not domain or domain in seen:
            continue
        seen.add(domain)
        parts = httpx.URL(link)
        candidates.append({
            "url": f"{parts.scheme}://{parts.host}/",
            "domain": domain,
            "title": (item.get("title") or "")[:200],
            "snippet": (item.get("snippet") or "")[:300],
            "strong": check_strong_match(domain, name),
        })
        if len(candidates) >= MAX_CANDIDATES:
            break
    chosen = None
    if candidates and candidates[0]["strong"] and sum(1 for c in candidates if c["strong"]) == 1:
        chosen = candidates[0]
    return SearchResult(candidates=candidates, chosen=chosen)
