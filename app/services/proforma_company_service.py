# -*- coding: utf-8 -*-
"""
Proforma satıcı firmaları (Heni / Aden) — tablo hazırlığı, varsayılan kayıtlar,
banka/SWIFT kontrolleri ve logo/imza yükleme.
"""

import io
import json
import os
import re
import uuid

from PIL import Image
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import BANK_ACCOUNTS
from ..models import ProformaCompany, ProformaInvoice, SiteSettings

DEFAULT_COMPANY_CODE = "heni"
PROFORMA_CURRENCIES = ("USD", "EUR", "GBP", "TRY")

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
UPLOAD_DIR = os.path.join(_PROJECT_ROOT, "static", "upload", "images")
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_SIDE = 1200

# İlk kurulum değerleri; kayıt oluştuktan sonra "Firma Bilgileri" ekranı geçerlidir.
# Aden'in SWIFT kodu bilinçli olarak boş: iletilen kod 10 karakterdi (geçerli SWIFT 8 veya 11).
_DEFAULT_COMPANIES = (
    {
        "code": "heni",
        "short_name": "HENI KOZMETIK",
        "legal_name": "Heni Kozmetik Kimya Sanayi Ticaret Ltd. Şti.",
        "account_name": "HENI KOZMETIK KIMYA SAN.TIC.LTD.STI.",
        "address": "Eskişehir, Türkiye",
        "city_line": "Eskişehir / Türkiye",
        "tax_office": "ESKISEHIR",
        "tax_number": "4611031395",
        "phone": "+902129092626",
        "mobile": "+905050383561",
        "email": "export@heni.com.tr",
        "website": "www.heni.com.tr",
        "reply_to_email": None,
        "pi_prefix": "PI",
        "banks": BANK_ACCOUNTS,
    },
    {
        "code": "aden",
        "short_name": "ADEN KİMYA",
        "legal_name": "ADEN KOZMETİK KİMYA SANAYİ VE TİCARET ANONİM ŞİRKETİ",
        "account_name": "ADEN KOZMETİK KİMYA SANAYİ VE TİCARET ANONİM ŞİRKETİ",
        "address": "75. Yıl OSB Mh. 2006 Cd. No:36, Odunpazarı / Eskişehir / Türkiye",
        "city_line": "Eskişehir / Türkiye",
        "tax_office": "Eskişehir Defterdarlığı",
        "tax_number": "0071133913",
        "phone": "+90 222 228 2167",
        "mobile": None,
        "email": "info@adenkimya.com.tr",
        "website": "www.adenkimya.com.tr",
        "reply_to_email": "info@adenkimya.com.tr",
        "pi_prefix": "PI-ADEN",
        "banks": {
            "TRY": {"name": "DENİZBANK", "iban": "TR200013400002267791400001", "swift": ""},
            "USD": {"name": "DENİZBANK", "iban": "TR900013400002267791400002", "swift": ""},
            "EUR": {"name": "DENİZBANK", "iban": "TR090013400002267791400005", "swift": ""},
        },
    },
)


# ── Tablo hazırlığı ──────────────────────────────────────────────────

def create_company_schema(engine) -> None:
    """proforma_companies tablosunu ve proforma_invoices.company_code kolonunu ekler (yoksa)."""
    ProformaCompany.__table__.create(bind=engine, checkfirst=True)
    if _has_company_code(engine):
        return
    try:
        with engine.begin() as conn:
            # Mevcut proformaların tamamı Heni adına kesilmişti
            conn.execute(text(
                "ALTER TABLE proforma_invoices ADD COLUMN company_code VARCHAR(20) DEFAULT 'heni' NOT NULL"
            ))
    except Exception:
        # Aynı anda açılan başka bir süreç kolonu eklemiş olabilir; eklenmediyse hatayı gizleme
        if not _has_company_code(engine):
            raise


def _has_company_code(engine) -> bool:
    columns = inspect(engine).get_columns("proforma_invoices")
    return any(column["name"] == "company_code" for column in columns)


def create_default_companies(db: Session) -> None:
    """Eksik firma kayıtlarını oluşturur; var olan kayıtlara dokunmaz."""
    existing = {code for (code,) in db.query(ProformaCompany.code).all()}
    settings = db.query(SiteSettings).first()
    for defaults in _DEFAULT_COMPANIES:
        if defaults["code"] in existing:
            continue
        values = {key: value for key, value in defaults.items() if key != "banks"}
        company = ProformaCompany(**values, bank_accounts=json.dumps(defaults["banks"], ensure_ascii=False))
        if company.code == DEFAULT_COMPANY_CODE and settings:
            # Bugüne kadar Ayarlar'dan gelen logo ve imzayı taşı
            company.logo_url = settings.logo_url
            company.signature_url = settings.seller_signature_url
        db.add(company)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()  # Başka bir süreç aynı kaydı eklemiş


