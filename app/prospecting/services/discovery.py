"""Anahtar kelime + ülke ile firma arama ("firma_ara" işi).

Google web sonuçları ve Google Haritalar (SerpAPI) → firmaların siteleri taranır →
e-posta, telefon ve adres listelenir. Puanlama veya yapay zekâ elemesi YOKTUR;
hangi firmanın ekleneceğini kullanıcı seçer. Claude yalnızca anahtar kelimeyi
ülkenin diline çevirmek için (isteğe bağlı) kullanılır.

Sonuçlar prospect_jobs.result içinde durur; seçilmeyen firma kaydedilmez.
"""
import io
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable, List, Optional

import httpx
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..countries import get_country_name, get_country_name_en
from ..models import JobStatus, Prospect, ProspectContact, ProspectJob, ProspectStatus, utcnow
from . import ai_client
from .crawler import crawl_site
from .dedupe import CrmIndex, extract_domain, find_duplicate, normalize_company_name
from .donotcontact import hash_email, load_hashes
from .emails import CATEGORY_PRIORITY, MxCache, check_mx
from .importer import create_prospect
from .info_finder import select_primary_contact
from .jobs import finish_job, register_job_handler
from .netguard import SafeFetcher
from .phones import merge_phones
from .search import SearchError, get_serpapi_key, query_serpapi

logger = logging.getLogger(__name__)

JOB_KIND = "firma_ara"
SOURCE = "arama"

# Arama genişliği → en fazla SerpAPI isteği (her istek kotadan bir arama harcar)
BREADTH_LIMITS = {"dar": 3, "normal": 6, "genis": 10}
BREADTH_LABELS = {"dar": "Dar (en fazla 3 arama)", "normal": "Normal (en fazla 6 arama)",
                  "genis": "Geniş (en fazla 10 arama)"}
SOURCE_LABELS = {"web": "Google", "harita": "Google Haritalar"}

MAX_COMPANIES = 150
CRAWL_WORKERS = 6
CRAWL_PAGES = 5
CRAWL_SECONDS = 45
SAVE_EVERY = 10
MAX_KEYWORD_CHARS = 150
MAX_EMAILS = 10

# Firma sitesi olmayan yaygın siteler (alan adının ilk parçası; uzantı fark etmez).
# Yalnızca açıkça firma olmayanlar burada; şüpheli sonucu kullanıcı kendisi eler.
_NOT_COMPANY_LABELS = {
    "wikipedia", "wiktionary", "reddit", "pinterest", "quora", "indeed", "glassdoor", "amazon", "ebay", "alibaba",
    "aliexpress", "made-in-china", "europages", "kompass", "yelp", "yellowpages", "gelbeseiten", "wlw",
    "tripadvisor", "etsy", "tradeindia", "indiamart", "exportersindia", "globalsources", "dnb", "zoominfo",
}

# Testlerde değiştirilebilen dış bağımlılıklar
_dependencies = {
    "fetcher_factory": lambda: SafeFetcher(),
    "query_fn": None,         # None → gerçek SerpAPI: (query, country, engine, start) → dict
    "mx_checker": check_mx,
}


def set_dependencies(**overrides):
    # Dış servisleri değiştir (testler için)
    _dependencies.update(overrides)


class KeywordOutput(BaseModel):
    """Anahtar kelimenin ülke dilindeki karşılıkları."""
    phrases: List[str] = Field(min_length=1, max_length=3)


# ── Arama ─────────────────────────────────────────────────────────────────────

def translate_keyword(keyword: str, country: str) -> List[str]:
    # Anahtar kelimeyi ülkenin diline çevir (AIError çağırana gider)
    output = ai_client.request_structured(
        ai_client.load_prompt("keywords_system"),
        ai_client.render_prompt(ai_client.load_prompt("keywords_user"), {
            "country": get_country_name_en(country) or country, "keyword": keyword}),
        KeywordOutput)
    return [" ".join(phrase.split())[:MAX_KEYWORD_CHARS] for phrase in output.phrases if phrase.strip()]


def build_queries(keyword: str, translations: List[str]) -> List[str]:
    # Kullanıcının yazdığı kelime önce; aynı ifadeler tekrarlanmaz
    queries, seen = [], set()
    for phrase in [keyword, *translations]:
        key = phrase.casefold()
        if phrase and key not in seen:
            seen.add(key)
            queries.append(phrase)
    return queries


def _check_not_company(domain: str) -> bool:
    # Ansiklopedi, pazar yeri, rehber gibi firma sitesi olmayan alan adı mı?
    return any(part in _NOT_COMPANY_LABELS for part in domain.split(".")[:-1])


