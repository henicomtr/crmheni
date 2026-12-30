""""Bilgileri bul" işi: site arama → tarama → adres çıkarma → MX kontrolü → kayıt.

Bu adımda yapay zekâ kullanılmaz. Hiçbir adres tahmin edilmez; tedarikçi
formu yalnızca bağlantı olarak kaydedilir, asla doldurulmaz.
"""
from typing import Callable, List, Optional

from sqlalchemy.orm import Session

from ..models import JobStatus, Prospect, ProspectContact, ProspectJob, ProspectPage, ProspectStatus, utcnow
from .crawler import CrawlResult, crawl_site
from .donotcontact import hash_email, load_hashes, scrub_blocked_emails
from .dedupe import extract_domain, find_duplicate, normalize_website
from .emails import MxCache, check_mx
from .jobs import finish_job, register_job_handler
from .netguard import SafeFetcher
from .search import SearchError, search_company_website
from .settings_service import add_event

JOB_KIND = "bilgi_bul"

# Testlerde değiştirilebilen dış bağımlılıklar
_dependencies = {
    "fetcher_factory": lambda: SafeFetcher(),
    "search_fn": None,        # None → gerçek SerpAPI
    "mx_checker": check_mx,
}


def set_dependencies(**overrides):
    # Dış servisleri değiştir (testler için)
    _dependencies.update(overrides)


def _save_pages(db: Session, prospect: Prospect, crawl: CrawlResult, blocked: set):
    # Önceki tarama metinlerini yenileriyle değiştir (alıntı doğrulaması son taramaya göre yapılır).
    # "Bir daha yazma" listesindeki adresler metne yazılmaz.
    db.query(ProspectPage).filter(ProspectPage.prospect_id == prospect.id).delete(synchronize_session=False)
    for page in crawl.pages:
        db.add(ProspectPage(prospect_id=prospect.id, url=page.url[:1000], page_kind=page.kind,
                            title=page.title, text=scrub_blocked_emails(page.text, blocked),
                            status_code=page.status_code))


def _save_contacts(db: Session, prospect: Prospect, crawl: CrawlResult, mx: MxCache, blocked: set) -> dict:
    # Bulunan adresleri MX kontrolünden geçirip kaydet; özet döndür.
    # "Bir daha yazma" listesindeki adres kaydedilmez (özete de yazılmaz, yalnızca sayılır).
    existing = {contact.email: contact for contact in prospect.contacts}
    added, updated, rejected = [], [], []
    skipped_blocked = 0
    now = utcnow()
    for item in crawl.emails:
        if hash_email(item.email) in blocked:
            skipped_blocked += 1
            continue
        mx_ok = mx.check(item.email)
        if mx_ok is False:
            rejected.append(item.email)
            continue
        contact = existing.get(item.email)
        if contact:
            if contact.is_manual:
                continue
            contact.category, contact.priority = item.category, item.priority
            contact.source_url, contact.found_at, contact.mx_ok = item.source_url[:1000], now, mx_ok
            contact.person_name = contact.person_name or item.person_name
            updated.append(item.email)
            continue
        contact = ProspectContact(prospect_id=prospect.id, email=item.email, category=item.category,
                                  priority=item.priority, person_name=item.person_name,
                                  source_url=item.source_url[:1000], found_at=now, is_manual=False, mx_ok=mx_ok)
        db.add(contact)
        prospect.contacts.append(contact)
        added.append(item.email)
    select_primary_contact(prospect)
    return {"added": added, "updated": updated, "rejected_mx": rejected, "skipped_blocked": skipped_blocked}


def select_primary_contact(prospect: Prospect):
    # Birincil adres yoksa en öncelikli (MX'i sorunsuz) adresi birincil yap
    contacts = list(prospect.contacts)
    if not contacts or any(contact.is_primary for contact in contacts):
        return
    usable = [contact for contact in contacts if contact.category != "ilgisiz"]
    if not usable:
        return
    best = sorted(usable, key=lambda contact: (contact.priority, contact.mx_ok is not True, contact.email))[0]
    best.is_primary = True


