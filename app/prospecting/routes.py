"""Müşteri Bulma modülünün admin route'ları (/esk/musteri-bulma/...)."""
import re
from typing import Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from ..database import get_db
from ..routes_admin import admin_required
from . import defaults
from .countries import get_country_choices, get_country_name, normalize_country
from .deps import check_access, check_same_origin, get_user_email
from .models import (
    COMPANY_TYPE_LABELS, COUNTRY_RULE_LABELS, STATUS_LABELS, CountryRule, Prospect, utcnow,
)
from .services import crypto
from .services.settings_service import (
    check_signature_complete, get_score_weights, get_settings, set_country_rule,
)

router = APIRouter(prefix="/esk/musteri-bulma")
templates = Jinja2Templates(directory="templates")
templates.env.globals.update(
    pb_status_labels=STATUS_LABELS,
    pb_company_type_labels=COMPANY_TYPE_LABELS,
    pb_country_rule_labels=COUNTRY_RULE_LABELS,
)
templates.env.filters["country_name"] = get_country_name

BASE = "/esk/musteri-bulma"

# Ayarlar ekranı sonuç mesajları (?ok= / ?hata= kodları)
_OK_MESSAGES = {
    "kart": "Bilgi kartı kaydedildi.",
    "mail": "Mail hesabı kaydedildi.",
    "imza": "İmza ve çıkış cümleleri kaydedildi.",
    "ulke": "Ülke kuralı kaydedildi.",
    "ulke_sil": "Ülke kuralı kaldırıldı; ülke artık varsayılan 'uyarı' kuralında.",
    "puan": "Puan ağırlıkları kaydedildi.",
    "limit": "Limitler ve test modu kaydedildi.",
}
_ERROR_MESSAGES = {
    "origin": "İstek doğrulanamadı; sayfayı yenileyip tekrar deneyin.",
    "anahtar": "MAIL_ENCRYPTION_KEY tanımlı olmadığı için şifre kaydedilemedi.",
    "port": "Port numarası 1–65535 arasında olmalı.",
    "eposta": "Geçerli bir e-posta adresi girin.",
    "ulke": "Ülke tanınmadı.",
    "kural": "Geçersiz ülke kuralı.",
    "sayi": "Sayısal alanlar geçerli aralıkta olmalı.",
    "test_adres": "Test modu açıkken test adresi zorunlu.",
}

_SETTINGS_TABS = [
    ("kart", "Bilgi kartı"),
    ("mail", "Mail hesabı"),
    ("imza", "İmza"),
    ("ulke", "Ülke kuralları"),
    ("puan", "Puan ağırlıkları"),
    ("limit", "Limitler ve test modu"),
]

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _redirect_settings(tab: str, ok: Optional[str] = None, error: Optional[str] = None) -> RedirectResponse:
    # Ayarlar ekranına sekme + mesaj koduyla dön
    query = f"?sekme={tab}"
    if ok:
        query += f"&ok={ok}"
    if error:
        query += f"&hata={error}"
    return RedirectResponse(f"{BASE}/ayarlar{query}", status_code=303)


def _parse_int(value, minimum: int, maximum: int) -> Optional[int]:
    # Form değerini aralık kontrolüyle tamsayıya çevir; geçersizse None
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if minimum <= number <= maximum else None


# ── Firma listesi ─────────────────────────────────────────────────────────────

@router.get("", response_class=HTMLResponse)
def show_prospect_list(request: Request, db: Session = Depends(get_db), admin=Depends(admin_required)):
    # Firma listesi (Adım 2'de filtreler, yükleme ve elle ekleme gelecek)
    redirect = check_access(admin)
    if redirect:
        return redirect
    prospects = (db.query(Prospect)
                 .order_by(Prospect.is_competitor.asc(), Prospect.score.desc().nullslast(),
                           Prospect.created_at.desc())
                 .limit(500).all())
    return templates.TemplateResponse(request, "prospecting/list.html", {
        "current_user": admin,
        "prospects": prospects,
    })


# ── Ayarlar ───────────────────────────────────────────────────────────────────

