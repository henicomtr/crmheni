""""Bir daha yazma" listesi ve "Kişiyi sil".

Listede adresin kendisi değil, küçük harfe çevrilmiş halinin SHA-256 hash'i
tutulur. "Kişiyi sil" kişinin adresini ve adını modülün bütün kayıtlarından
temizler (adres kaydı, taslaklar, gönderim kayıtları, zaman çizelgesi, taranan
sayfa metinleri, tespit alıntıları, iş sonuçları); geriye yalnızca hash kalır.
Gönderim satırları silinmez: günlük limit ve 30 gün kuralı sayımı bozulmasın diye
adres ve metin "[silindi]" ile değiştirilir.
"""
import hashlib
import re
from typing import Iterable, List, Optional, Set

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import (
    DoNotContact, EmailDraft, OutgoingEmail, ProspectContact, ProspectEvent, ProspectFinding, ProspectJob,
    ProspectPage, utcnow,
)

REDACTED = "[silindi]"
_EMAIL_IN_TEXT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._%+-]{0,63}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24}")


def hash_email(email: str) -> str:
    # Adresin karşılaştırma için hash'i (büyük/küçük harf ve boşluk farkı yok sayılır)
    return hashlib.sha256((email or "").strip().lower().encode("utf-8")).hexdigest()


def is_blocked(db: Session, email: str) -> bool:
    # Adres "bir daha yazma" listesinde mi?
    if not email:
        return False
    return db.query(DoNotContact.id).filter(DoNotContact.email_hash == hash_email(email)).first() is not None


def load_hashes(db: Session) -> Set[str]:
    # Listenin tamamı (küçük tablo; tarama sırasında tek sorguda kontrol için)
    return {row[0] for row in db.query(DoNotContact.email_hash).all()}


def count_entries(db: Session) -> int:
    # Listede kaç adres var (yalnızca sayı gösterilir)
    return db.query(DoNotContact.id).count()


def add_to_list(db: Session, email: str, reason: str, user_email: Optional[str]) -> bool:
    # Hash'i listeye ekle; zaten varsa False (commit çağırana aittir)
    email_hash = hash_email(email)
    if db.query(DoNotContact.id).filter(DoNotContact.email_hash == email_hash).first():
        return False
    try:
        with db.begin_nested():
            db.add(DoNotContact(email_hash=email_hash, reason=(reason or "")[:200] or None,
                                created_by=user_email, created_at=utcnow()))
    except IntegrityError:
        return False
    return True


def scrub_blocked_emails(text: Optional[str], hashes: Set[str]) -> Optional[str]:
    # Metindeki listede olan adresleri "[silindi]" yap (yeniden taramada sayfa metni için)
    if not text or not hashes:
        return text
    return _EMAIL_IN_TEXT_RE.sub(lambda match: REDACTED if hash_email(match.group(0)) in hashes else match.group(0),
                                 text)


def _build_pattern(needles: Iterable[str]) -> Optional[re.Pattern]:
    # Silinecek ifadeler için büyük/küçük harf duyarsız desen (uzun olan önce)
    cleaned = sorted({needle.strip() for needle in needles if needle and len(needle.strip()) >= 3},
                     key=len, reverse=True)
    if not cleaned:
        return None
    return re.compile("|".join(re.escape(needle) for needle in cleaned), re.IGNORECASE)


def _scrub(value, pattern: re.Pattern):
    # Metin, liste veya sözlükte (JSON) geçen ifadeleri değiştir
    if isinstance(value, str):
        return pattern.sub(REDACTED, value)
    if isinstance(value, list):
        return [_scrub(item, pattern) for item in value]
    if isinstance(value, dict):
        return {key: _scrub(item, pattern) for key, item in value.items()}
    return value


def _scrub_columns(rows, pattern: re.Pattern, columns: List[str]) -> int:
    # Satırlarda verilen kolonları temizle; kaç satır değişti
    changed = 0
    for row in rows:
        row_changed = False
        for column in columns:
            old = getattr(row, column)
            new = _scrub(old, pattern)
            if new != old:
                setattr(row, column, new)
                row_changed = True
        changed += row_changed
    return changed


