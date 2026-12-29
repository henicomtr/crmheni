"""Proforma firma seçimi (Heni / Aden) testleri — bellek içi SQLite, gerçek SMTP yok."""
import io

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import routes_proforma
from app.auth import create_token
from app.database import Base, get_db
from app.models import ProformaInvoice, SiteSettings, User
from app.services import proforma_company_service as company_service
from app.services import proforma_service
from datetime import datetime

YEAR = datetime.utcnow().year
HENI_USD = "TR910001200935100053000812"
ADEN_USD = "TR900013400002267791400002"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False)
    db = session_factory()
    db.add(User(email="a@test.local", password="x", is_superadmin=True))
    db.add(SiteSettings(logo_url="/static/logo.png", seller_signature_url="/static/imza.png"))
    db.commit()
    company_service.create_default_companies(db)
    monkeypatch.setattr(company_service, "UPLOAD_DIR", str(tmp_path))

    def override_db():
        session = session_factory()
        try:
            yield session
        finally:
            session.close()

    app = FastAPI()
    app.include_router(routes_proforma.router)
    app.dependency_overrides[get_db] = override_db
    client = TestClient(app, follow_redirects=False)
    client.cookies.set("token", create_token({"sub": "a@test.local"}))
    yield client, db
    db.close()
    engine.dispose()


def create(client, company_code, **extra):
    data = {"company_code": company_code, "currency": "USD", "buyer_email": "b@test.local",
            "buyer_company": "Buyer", "desc_1": "Capsule", "qty_1": "10", "price_1": "2", **extra}
    response = client.post("/esk/proformalar/yeni", data=data)
    assert response.status_code == 303
    return int(response.headers["location"].rsplit("/", 1)[1])


def company_form(**extra):
    return {"short_name": "ADEN KİMYA", "legal_name": "Aden", "bank_name_USD": "DENİZBANK",
            "bank_iban_USD": ADEN_USD, **extra}


def png():
    buffer = io.BytesIO()
    Image.new("RGBA", (300, 144), (200, 0, 0, 128)).save(buffer, "PNG")
    return buffer.getvalue()


def test_old_invoices_become_heni():
    engine = create_engine("sqlite://", poolclass=StaticPool)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE proforma_invoices (id INTEGER PRIMARY KEY, pi_number VARCHAR)"))
        conn.execute(text("INSERT INTO proforma_invoices (pi_number) VALUES ('PI-2026-001')"))
    company_service.create_company_schema(engine)
    company_service.create_company_schema(engine)  # ikinci açılışta hata vermemeli
    with engine.connect() as conn:
        assert conn.execute(text("SELECT company_code FROM proforma_invoices")).scalar() == "heni"


def test_seed_moves_heni_images_and_keeps_edits(env):
    _, db = env
    heni = company_service.get_company(db, "heni")
    assert (heni.logo_url, heni.signature_url) == ("/static/logo.png", "/static/imza.png")
    assert company_service.get_company(db, "aden").logo_url is None
    heni.phone = "1"
    db.commit()
    company_service.create_default_companies(db)
    assert company_service.get_company(db, "heni").phone == "1"


def test_company_required(env):
    client, db = env
    response = client.post("/esk/proformalar/yeni", data={"desc_1": "x"})
    assert response.headers["location"].endswith("error=company")
    assert db.query(ProformaInvoice).count() == 0


def test_numbers_and_banks_are_separate(env):
    client, db = env
    ids = [create(client, code) for code in ("heni", "aden", "heni", "aden")]
    invoices = [db.get(ProformaInvoice, i) for i in ids]
    assert [i.pi_number for i in invoices] == [
        f"PI-{YEAR}-001", f"PI-ADEN-{YEAR}-001", f"PI-{YEAR}-002", f"PI-ADEN-{YEAR}-002"]
    assert [i.bank_iban for i in invoices] == [HENI_USD, ADEN_USD, HENI_USD, ADEN_USD]
    # Aden'in GBP hesabı yok: başka hesap gelmemeli
    assert db.get(ProformaInvoice, create(client, "aden", currency="GBP")).bank_iban == ""


def test_revision_keeps_company(env):
    client, db = env
    invoice_id = create(client, "aden")
    data = client.post(f"/esk/proformalar/{invoice_id}/revize").json()
    revision = db.get(ProformaInvoice, data["new_id"])
    assert (revision.company_code, revision.pi_number) == ("aden", f"PI-ADEN-{YEAR}-002")


def test_company_change_only_in_draft(env):
    client, db = env
    invoice_id = create(client, "heni")
    data = {"company_code": "aden", "pi_number": f"PI-ADEN-{YEAR}-001", "currency": "USD"}
    client.post(f"/esk/proformalar/{invoice_id}/duzenle", data=data)
    invoice = db.get(ProformaInvoice, invoice_id)
    assert (invoice.company_code, invoice.bank_iban) == ("aden", ADEN_USD)
    invoice.status = "sent"
    db.commit()
    client.post(f"/esk/proformalar/{invoice_id}/duzenle", data={**data, "company_code": "heni"})
    db.refresh(invoice)
    assert invoice.company_code == "aden"