@router.get("/ayarlar", response_class=HTMLResponse)
def show_settings(request: Request, db: Session = Depends(get_db), admin=Depends(admin_required)):
    # Ayarlar ekranı: bilgi kartı, mail hesabı, imza, ülke kuralları, ağırlıklar, limitler
    redirect = check_access(admin)
    if redirect:
        return redirect
    settings = get_settings(db)
    tab = request.query_params.get("sekme", "kart")
    if tab not in dict(_SETTINGS_TABS):
        tab = "kart"
    rules = db.query(CountryRule).order_by(CountryRule.country).all()
    optout_lines = dict(defaults.DEFAULT_OPTOUT_LINES)
    optout_lines.update(settings.optout_lines or {})
    return templates.TemplateResponse(request, "prospecting/settings.html", {
        "current_user": admin,
        "settings": settings,
        "tab": tab,
        "tabs": _SETTINGS_TABS,
        "ok_message": _OK_MESSAGES.get(request.query_params.get("ok", "")),
        "error_message": _ERROR_MESSAGES.get(request.query_params.get("hata", "")),
        "has_encryption_key": crypto.check_encryption_key(),
        "has_password": bool(settings.mail_password_encrypted),
        "signature_complete": check_signature_complete(settings.signature),
        "optout_lines": optout_lines,
        "weights": get_score_weights(settings),
        "weight_labels": defaults.SCORE_WEIGHT_LABELS,
        "rules": rules,
        "country_choices": get_country_choices(),
    })


@router.post("/ayarlar/bilgi-karti")
async def save_company_card(request: Request, db: Session = Depends(get_db), admin=Depends(admin_required)):
    # Bilgi kartı alanlarını ve yasak iddiaları kaydet
    redirect = check_access(admin)
    if redirect:
        return redirect
    if not check_same_origin(request):
        return _redirect_settings("kart", error="origin")
    form = await request.form()
    settings = get_settings(db)
    fixed_keys = {item["key"] for item in defaults.DEFAULT_COMPANY_CARD}
    card = []
    for item in settings.company_card or []:
        key = item["key"]
        label = (form.get(f"label__{key}") or item.get("label") or "").strip()
        value = (form.get(f"value__{key}") or "").strip()
        # Sabit alanlar boş olsa da listede kalır (boş = taslağa girmez); eklenen alan boşsa silinir
        if key in fixed_keys or label or value:
            card.append({"key": key, "label": label or key, "value": value})
    new_label = (form.get("new_label") or "").strip()
    new_value = (form.get("new_value") or "").strip()
    if new_label and new_value:
        existing = {item["key"] for item in card}
        index = 1
        while f"ozel_{index}" in existing:
            index += 1
        card.append({"key": f"ozel_{index}", "label": new_label, "value": new_value})
    settings.company_card = card
    settings.forbidden_claims = (form.get("forbidden_claims") or "").strip()
    settings.updated_by = get_user_email(admin)
    settings.updated_at = utcnow()
    db.commit()
    return _redirect_settings("kart", ok="kart")


@router.post("/ayarlar/mail-hesabi")
async def save_mail_account(request: Request, db: Session = Depends(get_db), admin=Depends(admin_required)):
    # Mail hesabını kaydet; şifre boş bırakılırsa mevcut şifre korunur, asla geri gösterilmez
    redirect = check_access(admin)
    if redirect:
        return redirect
    if not check_same_origin(request):
        return _redirect_settings("mail", error="origin")
    form = await request.form()
    settings = get_settings(db)

    address = (form.get("mail_address") or "").strip()
    if address and not _EMAIL_RE.match(address):
        return _redirect_settings("mail", error="eposta")
    smtp_port = _parse_int(form.get("smtp_port"), 1, 65535)
    imap_port = _parse_int(form.get("imap_port"), 1, 65535)
    if smtp_port is None or imap_port is None:
        return _redirect_settings("mail", error="port")

    password = form.get("mail_password") or ""
    if password:
        if not crypto.check_encryption_key():
            return _redirect_settings("mail", error="anahtar")
        settings.mail_password_encrypted = crypto.encrypt_secret(password)
    if form.get("clear_password") == "1":
        settings.mail_password_encrypted = None

    new_imap_host = (form.get("imap_host") or "").strip() or None
    if new_imap_host != settings.imap_host or (form.get("mail_user") or "").strip() != settings.mail_user:
        # Sunucu veya kullanıcı değiştiyse Gönderilmiş klasörü yeniden bulunmalı
        settings.sent_folder = None

    settings.mail_from_name = (form.get("mail_from_name") or "").strip() or None
    settings.mail_address = address or None
    settings.mail_user = (form.get("mail_user") or "").strip() or None
    settings.smtp_host = (form.get("smtp_host") or "").strip() or None
    settings.smtp_port = smtp_port
    settings.imap_host = new_imap_host
    settings.imap_port = imap_port
    settings.updated_by = get_user_email(admin)
    settings.updated_at = utcnow()
    db.commit()
    return _redirect_settings("mail", ok="mail")