def _search_site(db: Session, job: ProspectJob, prospect: Prospect, progress: Callable) -> Optional[str]:
    # Site bilinmiyorsa ara; eminse siteyi ayarla, değilse adayları işe yaz ve None döndür
    progress(5, "Web sitesi aranıyor")
    try:
        found = search_company_website(prospect.name, prospect.country, _dependencies["search_fn"])
    except SearchError as exc:
        finish_job(db, job, JobStatus.HATA, str(exc))
        add_event(db, prospect.id, "bilgi_bul", f"Site araması yapılamadı: {exc}", job.created_by)
        db.commit()
        return None
    for candidate in found.candidates:
        duplicate = find_duplicate(db, candidate["domain"], prospect.name_normalized, prospect.country,
                                   exclude_id=prospect.id)
        candidate["duplicate_of"] = ({"id": duplicate.id, "name": duplicate.name}
                                     if duplicate and duplicate.domain == candidate["domain"] else None)
    chosen = found.chosen if found.chosen and not found.chosen.get("duplicate_of") else None
    if not chosen:
        if found.candidates:
            message = "Site kesin bulunamadı; adaylardan birini seçin."
        else:
            message = "Arama sonucu yok; web sitesini elle girin."
        finish_job(db, job, JobStatus.TAMAM, message, {"candidates": found.candidates, "needs_choice": True})
        add_event(db, prospect.id, "bilgi_bul", message, job.created_by)
        db.commit()
        return None
    set_prospect_website(db, prospect, chosen["url"])
    add_event(db, prospect.id, "bilgi_bul", f"Web sitesi aramayla bulundu: {chosen['domain']}", job.created_by)
    db.commit()
    return prospect.website


def set_prospect_website(db: Session, prospect: Prospect, url: str):
    # Firmanın sitesini ayarla (alan adı mükerrer kontrolü çağıran tarafta yapılır)
    prospect.website = normalize_website(url)
    prospect.domain = extract_domain(url)


def run_find_info(db: Session, job: ProspectJob, progress: Callable):
    # "Bilgileri bul" işinin gövdesi
    prospect = db.get(Prospect, job.prospect_id)
    if not prospect:
        finish_job(db, job, JobStatus.HATA, "Firma bulunamadı.")
        return
    website = prospect.website
    if not website:
        website = _search_site(db, job, prospect, progress)
        if not website:
            return

    fetcher = _dependencies["fetcher_factory"]()
    try:
        crawl = crawl_site(website, fetcher, country=prospect.country, progress=progress)
    finally:
        close = getattr(fetcher, "close", None)
        if close:
            close()

    progress(92, "Adresler doğrulanıyor (MX)")
    summary = {"pages": len(crawl.pages), "errors": crawl.errors[:20], "blocked_by_robots": crawl.blocked_by_robots}
    blocked = load_hashes(db)
    if crawl.pages:
        _save_pages(db, prospect, crawl, blocked)
    contact_summary = _save_contacts(db, prospect, crawl, MxCache(_dependencies["mx_checker"]), blocked)
    summary.update(contact_summary)

    if crawl.phones and not prospect.phone:
        prospect.phone = " / ".join(crawl.phones[:2])[:100]

    if crawl.supplier_form_url:
        prospect.supplier_form_url = crawl.supplier_form_url
        prospect.supplier_form_found_on = crawl.supplier_form_found_on
    summary["supplier_form_url"] = crawl.supplier_form_url

    if not crawl.pages:
        reason = crawl.errors[0] if crawl.errors else "Site taranamadı."
        add_event(db, prospect.id, "bilgi_bul", f"Bilgi bulunamadı: {reason}", job.created_by)
        finish_job(db, job, JobStatus.HATA, reason, summary)
        return

    prospect.info_found_at = utcnow()
    if prospect.status == ProspectStatus.YENI:
        prospect.status = ProspectStatus.BILGI_BULUNDU
    parts = [f"{len(crawl.pages)} sayfa tarandı"]
    usable = [contact for contact in prospect.contacts if contact.category != "ilgisiz"]
    parts.append(f"{len(contact_summary['added'])} yeni adres" if contact_summary["added"] else "yeni adres yok")
    if not usable:
        parts.append("mail adresi bulunamadı")
    if contact_summary["rejected_mx"]:
        parts.append(f"{len(contact_summary['rejected_mx'])} adres MX kaydı olmadığı için alınmadı")
    if contact_summary["skipped_blocked"]:
        parts.append(f"{contact_summary['skipped_blocked']} adres \"bir daha yazma\" listesinde olduğu için alınmadı")
    if crawl.supplier_form_url:
        parts.append("tedarikçi formu bulundu")
    message = "Bilgiler bulundu: " + ", ".join(parts) + "."
    add_event(db, prospect.id, "bilgi_bul", message, job.created_by, data=summary)
    finish_job(db, job, JobStatus.TAMAM, message, summary)


register_job_handler(JOB_KIND, run_find_info)