def test_send_blocks_bad_bank_and_uses_company(env, monkeypatch):
    client, db = env
    sent = []

    class FakeSmtp:
        def __init__(self, *args, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def ehlo(self): pass
        def starttls(self): pass
        def login(self, *args): pass
        def sendmail(self, sender, to, message): sent.append(message)

    monkeypatch.setattr(proforma_service.smtplib, "SMTP", FakeSmtp)
    settings = db.query(SiteSettings).first()
    settings.smtp_host, settings.smtp_user, settings.smtp_password = "smtp.test", "crm@test.local", "x"
    db.commit()

    def send(invoice_id):
        return client.post(f"/esk/proformalar/{invoice_id}/gonder")

    assert "SWIFT" in send(create(client, "aden")).json()["error"]
    assert "IBAN boş" in send(create(client, "aden", currency="GBP")).json()["error"]
    wrong = create(client, "aden", bank_iban=HENI_USD, bank_swift="TRHBTR2A")
    assert "HENI" in send(wrong).json()["error"]
    assert not sent

    assert send(create(client, "aden", currency="TRY")).json()["ok"]
    assert b"Reply-To: info@adenkimya.com.tr" in sent[-1]
    assert send(create(client, "heni")).json()["ok"]
    assert b"Reply-To" not in sent[-1]


def test_pdf_html_has_no_other_company(env):
    client, db = env
    invoice = db.get(ProformaInvoice, create(client, "aden"))
    company = company_service.get_company(db, "aden")
    company.legal_name = "Aden & <b>Co</b>"
    html = proforma_service._render_pdf_html(invoice, company)
    assert "heni" not in html.lower().split("</style>")[1]
    assert "Aden &amp; &lt;b&gt;Co" in html
    detail = client.get(f"/esk/proformalar/{invoice.id}").text.split('class="pi-wrapper"')[1].split("<style>")[0]
    assert "heni" not in detail.lower()


def test_company_form_saves_and_validates(env):
    client, db = env
    url = "/esk/proformalar/firmalar/aden"
    response = client.post(url, data=company_form(bank_swift_USD="DENITRIXXX"))
    assert response.status_code == 400 and "SWIFT" in response.text
    assert client.post(url, data=company_form(bank_iban_USD=ADEN_USD[:-1] + "3")).status_code == 400
    bad = client.post(url, data=company_form(), files={"logo": ("a.png", b"<svg/>", "image/png")})
    assert bad.status_code == 400

    files = {"logo": ("a.png", png(), "image/png"), "signature": ("b.png", png(), "image/png")}
    assert client.post(url, data=company_form(), files=files).status_code == 303
    db.expire_all()
    aden = company_service.get_company(db, "aden")
    assert aden.logo_url and aden.signature_url and aden.logo_url != aden.signature_url
    client.post(url, data=company_form(remove_logo="1"))
    db.expire_all()
    aden = company_service.get_company(db, "aden")
    assert aden.logo_url is None and aden.signature_url


def test_company_page_needs_settings_permission(env):
    client, db = env
    db.add(User(email="p@test.local", password="x", permissions='["proformalar"]'))
    db.commit()
    client.cookies.clear()
    client.cookies.set("token", create_token({"sub": "p@test.local"}))
    assert client.get("/esk/proformalar").status_code == 200
    assert client.get("/esk/proformalar/firmalar").headers["location"] == "/esk/dashboard"
    assert client.post("/esk/proformalar/firmalar/aden", data=company_form()).headers["location"] == "/esk/dashboard"


def test_pages_render(env):
    client, _ = env
    invoice_id = create(client, "aden")
    for path in ("", "/yeni", "/firmalar", "?firma=aden", f"/{invoice_id}", f"/{invoice_id}/duzenle"):
        assert client.get("/esk/proformalar" + path).status_code == 200
    assert "PI-ADEN" not in client.get("/esk/proformalar?firma=heni").text


def test_logo_margin_is_trimmed(tmp_path, monkeypatch):
    # Çevresi boş 400x300 tuvalde 200x80 logo: yalnızca dolu alan ölçülmeli
    canvas = Image.new("RGBA", (400, 300), (0, 0, 0, 0))
    canvas.paste((20, 30, 120, 255), (100, 100, 300, 180))
    canvas.save(tmp_path / "logo.png")
    monkeypatch.setattr(proforma_service, "_PROJECT_ROOT", str(tmp_path))
    data_url, size = proforma_service._get_trimmed_logo("/logo.png")
    assert size == (200, 80) and data_url.startswith("data:image/png")
    assert proforma_service._fit_size(size, 250, 105) == (250, 100)
    assert proforma_service._get_trimmed_logo("") == ("", None)