def parse_web_results(data: dict) -> tuple:
    # Google web sonuçları → (firma kayıtları, atlanan sayısı)
    companies, skipped = [], 0
    for item in data.get("organic_results") or []:
        link = item.get("link") or ""
        domain = extract_domain(link) if link.startswith(("http://", "https://")) else None
        if not domain or _check_not_company(domain):
            skipped += 1
            continue
        try:
            parts = httpx.URL(link)
        except httpx.InvalidURL:
            skipped += 1
            continue
        companies.append({
            "name": (item.get("source") or item.get("title") or domain).strip()[:300],
            "website": f"{parts.scheme}://{parts.host}/", "domain": domain,
            "phones": [], "address": "", "kind": "",
            "snippet": (item.get("snippet") or item.get("title") or "")[:300], "sources": ["web"],
        })
    return companies, skipped


def parse_map_results(data: dict) -> tuple:
    # Google Haritalar sonuçları → (firma kayıtları, atlanan sayısı); sitesi olmayan firma da alınır
    companies, skipped = [], 0
    results = data.get("local_results") or []
    place = data.get("place_results")
    if not results and isinstance(place, dict):
        results = [place]     # tek eşleşmede servis liste yerine tek kayıt döndürür
    for item in results:
        name = (item.get("title") or "").strip()
        if not name:
            skipped += 1
            continue
        website = item.get("website") or ""
        domain = extract_domain(website) if website.startswith(("http://", "https://")) else None
        if domain and _check_not_company(domain):
            domain = None
        kind = item.get("type")
        kind = ", ".join(str(value) for value in kind[:3]) if isinstance(kind, list) else str(kind or "")
        companies.append({
            "name": name[:300], "website": website[:500] if domain else "", "domain": domain or "",
            "phones": merge_phones([str(item.get("phone") or "")]),
            "address": str(item.get("address") or "")[:500], "kind": kind[:200],
            "snippet": "", "sources": ["harita"],
        })
    return companies, skipped


def merge_company(companies: List[dict], new: dict):
    # Aynı firmayı (alan adı; yoksa ad + adres) tek kayıtta birleştir
    name_key = normalize_company_name(new["name"])
    for current in companies:
        if new["domain"] and current["domain"]:
            same = new["domain"] == current["domain"]
        else:
            same = (name_key and name_key == normalize_company_name(current["name"])
                    and (not new["address"] or not current["address"] or new["address"] == current["address"]))
        if not same:
            continue
        if "harita" in new["sources"] and "harita" not in current["sources"]:
            current["name"] = new["name"]      # Haritalar'daki ad sayfa başlığından daha güvenilir
        for source in new["sources"]:
            if source not in current["sources"]:
                current["sources"].append(source)
        current["phones"] = merge_phones(current["phones"], new["phones"])
        for key in ("website", "domain", "address", "kind", "snippet"):
            current[key] = current[key] or new[key]
        return
    companies.append(new)


def _query_real(query: str, country: str, engine: str, start: int) -> dict:
    # Gerçek SerpAPI isteği
    api_key = get_serpapi_key()
    if not api_key:
        raise SearchError("SERPAPI_KEY tanımlı değil.")
    return query_serpapi(query, country, api_key, timeout=40.0, engine=engine, start=start)


def search_companies(queries: List[str], country: str, city: str, sources: List[str], limit: int,
                     progress: Callable) -> dict:
    # Sorguları kaynak kaynak, sayfa sayfa çalıştır; istek sınırında dur
    query_fn = _dependencies["query_fn"] or _query_real
    place = ", ".join(part for part in (city, get_country_name_en(country)) if part)
    companies: List[dict] = []
    notes: List[str] = []
    skipped = calls = failures = page = 0
    active = [(query, source) for query in queries for source in sources]
    while active and calls < limit and failures < 2 and len(companies) < MAX_COMPANIES:
        remaining = []
        for query, source in active:
            if calls >= limit or failures >= 2:
                break
            progress(5 + int(20 * calls / limit), f"{SOURCE_LABELS[source]} aranıyor: {query}")
            engine, step = ("google_maps", 20) if source == "harita" else ("google", 10)
            text = f"{query} in {place}" if source == "harita" else f"{query} {place}"
            calls += 1
            try:
                data = query_fn(text, country, engine, page * step)
            except SearchError as exc:
                failures += 1
                note = f"{SOURCE_LABELS[source]}: {exc}"
                if note not in notes:
                    notes.append(note)
                continue
            failures = 0
            found, dropped = (parse_map_results if source == "harita" else parse_web_results)(data)
            skipped += dropped
            for company in found:
                merge_company(companies, company)
            if found:
                remaining.append((query, source))
        active = remaining
        page += 1
    if len(companies) > MAX_COMPANIES:
        notes.append(f"{len(companies)} firma bulundu; ilk {MAX_COMPANIES} tanesi listelendi.")
        companies = companies[:MAX_COMPANIES]
    for number, company in enumerate(companies, start=1):
        company.update(id=number, emails=[], supplier_form_url="", scan="bekliyor", scan_note="")
    return {"companies": companies, "notes": notes, "skipped": skipped, "calls": calls}


