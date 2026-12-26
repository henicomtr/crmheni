"""CRM müşterisine çevirme, bağlama, bağlantıyı kaldırma ve yerel saat gösterimi."""
from datetime import datetime

import pytest

from app.models import Customer, QuoteRequest
from app.prospecting.models import Prospect, ProspectContact, ProspectEvent
from app.prospecting.services import conversion
from app.prospecting.services.dedupe import normalize_company_name
from app.prospecting.services.listing import format_local_datetime


@pytest.fixture()
def crm_db(db):
    # Ana uygulamanın customers / quote_requests tabloları da bellek içi veritabanında olsun
    bind = db.get_bind()
    Customer.__table__.create(bind, checkfirst=True)
    QuoteRequest.__table__.create(bind, checkfirst=True)
    return db


def _prospect(db, name="Alpha Market GmbH", domain="alpha.de", email="einkauf@alpha.de", person="Anna Beck"):
    prospect = Prospect(name=name, name_normalized=normalize_company_name(name), country="DE",
                        domain=domain, website=f"https://{domain}" if domain else None, city="Köln",
                        status="gonderildi", source="elle")
    db.add(prospect)
    db.flush()
    if email:
        db.add(ProspectContact(prospect_id=prospect.id, email=email, category="satin_alma_kisi", priority=1,
                               is_primary=True, person_name=person, source_url="https://alpha.de/kontakt"))
    db.commit()
    db.refresh(prospect)
    return prospect


def _events(db, prospect):
    return db.query(ProspectEvent).filter_by(prospect_id=prospect.id, kind="musteri").all()


def test_convert_creates_customer_from_card_data(crm_db):
    prospect = _prospect(crm_db)
    result = conversion.convert_to_customer(crm_db, prospect, "admin@x.com")
    assert result.code == "olusturuldu"
    customer = crm_db.get(Customer, result.customer_id)
    assert customer.name == "Alpha Market GmbH"
    assert customer.country == "Almanya"
    assert customer.email == "einkauf@alpha.de"
    assert customer.contact_person == "Anna Beck"
    assert f"aday #{prospect.id}" in customer.notes and "https://alpha.de" in customer.notes
    assert prospect.customer_id == customer.id
    assert prospect.status == "musteri"
    events = _events(crm_db, prospect)
    assert len(events) == 1 and "Gönderildi → Müşteri" in events[0].summary
    assert events[0].user_email == "admin@x.com"


def test_convert_twice_does_not_create_second_customer(crm_db):
    prospect = _prospect(crm_db)
    first = conversion.convert_to_customer(crm_db, prospect, None)
    second = conversion.convert_to_customer(crm_db, prospect, None)
    assert second.code == "zaten" and second.customer_id == first.customer_id
    assert crm_db.query(Customer).count() == 1
    assert len(_events(crm_db, prospect)) == 1


def test_convert_without_contact_leaves_email_empty(crm_db):
    prospect = _prospect(crm_db, email=None)
    result = conversion.convert_to_customer(crm_db, prospect, None)
    customer = crm_db.get(Customer, result.customer_id)
    assert customer.email is None and customer.contact_person is None


def test_candidates_by_domain_name_and_email(crm_db):
    same_domain = Customer(name="Totally Different", email="info@alpha.de")
    same_name = Customer(name="ALPHA MARKET", country="Almanya")
    same_email = Customer(name="Xyz", email="EINKAUF@alpha.de")
    unrelated = Customer(name="Beta", email="info@beta.de")
    free_mail = Customer(name="Other", email="someone@gmail.com")
    crm_db.add_all([same_domain, same_name, same_email, unrelated, free_mail])
    crm_db.commit()
    prospect = _prospect(crm_db)
    ids = [customer.id for customer in conversion.find_customer_candidates(crm_db, prospect)]
    assert ids == sorted([same_domain.id, same_name.id, same_email.id])


def test_link_to_existing_customer(crm_db):
    existing = Customer(name="Alpha Market", email="info@alpha.de")
    crm_db.add(existing)
    crm_db.commit()
    prospect = _prospect(crm_db)
    result = conversion.convert_to_customer(crm_db, prospect, None, existing_customer_id=existing.id)
    assert result.code == "baglandi" and prospect.customer_id == existing.id
    assert crm_db.query(Customer).count() == 1
    # Mevcut müşteri kaydına dokunulmaz
    assert crm_db.get(Customer, existing.id).email == "info@alpha.de"


def test_link_to_missing_customer_changes_nothing(crm_db):
    prospect = _prospect(crm_db)
    result = conversion.convert_to_customer(crm_db, prospect, None, existing_customer_id=999)
    assert result.code == "bulunamadi"
    assert prospect.customer_id is None and prospect.status == "gonderildi"
    assert _events(crm_db, prospect) == []


def test_unlink_keeps_customer_record(crm_db):
    prospect = _prospect(crm_db)
    result = conversion.convert_to_customer(crm_db, prospect, None)
    assert conversion.unlink_customer(crm_db, prospect, "admin@x.com") is True
    assert prospect.customer_id is None
    assert crm_db.get(Customer, result.customer_id) is not None
    assert prospect.status == "musteri"
    assert conversion.unlink_customer(crm_db, prospect, None) is False


def test_deleted_customer_allows_new_conversion(crm_db):
    prospect = _prospect(crm_db)
    first = conversion.convert_to_customer(crm_db, prospect, None)
    crm_db.execute(Customer.__table__.delete().where(Customer.__table__.c.id == first.customer_id))
    crm_db.commit()
    crm_db.expire_all()
    # Testte FK yok; canlıda ON DELETE SET NULL alanı boşaltır. İki durumda da bağlantı yok sayılır.
    assert conversion.get_linked_customer(crm_db, prospect) is None
    second = conversion.convert_to_customer(crm_db, prospect, None)
    assert second.code == "olusturuldu"
    assert prospect.customer_id == second.customer_id


def test_customer_has_email_for_delete_warning(crm_db):
    prospect = _prospect(crm_db)
    assert conversion.customer_has_email(crm_db, prospect, "einkauf@alpha.de") is False
    conversion.convert_to_customer(crm_db, prospect, None)
    assert conversion.customer_has_email(crm_db, prospect, " Einkauf@Alpha.de ") is True
    assert conversion.customer_has_email(crm_db, prospect, "info@alpha.de") is False


@pytest.mark.parametrize("value, expected", [
    (datetime(2026, 12, 26, 21, 30), "27.12.2026 00:30"),   # UTC+3, gün değişir
    (datetime(2026, 6, 1, 9, 5), "01.06.2026 12:05"),
    (None, ""),
])
def test_format_local_datetime(value, expected):
    assert format_local_datetime(value) == expected