def _remove_from_search(job: ProspectJob, email: str) -> int:
    # Arama sonucundaki firmalardan bu adresi çıkar; değiştiyse 1
    companies = (job.result or {}).get("companies") or []
    cleaned = [{**company, "emails": [item for item in company.get("emails") or [] if item["email"] != email]}
               for company in companies]
    if cleaned == companies:
        return 0
    job.result = {**job.result, "companies": cleaned}
    return 1


def delete_person(db: Session, contact: ProspectContact, user_email: Optional[str]) -> dict:
    """Kişinin adresini ve adını sil, hash'ini listeye ekle (commit çağırana aittir).

    Aynı adres başka firmalarda da kayıtlıysa onlar da silinir. Kişi adı yalnızca bu
    adresin bağlı olduğu firmaların kayıtlarından temizlenir (başka firmada aynı adı
    taşıyan başka biri olabilir).
    """
    email = contact.email
    names = {contact.person_name} if contact.person_name else set()
    same_address = db.query(ProspectContact).filter(ProspectContact.email == email).all()
    prospect_ids = {row.prospect_id for row in same_address} | {contact.prospect_id}
    for row in same_address:
        if row.person_name:
            names.add(row.person_name)
    add_to_list(db, email, "kişi silindi", user_email)

    full_pattern = _build_pattern([email, *names])
    summary = {"contacts": 0, "emails": 0, "drafts": 0, "events": 0, "pages": 0, "findings": 0, "jobs": 0}

    # Gönderim kayıtları: bu adrese gidenler (hangi firma olursa olsun) adres ve metinden arındırılır
    for row in db.query(OutgoingEmail).filter(
            (OutgoingEmail.to_email == email) | (OutgoingEmail.delivered_to == email)).all():
        if row.to_email == email:
            row.to_email = REDACTED
            row.body = REDACTED
            row.subject = _scrub(row.subject, full_pattern)
        if row.delivered_to == email:
            row.delivered_to = REDACTED
        row.error = _scrub(row.error, full_pattern) if row.error else row.error
        summary["emails"] += 1

    for row in same_address:
        prospect = row.prospect
        was_primary = row.is_primary
        if prospect is not None and row in prospect.contacts:
            prospect.contacts.remove(row)
        db.delete(row)
        summary["contacts"] += 1
        if was_primary and prospect is not None:
            from .info_finder import select_primary_contact
            select_primary_contact(prospect)

    ids = list(prospect_ids)
    summary["drafts"] = _scrub_columns(
        db.query(EmailDraft).filter(EmailDraft.prospect_id.in_(ids)).all(), full_pattern,
        ["subject", "body", "subject_tr", "body_tr", "used_findings", "instruction"])
    summary["emails"] += _scrub_columns(
        db.query(OutgoingEmail).filter(OutgoingEmail.prospect_id.in_(ids)).all(), full_pattern,
        ["subject", "body", "error", "override_reason"])
    summary["events"] = _scrub_columns(
        db.query(ProspectEvent).filter(ProspectEvent.prospect_id.in_(ids)).all(), full_pattern,
        ["summary", "data"])
    # Taranan sayfalar başka kişilerin adlarını da içerir; yalnızca adres (ve bilinen ad) temizlenir
    summary["pages"] = _scrub_columns(
        db.query(ProspectPage).filter(ProspectPage.prospect_id.in_(ids)).all(), full_pattern, ["text", "title"])
    summary["findings"] = _scrub_columns(
        db.query(ProspectFinding).filter(ProspectFinding.prospect_id.in_(ids)).all(), full_pattern,
        ["quote", "value"])
    summary["jobs"] = _scrub_columns(
        db.query(ProspectJob).filter(ProspectJob.prospect_id.in_(ids)).all(), full_pattern,
        ["result", "params", "message"])
    # Firma arama sonuçları bir firmaya bağlı değildir; adres (ve kişi adı) hepsinden temizlenir
    for job in db.query(ProspectJob).filter(ProspectJob.prospect_id.is_(None)).all():
        summary["jobs"] += _remove_from_search(job, email)
    return summary