# ── Site tarama (iş parçacığında; veritabanına dokunmaz) ──────────────────────

def scan_company(website: str, country: str, blocked: set) -> dict:
    # Firmanın sitesinden e-posta ve telefonları topla
    fetcher = _dependencies["fetcher_factory"]()
    try:
        crawl = crawl_site(website, fetcher, country=country, max_pages=CRAWL_PAGES, deadline_seconds=CRAWL_SECONDS)
    finally:
        close = getattr(fetcher, "close", None)
        if close:
            close()
    mx = MxCache(_dependencies["mx_checker"])
    emails = []
    for item in crawl.emails:
        # İK/basın gibi ilgisiz adresler ve "bir daha yazma" listesindekiler listelenmez
        if item.category == "ilgisiz" or hash_email(item.email) in blocked:
            continue
        mx_ok = mx.check(item.email)
        if mx_ok is False:
            continue
        emails.append({"email": item.email, "category": item.category, "person_name": item.person_name,
                       "source_url": item.source_url[:1000], "mx_ok": mx_ok})
        if len(emails) >= MAX_EMAILS:
            break
    note = "" if crawl.pages and emails else (crawl.errors[0] if crawl.errors else "")
    return {"emails": emails, "phones": crawl.phones, "supplier_form_url": crawl.supplier_form_url or "",
            "scan": "tamam" if crawl.pages else "hata", "scan_note": note[:300]}


def _scan_all(db: Session, job: ProspectJob, result: dict, country: str, progress: Callable):
    # Siteleri birkaç iş parçacığıyla tara; ara sonuçları kaydet (yarıda kalırsa bulunanlar dursun)
    pending = []
    for company in result["companies"]:
        if not company["website"]:
            company["scan"] = "site_yok"
        elif find_duplicate(db, company["domain"], normalize_company_name(company["name"]), country):
            company["scan"] = "kayitli"      # zaten listede; yeniden taranmaz
        else:
            pending.append(company)
    blocked = load_hashes(db)
    _save_result(db, job, result)
    if not pending:
        return
    with ThreadPoolExecutor(max_workers=CRAWL_WORKERS) as pool:
        futures = {pool.submit(scan_company, company["website"], country, blocked): company for company in pending}
        for done, future in enumerate(as_completed(futures), start=1):
            company = futures[future]
            try:
                info = future.result()
            except Exception:  # noqa: BLE001 — tek site hatası listeyi durdurmasın
                logger.exception("Müşteri Bulma: site taranamadı")
                info = {"scan": "hata", "scan_note": "Site taranamadı."}
            company["phones"] = merge_phones(company["phones"], info.pop("phones", []))
            company.update(info)
            if done % SAVE_EVERY == 0:
                _save_result(db, job, result)
            progress(25 + int(73 * done / len(pending)),
                     f"İletişim bilgileri toplanıyor: {done}/{len(pending)} site")


def _save_result(db: Session, job: ProspectJob, result: dict):
    # JSON kolonunun değiştiği anlaşılsın diye yeni nesne ata
    job.result = {**result, "companies": [dict(company) for company in result["companies"]]}
    db.commit()


def run_discovery(db: Session, job: ProspectJob, progress: Callable):
    # "firma_ara" işinin gövdesi
    params = job.params or {}
    keyword, country = params["keyword"], params["country"]
    notes, translations = [], []
    if params.get("local_language"):
        progress(2, "Anahtar kelime ülkenin diline çevriliyor")
        try:
            translations = translate_keyword(keyword, country)
        except ai_client.AIError as exc:
            notes.append(f"Kelime ülke diline çevrilemedi, yazdığınız gibi arandı: {exc}")
    queries = build_queries(keyword, translations)
    result = search_companies(queries, country, params.get("city") or "", params["sources"],
                              BREADTH_LIMITS[params["breadth"]], progress)
    result["notes"] = notes + result["notes"]
    result["queries"] = queries
    if not result["companies"]:
        failed = len(result["notes"]) > len(notes)
        message = result["notes"][-1] if failed else "Sonuç bulunamadı; başka bir anahtar kelime deneyin."
        finish_job(db, job, JobStatus.HATA if failed else JobStatus.TAMAM, message, result)
        return
    _scan_all(db, job, result, country, progress)
    companies = [dict(company) for company in result["companies"]]
    message = (f"{len(companies)} firma bulundu; {sum(1 for c in companies if c['emails'])} firmada e-posta, "
               f"{sum(1 for c in companies if c['phones'])} firmada telefon var.")
    finish_job(db, job, JobStatus.TAMAM, message, {**result, "companies": companies})


