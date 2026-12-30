"""Aday firmayı CRM müşterisine çevirme.

Ana uygulamanın `customers` tablosuna yeni kayıt açar ya da benzer bir mevcut
müşteriye bağlar. Bağlantı yalnızca `prospects.customer_id` alanında tutulur;
müşteri silinirse veritabanı bu alanı boşaltır (ON DELETE SET NULL).
Bağlantıyı kaldırmak CRM'deki müşteri kaydını silmez.
"""
from dataclasses import dataclass
from typing import Optional

from sqlalchemy.orm import Session

from ..countries import get_country_name
from ..models import Prospect, ProspectStatus, STATUS_LABELS
from .dedupe import CrmIndex
from .drafting import get_primary_contact
from .settings_service import add_event

NOTE_PREFIX = "Müşteri Bulma'dan aktarıldı"


def _customer_model():
    # Ana uygulamanın modeli; döngüsel içe aktarmayı önlemek için geç yüklenir
    from ...models import Customer
    return Customer


def get_linked_customer(db: Session, prospect: Prospect):
    # Bağlı müşteri kaydı; silinmişse None
    if not prospect.customer_id:
        return None
    return db.get(_customer_model(), prospect.customer_id)


def find_customer_candidates(db: Session, prospect: Prospect) -> list:
    # Alan adı veya normalize adla eşleşen mevcut müşteriler (talepler hariç)
    Customer = _customer_model()
    ids = [entry["id"] for entry in CrmIndex(db).find(prospect.domain, prospect.name_normalized)
           if entry["kind"] == "Müşteri"]
    contact = get_primary_contact(prospect)
    if contact and contact.email:
        ids += [row.id for row in db.query(Customer.id).filter(Customer.email.ilike(contact.email)).all()]
    unique_ids = list(dict.fromkeys(ids))
    if not unique_ids:
        return []
    return db.query(Customer).filter(Customer.id.in_(unique_ids)).order_by(Customer.id).all()


def build_customer_values(prospect: Prospect) -> dict:
    # Yeni müşteri kaydının alanları; yalnızca aday kartındaki bilgiler kullanılır
    contact = get_primary_contact(prospect)
    note_lines = [f"{NOTE_PREFIX} (aday #{prospect.id})."]
    if prospect.website:
        note_lines.append(f"Web: {prospect.website}")
    if prospect.city:
        note_lines.append(f"Şehir: {prospect.city}")
    if prospect.address:
        note_lines.append(f"Adres: {prospect.address}")
    return {
        "name": prospect.name,
        "country": get_country_name(prospect.country) or prospect.country,
        "email": contact.email if contact else None,
        "phone": prospect.phone or None,
        "contact_person": (contact.person_name if contact else None) or None,
        "notes": "\n".join(note_lines),
    }


@dataclass
class ConversionResult:
    code: str                     # olusturuldu | baglandi | zaten | bulunamadi
    customer_id: Optional[int] = None


def convert_to_customer(db: Session, prospect: Prospect, user_email: Optional[str],
                        existing_customer_id: Optional[int] = None) -> ConversionResult:
    # Yeni müşteri aç veya mevcut müşteriye bağla; durum "Müşteri" olur, zaman çizelgesine yazılır
    linked = get_linked_customer(db, prospect)
    if linked:
        return ConversionResult("zaten", linked.id)
    Customer = _customer_model()
    if existing_customer_id:
        customer = db.get(Customer, existing_customer_id)
        if not customer:
            return ConversionResult("bulunamadi")
        code = "baglandi"
        summary = f"CRM'deki mevcut müşteriye bağlandı: #{customer.id} {customer.name}"
    else:
        customer = Customer(**build_customer_values(prospect))
        db.add(customer)
        db.flush()
        code = "olusturuldu"
        summary = f"CRM'de müşteri kaydı açıldı: #{customer.id} {customer.name}"
    previous_status = prospect.status
    prospect.customer_id = customer.id
    prospect.status = ProspectStatus.MUSTERI
    if previous_status != ProspectStatus.MUSTERI:
        summary += f"; durum: {STATUS_LABELS.get(previous_status, previous_status)} → Müşteri"
    add_event(db, prospect.id, "musteri", summary, user_email,
              data={"customer_id": customer.id, "olusturuldu": code == "olusturuldu"})
    db.commit()
    return ConversionResult(code, customer.id)


def unlink_customer(db: Session, prospect: Prospect, user_email: Optional[str]) -> bool:
    # Bağlantıyı kaldır; CRM'deki müşteri kaydı yerinde kalır, durum değişmez
    if not prospect.customer_id:
        return False
    old_id = prospect.customer_id
    prospect.customer_id = None
    add_event(db, prospect.id, "musteri",
              f"CRM müşteri bağlantısı kaldırıldı (#{old_id}); müşteri kaydı silinmedi.",
              user_email, data={"customer_id": old_id, "kaldirildi": True})
    db.commit()
    return True


def customer_has_email(db: Session, prospect: Prospect, email: str) -> bool:
    # "Kişiyi sil" sonrası uyarı: bağlı müşteri kaydında bu adres duruyor mu
    customer = get_linked_customer(db, prospect)
    return bool(customer and customer.email and customer.email.strip().lower() == (email or "").strip().lower())