# ── Okuma ────────────────────────────────────────────────────────────

def get_companies(db: Session) -> list:
    """Firmaları sabit sırayla (Heni, Aden) döner."""
    return db.query(ProformaCompany).order_by(ProformaCompany.id).all()


def get_company(db: Session, code: str):
    return db.query(ProformaCompany).filter(ProformaCompany.code == code).first()


# ── Kontroller ───────────────────────────────────────────────────────

def normalize_code(value) -> str:
    """IBAN/SWIFT içindeki boşlukları atar ve büyük harfe çevirir."""
    return re.sub(r"\s+", "", value or "").upper()


def is_valid_iban(value) -> bool:
    iban = normalize_code(value)
    if not re.fullmatch(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}", iban):
        return False
    if iban.startswith("TR") and len(iban) != 26:
        return False
    digits = "".join(str(int(char, 36)) for char in iban[4:] + iban[:4])
    return int(digits) % 97 == 1


def is_valid_swift(value) -> bool:
    """SWIFT/BIC 8 veya 11 karakterdir."""
    return bool(re.fullmatch(r"[A-Z]{6}[A-Z0-9]{2}([A-Z0-9]{3})?", normalize_code(value)))


def get_send_problems(invoice: ProformaInvoice, companies: list) -> list:
    """Proformanın müşteriye gönderilmesini engelleyen banka bilgisi sorunlarını döner."""
    problems = []
    iban = normalize_code(invoice.bank_iban)
    if not iban:
        problems.append("IBAN boş.")
    elif not is_valid_iban(iban):
        problems.append("IBAN geçersiz; rakamları kontrol edin.")
    for company in companies:
        other_ibans = {normalize_code(bank.get("iban")) for bank in company.get_bank_accounts().values()}
        if iban and company.code != invoice.company_code and iban in other_ibans:
            problems.append(f"IBAN bu firmaya değil, {company.short_name} firmasına ait.")
    if invoice.currency != "TRY":
        if not normalize_code(invoice.bank_swift):
            problems.append("SWIFT kodu boş; döviz ödemesi için gereklidir.")
        elif not is_valid_swift(invoice.bank_swift):
            problems.append("SWIFT kodu geçersiz; 8 veya 11 karakter olmalıdır.")
    return problems


# ── Firma formu ──────────────────────────────────────────────────────

def update_company_from_form(company: ProformaCompany, form) -> list:
    """Form değerlerini firmaya uygular; hata mesajlarını liste olarak döner."""
    errors = []
    fields = ("short_name", "legal_name", "account_name", "address", "city_line", "tax_office",
              "tax_number", "phone", "mobile", "email", "website", "reply_to_email")
    for field in fields:
        value = (form.get(field) or "").strip()
        # Satır sonu mail başlığına sızmasın
        setattr(company, field, re.sub(r"[\r\n]+", " ", value) or None)
    if not company.short_name or not company.legal_name:
        errors.append("Kısa ad ve resmi unvan zorunludur.")
    for address in (company.email, company.reply_to_email):
        if address and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", address):
            errors.append(f"E-posta adresi geçersiz: {address}")

    banks = {}
    for currency in PROFORMA_CURRENCIES:
        bank = {
            "name": (form.get(f"bank_name_{currency}") or "").strip(),
            "iban": normalize_code(form.get(f"bank_iban_{currency}")),
            "swift": normalize_code(form.get(f"bank_swift_{currency}")),
        }
        if bank["iban"] and not is_valid_iban(bank["iban"]):
            errors.append(f"{currency} IBAN geçersiz; rakamları kontrol edin.")
        if bank["swift"] and not is_valid_swift(bank["swift"]):
            errors.append(f"{currency} SWIFT kodu 8 veya 11 karakter olmalıdır.")
        if any(bank.values()):
            banks[currency] = bank
    company.bank_accounts = json.dumps(banks, ensure_ascii=False)
    return errors


def save_company_image(data: bytes, company_code: str, kind: str) -> str:
    """
    Logo/imza görselini doğrular, PNG olarak kaydeder ve URL'sini döner.
    Dosya adı tahmin edilemez olmalı: static klasörü herkese açıktır.
    """
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("Görsel en fazla 5 MB olabilir.")
    try:
        image = Image.open(io.BytesIO(data), formats=("PNG", "JPEG"))
        image.load()
    except Exception as exc:
        raise ValueError("Görsel okunamadı. PNG veya JPG yükleyin.") from exc
    image = image.convert("RGBA")
    image.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    file_name = f"proforma_{company_code}_{kind}_{uuid.uuid4().hex}.png"
    image.save(os.path.join(UPLOAD_DIR, file_name), "PNG", optimize=True)
    return f"/static/upload/images/{file_name}"