@router.post("/ayarlar/imza")
async def save_signature(request: Request, db: Session = Depends(get_db), admin=Depends(admin_required)):
    # İmzayı ve dil bazlı çıkış cümlelerini kaydet
    redirect = check_access(admin)
    if redirect:
        return redirect
    if not check_same_origin(request):
        return _redirect_settings("imza", error="origin")
    form = await request.form()
    settings = get_settings(db)
    settings.signature = (form.get("signature") or "").strip()
    lines = {}
    for language in defaults.DEFAULT_OPTOUT_LINES:
        value = (form.get(f"optout__{language}") or "").strip()
        lines[language] = value or defaults.DEFAULT_OPTOUT_LINES[language]
    settings.optout_lines = lines
    settings.updated_by = get_user_email(admin)
    settings.updated_at = utcnow()
    db.commit()
    return _redirect_settings("imza", ok="imza")


@router.post("/ayarlar/ulke-kurallari")
async def save_country_rule(request: Request, db: Session = Depends(get_db), admin=Depends(admin_required)):
    # Tek ülke için kural ekle/güncelle
    redirect = check_access(admin)
    if redirect:
        return redirect
    if not check_same_origin(request):
        return _redirect_settings("ulke", error="origin")
    form = await request.form()
    country = normalize_country(form.get("country"))
    if not country:
        return _redirect_settings("ulke", error="ulke")
    rule = form.get("rule") or ""
    if rule not in COUNTRY_RULE_LABELS:
        return _redirect_settings("ulke", error="kural")
    set_country_rule(db, country, rule, (form.get("note") or "").strip(), get_user_email(admin))
    db.commit()
    return _redirect_settings("ulke", ok="ulke")


@router.post("/ayarlar/ulke-kurallari/sil")
async def delete_country_rule(request: Request, db: Session = Depends(get_db), admin=Depends(admin_required)):
    # Ülke kuralını kaldır; ülke varsayılan 'uyarı'ya döner
    redirect = check_access(admin)
    if redirect:
        return redirect
    if not check_same_origin(request):
        return _redirect_settings("ulke", error="origin")
    form = await request.form()
    row = db.get(CountryRule, (form.get("country") or "").upper())
    if row:
        db.delete(row)
        db.commit()
    return _redirect_settings("ulke", ok="ulke_sil")


@router.post("/ayarlar/puan-agirliklari")
async def save_score_weights(request: Request, db: Session = Depends(get_db), admin=Depends(admin_required)):
    # Puan ağırlıklarını kaydet (her biri 0–100)
    redirect = check_access(admin)
    if redirect:
        return redirect
    if not check_same_origin(request):
        return _redirect_settings("puan", error="origin")
    form = await request.form()
    settings = get_settings(db)
    weights = {}
    for key in defaults.DEFAULT_SCORE_WEIGHTS:
        number = _parse_int(form.get(f"weight__{key}"), 0, 100)
        if number is None:
            return _redirect_settings("puan", error="sayi")
        weights[key] = number
    settings.score_weights = weights
    settings.updated_by = get_user_email(admin)
    settings.updated_at = utcnow()
    db.commit()
    return _redirect_settings("puan", ok="puan")


@router.post("/ayarlar/limitler")
async def save_limits(request: Request, db: Session = Depends(get_db), admin=Depends(admin_required)):
    # Günlük limit, tekrar yazma süresi ve test modunu kaydet
    redirect = check_access(admin)
    if redirect:
        return redirect
    if not check_same_origin(request):
        return _redirect_settings("limit", error="origin")
    form = await request.form()
    settings = get_settings(db)
    daily_limit = _parse_int(form.get("daily_limit"), 1, 200)
    cooldown_days = _parse_int(form.get("cooldown_days"), 0, 365)
    if daily_limit is None or cooldown_days is None:
        return _redirect_settings("limit", error="sayi")
    test_mode = form.get("test_mode") == "1"
    test_address = (form.get("test_address") or "").strip()
    if test_address and not _EMAIL_RE.match(test_address):
        return _redirect_settings("limit", error="eposta")
    if test_mode and not test_address:
        return _redirect_settings("limit", error="test_adres")
    settings.daily_limit = daily_limit
    settings.cooldown_days = cooldown_days
    settings.test_mode = test_mode
    settings.test_address = test_address or None
    settings.updated_by = get_user_email(admin)
    settings.updated_at = utcnow()
    db.commit()
    return _redirect_settings("limit", ok="limit")