register_job_handler(JOB_KIND, run_discovery)


# ── Sonuç listesi ─────────────────────────────────────────────────────────────

def build_rows(db: Session, job: ProspectJob) -> List[dict]:
    # Ekran/Excel satırları: kayıtlı firma ve CRM benzerliği güncel duruma göre işaretlenir
    companies = (job.result or {}).get("companies") or []
    if not companies:
        return []
    country = (job.params or {}).get("country") or ""
    crm, blocked, rows = CrmIndex(db), load_hashes(db), []
    for company in companies:
        name_key = normalize_company_name(company["name"])
        rows.append({
            **company,
            "emails": [item for item in company["emails"] if hash_email(item["email"]) not in blocked],
            "duplicate": find_duplicate(db, company["domain"] or None, name_key, country),
            "crm_matches": crm.find(company["domain"] or None, name_key),
        })
    return rows


def add_selected(db: Session, job: ProspectJob, names: dict, user_email: str) -> dict:
    # Seçilen firmaları ({satır no: ad}) aday firma olarak kaydet; kayıtlı olan atlanır
    params = job.params or {}
    country, created, skipped = params["country"], 0, 0
    for row in build_rows(db, job):
        if row["id"] not in names:
            continue
        name = (names[row["id"]] or "").strip()[:300] or row["name"]
        # Aynı istekte eklenenler de görülsün diye yeniden bakılır (autoflush kapalı olabilir)
        db.flush()
        if find_duplicate(db, row["domain"] or None, normalize_company_name(name), country):
            skipped += 1
            continue
        prospect = create_prospect(
            db, name=name, country=country, website=row["website"] or None, city=params.get("city"),
            address=row["address"], note=None, source=SOURCE, user_email=user_email,
            origin_text=f"arama: \"{params['keyword']}\", {get_country_name(country)}",
            crm_matches=row["crm_matches"])
        prospect.phone = " / ".join(row["phones"][:2])[:100] or None
        prospect.supplier_form_url = row["supplier_form_url"] or None
        now = utcnow()
        for item in row["emails"]:
            prospect.contacts.append(ProspectContact(
                email=item["email"], category=item["category"], priority=CATEGORY_PRIORITY[item["category"]],
                person_name=item["person_name"], source_url=item["source_url"], found_at=now, is_manual=False,
                mx_ok=item["mx_ok"]))
        select_primary_contact(prospect)
        if row["emails"]:
            prospect.status = ProspectStatus.BILGI_BULUNDU
        created += 1
    db.commit()
    return {"created": created, "skipped": skipped}


def get_recent_searches(db: Session, limit: int = 20) -> List[ProspectJob]:
    # Son aramalar (en yeni önce)
    return (db.query(ProspectJob).filter(ProspectJob.kind == JOB_KIND)
            .order_by(ProspectJob.id.desc()).limit(limit).all())


def build_results_xlsx(rows: List[dict], country: str) -> bytes:
    # Arama sonucunun tamamını Excel'e dök
    from openpyxl import Workbook
    from openpyxl.styles import Font

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Arama sonucu"
    sheet.append(["Firma", "Ülke", "Web sitesi", "E-posta", "Diğer e-postalar", "Telefon", "Adres", "Faaliyet",
                  "Kaynak", "Kayıtlı mı"])
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    for row in rows:
        emails = [item["email"] for item in row["emails"]]
        sheet.append([row["name"], get_country_name(country), row["website"], emails[0] if emails else "",
                      ", ".join(emails[1:]), " / ".join(row["phones"]), row["address"],
                      row["kind"] or row["snippet"], ", ".join(SOURCE_LABELS[source] for source in row["sources"]),
                      "Evet" if row["duplicate"] else ""])
        for cell in sheet[sheet.max_row]:
            if cell.data_type == "f":
                cell.data_type = "s"      # dış kaynaktan gelen "=..." metni formül olarak çalışmasın
    for index, width in enumerate([36, 14, 32, 32, 40, 26, 44, 40, 22, 10], start=1):
        sheet.column_dimensions[sheet.cell(row=1, column=index).column_letter].width = width
    sheet.freeze_panes = "A2"
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
