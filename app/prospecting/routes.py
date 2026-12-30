"""Müşteri Bulma modülünün admin route'ları (/esk/musteri-bulma/...)."""
import re
from datetime import date
from typing import Optional
from urllib.parse import urlencode

from fastapi import APIRouter, BackgroundTasks, Depends, File, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..database import get_db
from ..routes_admin import admin_required
from . import defaults
from .countries import get_country_choices, get_country_name, normalize_country
from .deps import check_access, check_same_origin, get_user_email
from .models import (
    COMPANY_TYPE_LABELS, COUNTRY_RULE_LABELS, STATUS_LABELS, ConsentRecord, CountryRule, EmailDraft, ImportBatch,
    OutgoingEmail, Prospect, ProspectContact, ProspectJob, ProspectStatus, SendStatus, utcnow,
)
from .services import ai_client, conversion, crypto, discovery, donotcontact, draft_job, info_finder, score_job, sending
from .services.drafting import (
    ASK_LABELS, LANGUAGE_LABELS, MAX_BODY_CHARS, MAX_INSTRUCTION_CHARS, MAX_SUBJECT_CHARS, OFFER_LABELS,
    ORIGIN_LABELS, compose_full_body, copy_draft_fields, count_words, get_card_facts, get_latest_draft,
    get_primary_contact, get_usable_findings, review_draft, save_draft_version, suggest_language,
)
from .services.scoring import FINDING_LABELS, recompute_all_scores
from .services.emails import CATEGORY_LABELS, CATEGORY_PRIORITY, MANUAL_CATEGORIES, check_plausible, normalize_email
from .services.jobs import create_job, describe_job, get_active_job, get_latest_job, run_job
from .services.dedupe import CrmIndex, extract_domain, find_duplicate, normalize_company_name, normalize_website
from .services.importer import (
    IMPORT_FIELDS, MAX_FILE_BYTES, ImportFileError, clean_mapping, commit_import, create_prospect,
    get_missing_required, guess_mapping, parse_upload, validate_rows,
)
from .services.search import get_serpapi_key
from .services.listing import (
    ListFilters, build_export_xlsx, count_due_reminders, format_local_datetime, get_country_options, get_local_today,
    get_primary_email, query_prospects,
)
from .services.settings_service import (
    add_event, check_signature_complete, get_country_rule, get_optout_line, get_score_weights, get_settings,
    set_country_rule,
)

router = APIRouter(prefix="/esk/musteri-bulma")
templates = Jinja2Templates(directory="templates")
templates.env.globals.update(
    pb_status_labels=STATUS_LABELS,
    pb_company_type_labels=COMPANY_TYPE_LABELS,
    pb_country_rule_labels=COUNTRY_RULE_LABELS,
)
templates.env.globals["pb_contact_category_labels"] = CATEGORY_LABELS
templates.env.filters["country_name"] = get_country_name
templates.env.filters["pb_local"] = format_local_datetime

BASE = "/esk/musteri-bulma"

# Ayarlar ekranı sonuç mesajları (?ok= / ?hata= kodları)
_OK_MESSAGES = {
    "kart": "Bilgi kartı kaydedildi.",
    "mail": "Mail hesabı kaydedildi.",
    "imza": "İmza ve çıkış cümleleri kaydedildi.",
    "ulke": "Ülke kuralı kaydedildi.",
    "ulke_sil": "Ülke kuralı kaldırıldı; ülke artık varsayılan 'uyarı' kuralında.",
    "puan": "Puan ağırlıkları kaydedildi; puanlanmış firmalar yeniden hesaplandı.",
    "limit": "Limitler ve test modu kaydedildi.",
    "dnc": "Adres \"bir daha yazma\" listesine eklendi (yalnızca hash'i saklandı).",
    "dnc_var": "Adres zaten \"bir daha yazma\" listesinde.",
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

CONSENT_KIND_LABELS = {"izin": "İzin alındı", "mevcut_iliski": "Mevcut iş ilişkisi"}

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
    # Filtreli firma listesi + "bugün hatırlatılacaklar" görünümü
    redirect = check_access(admin)
    if redirect:
        return redirect
    filters = ListFilters.from_query(request.query_params)
    prospects = query_prospects(db, filters)
    return templates.TemplateResponse(request, "prospecting/list.html", {
        "current_user": admin,
        "prospects": prospects,
        "filters": filters,
        "export_query": urlencode(filters.to_query()),
        "due_count": count_due_reminders(db),
        "country_options": get_country_options(db),
        "today": get_local_today(),
        "get_primary_email": get_primary_email,
    })


@router.get("/disa-aktar")
def export_prospects(request: Request, db: Session = Depends(get_db), admin=Depends(admin_required)):
    # Listeyi mevcut filtrelerle Excel'e aktar
    redirect = check_access(admin)
    if redirect:
        return redirect
    filters = ListFilters.from_query(request.query_params)
    content = build_export_xlsx(db, query_prospects(db, filters, limit=10000))
    filename = f"musteri-bulma-{get_local_today().isoformat()}.xlsx"
    return Response(content, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


# ── Elle firma ekleme ─────────────────────────────────────────────────────────

def _read_prospect_form(form) -> dict:
    # Firma formunu oku ve doğrula; {"values": ..., "errors": [...], "country": kod, "domain": ...}
    values = {key: (form.get(key) or "").strip() for key in ("name", "country", "website", "phone", "city", "address", "note")}
    errors = []
    if not values["name"]:
        errors.append("Firma adı zorunlu.")
    elif len(values["name"]) > 300:
        errors.append("Firma adı 300 karakterden uzun olamaz.")
    country = normalize_country(values["country"])
    if not country:
        errors.append("Ülke seçin.")
    domain = None
    if values["website"]:
        domain = extract_domain(values["website"])
        if not domain:
            errors.append("Web sitesi geçersiz veya firma sitesi değil (sosyal medya, pazar yeri vb.).")
    return {"values": values, "errors": errors, "country": country, "domain": domain}


@router.get("/firma/yeni", response_class=HTMLResponse)
def show_new_prospect_form(request: Request, admin=Depends(admin_required)):
    # Elle tek firma ekleme formu
    redirect = check_access(admin)
    if redirect:
        return redirect
    return templates.TemplateResponse(request, "prospecting/new.html", {
        "current_user": admin, "values": {}, "errors": [], "country_choices": get_country_choices(),
    })


@router.post("/firma/yeni", response_class=HTMLResponse)
async def create_prospect_manually(request: Request, db: Session = Depends(get_db), admin=Depends(admin_required)):
    # Elle firma ekle; mükerrerse yeni kayıt açmadan mevcut kartı göster
    redirect = check_access(admin)
    if redirect:
        return redirect
    form = await request.form()
    parsed = _read_prospect_form(form)
    if not check_same_origin(request):
        parsed["errors"].append(_ERROR_MESSAGES["origin"])
    if parsed["errors"]:
        return templates.TemplateResponse(request, "prospecting/new.html", {
            "current_user": admin, "values": parsed["values"], "errors": parsed["errors"],
            "country_choices": get_country_choices(),
        }, status_code=400)
    values = parsed["values"]
    duplicate = find_duplicate(db, parsed["domain"], normalize_company_name(values["name"]), parsed["country"])
    if duplicate:
        return RedirectResponse(f"{BASE}/firma/{duplicate.id}?mukerrer=1", status_code=303)
    crm_matches = CrmIndex(db).find(parsed["domain"], normalize_company_name(values["name"]))
    prospect = create_prospect(
        db, name=values["name"], country=parsed["country"], website=values["website"], city=values["city"],
        address=values["address"], note=values["note"], source="elle", user_email=get_user_email(admin),
        origin_text="elle", crm_matches=crm_matches,
    )
    prospect.phone = values["phone"][:100] or None
    db.commit()
    return RedirectResponse(f"{BASE}/firma/{prospect.id}", status_code=303)


# ── Firma kartı ───────────────────────────────────────────────────────────────

_CARD_MESSAGES = {
    "mukerrer": ("warn", "Bu firma zaten kayıtlı; yeni kayıt açılmadı."),
    "kaydedildi": ("ok", "Firma bilgileri kaydedildi."),
    "durum": ("ok", "Durum ve hatırlatma kaydedildi."),
    "not": ("ok", "Not eklendi."),
    "bilgi": ("ok", "Bilgi bulma başladı; ilerleme aşağıda görünür."),
    "suruyor": ("warn", "Bu firma için bilgi bulma zaten sürüyor."),
    "site": ("ok", "Web sitesi seçildi; tarama başladı."),
    "adres": ("ok", "Adres eklendi."),
    "birincil": ("ok", "Birincil adres değiştirildi."),
    "kaldirildi": ("ok", "Adres listeden kaldırıldı."),
    "puanla": ("ok", "Puanlama başladı; ilerleme aşağıda görünür."),
    "puan_suruyor": ("warn", "Bu firma için puanlama zaten sürüyor."),
    "taslak": ("ok", "Taslak hazırlanıyor; ilerleme aşağıda görünür."),
    "taslak_suruyor": ("warn", "Bu firma için taslak hazırlama zaten sürüyor."),
    "duzenlendi": ("ok", "Elle düzenleme yeni sürüm olarak kaydedildi."),
    "degisiklik_yok": ("warn", "Taslakta değişiklik yok; yeni sürüm açılmadı."),
    "geri_alindi": ("ok", "Seçilen sürüm en son sürüm olarak yeniden açıldı."),
    "gonderildi": ("ok", "Mail gönderildi. Gönderilmiş klasörüne kaydı arka planda ekleniyor."),
    "test_gonderildi": ("ok", "Test maili test adresine gönderildi; firmaya mail gitmedi."),
    "belirsiz": ("warn", "Gönderim sonucu belirsiz: mail gitmiş olabilir. Otomatik tekrar gönderilmez; "
                         "Gönderilmiş klasörünü veya alıcıyı kontrol edip aşağıda işaretleyin."),
    "zaten": ("warn", "Bu sürüm zaten gönderildi veya gönderiliyor; ikinci mail gönderilmedi."),
    "imap_tekrar": ("ok", "Gönderilmiş klasörüne ekleme yeniden deneniyor (mail tekrar gönderilmez)."),
    "isaretlendi": ("ok", "Gönderim sonucu kaydedildi."),
    "izin": ("ok", "İzin / iş ilişkisi kaydı eklendi."),
    "izin_silindi": ("ok", "İzin kaydı silindi."),
    "kisi_silindi": ("ok", "Kişi silindi; adresin yalnızca hash'i \"bir daha yazma\" listesinde kaldı."),
    "kisi_silindi_crm": ("warn", "Kişi bu modülden silindi; adresin yalnızca hash'i \"bir daha yazma\" listesinde kaldı. "
                                 "Bağlı CRM müşteri kaydında bu adres hâlâ duruyor; gerekiyorsa Müşteriler ekranından "
                                 "elle silin."),
    "musteri_acildi": ("ok", "CRM'de müşteri kaydı açıldı ve firma \"Müşteri\" durumuna geçti."),
    "musteri_baglandi": ("ok", "Firma CRM'deki mevcut müşteriye bağlandı ve \"Müşteri\" durumuna geçti."),
    "musteri_zaten": ("warn", "Bu firma zaten bir CRM müşterisine bağlı; yeni kayıt açılmadı."),
    "musteri_kaldirildi": ("ok", "Müşteri bağlantısı kaldırıldı; CRM'deki müşteri kaydı silinmedi."),
}

_CARD_ERRORS = {
    "adres_gecersiz": "Geçerli bir mail adresi girin.",
    "adres_kullanissiz": "Bu adres kullanılamaz (örnek, no-reply veya dosya adı gibi görünüyor).",
    "mx_yok": "Bu adresin alan adında mail sunucusu (MX kaydı) yok; adres eklenmedi.",
    "adres_var": "Bu adres zaten listede.",
    "site_gecersiz": "Seçilen site geçersiz.",
    "site_var": "Firmanın web sitesi zaten kayıtlı; değiştirmek için bilgileri düzenleyin.",
    "sayfa_yok": "Puanlamak için önce \"Bilgileri bul\" ile siteyi tarayın.",
    "taslak_ayar": "Dil, teklif türü veya istek seçimi geçersiz.",
    "not_bos": "Yeniden yazdırmak için bir not yazın (ör. \"daha kısa\").",
    "taslak_bos": "Konu ve gövde boş olamaz.",
    "konu_uzun": f"Konu tek satır ve en fazla {MAX_SUBJECT_CHARS} karakter olmalı.",
    "govde_uzun": f"Gövde en fazla {MAX_BODY_CHARS} karakter olabilir.",
    "taslak_yok": "Taslak bulunamadı.",
    "smtp": "Mail gönderilemedi; sebebi aşağıda \"Gönderimler\" bölümünde. Mail gitmediği için onayla yeniden gönderebilirsiniz.",
    "gonderim_yok": "Gönderim kaydı bulunamadı.",
    "musteri_yok": "Seçilen müşteri kaydı bulunamadı.",
    "izin_gecersiz": "İzin kaydı için tür, geçerli bir tarih ve açıklama gerekli.",
    "adres_engelli": "Bu adres \"bir daha yazma\" listesinde; eklenmedi.",
}


def _get_prospect_or_none(db: Session, prospect_id: int) -> Optional[Prospect]:
    # Firma kartı için kaydı ilişkileriyle getir
    return db.get(Prospect, prospect_id)


def _build_card_context(db: Session, admin, prospect: Prospect, **extra) -> dict:
    # Firma kartı şablonunun ortak verileri
    crm_matches = []
    for event in prospect.events:
        if event.kind == "crm_benzer" and event.data:
            crm_matches.extend(event.data.get("matches", []))
    latest_job = get_latest_job(db, prospect.id, info_finder.JOB_KIND)
    active_job = latest_job if latest_job and latest_job.status in ("bekliyor", "calisiyor") else None
    score_job_latest = get_latest_job(db, prospect.id, score_job.JOB_KIND)
    active_score_job = (score_job_latest if score_job_latest and score_job_latest.status in ("bekliyor", "calisiyor")
                        else None)
    candidates = []
    if (latest_job and not prospect.website and latest_job.result
            and latest_job.result.get("needs_choice")):
        candidates = latest_job.result.get("candidates") or []
    context = {
        "current_user": admin,
        "prospect": prospect,
        "message": None,
        "error_message": None,
        "edit_errors": [],
        "events": sorted(prospect.events, key=lambda event: event.created_at, reverse=True),
        "crm_matches": crm_matches,
        "country_rule": get_country_rule(db, prospect.country),
        "country_choices": get_country_choices(),
        "today": get_local_today(),
        "find_job": latest_job,
        "active_job": active_job,
        "site_candidates": candidates,
        "pages": sorted(prospect.pages, key=lambda page: page.id),
        "manual_categories": MANUAL_CATEGORIES,
        "score_job": score_job_latest,
        "active_score_job": active_score_job,
        "findings": sorted(prospect.findings, key=lambda item: (not item.verified, item.key, item.id or 0)),
        "finding_labels": FINDING_LABELS,
        "ai_ready": ai_client.check_api_key(),
        "linked_customer": conversion.get_linked_customer(db, prospect),
        "customer_candidates": [] if prospect.customer_id else conversion.find_customer_candidates(db, prospect),
    }
    context.update(_build_draft_context(db, prospect))
    context.update(_build_send_context(db, prospect, context["draft"]))
    context.update(extra)
    return context


def _build_send_context(db: Session, prospect: Prospect, draft: Optional[EmailDraft]) -> dict:
    # Gönderim bölümü: son sürümün kontrol özeti, gönderim kayıtları, izin kayıtları
    settings = get_settings(db)
    check = sending.check_send(db, prospect, draft, settings) if draft else None
    return {
        "send_check": check,
        "draft_send": sending.get_draft_send(db, draft.id, bool(settings.test_mode)) if draft else None,
        "draft_test_send": (sending.get_draft_send(db, draft.id, True)
                            if draft and not settings.test_mode else None),
        "sent_emails": sorted(prospect.emails, key=lambda row: row.created_at, reverse=True),
        "send_status_labels": sending.SEND_STATUS_LABELS,
        "imap_status_labels": sending.IMAP_STATUS_LABELS,
        "consents": sorted(prospect.consents, key=lambda row: row.record_date, reverse=True),
        "consent_kind_labels": CONSENT_KIND_LABELS,
        "test_mode": bool(settings.test_mode),
    }


def _build_draft_context(db: Session, prospect: Prospect) -> dict:
    # Taslak kartı: son sürüm, gönderilecek hali, uyarılar, sürüm geçmişi, iş durumu
    settings = get_settings(db)
    latest_job = get_latest_job(db, prospect.id, draft_job.JOB_KIND)
    active = latest_job if latest_job and latest_job.status in ("bekliyor", "calisiyor") else None
    drafts = sorted(prospect.drafts, key=lambda draft: draft.version, reverse=True)
    draft = drafts[0] if drafts else None
    context = {
        "drafts": drafts,
        "draft": draft,
        "draft_job": latest_job,
        "active_draft_job": active,
        "language_labels": LANGUAGE_LABELS,
        "offer_labels": OFFER_LABELS,
        "ask_labels": ASK_LABELS,
        "origin_labels": ORIGIN_LABELS,
        "suggested_language": suggest_language(prospect.country),
        "draft_contact": get_primary_contact(prospect),
        "usable_findings_count": len(get_usable_findings(prospect)),
        "signature_ok": check_signature_complete(settings.signature),
        "max_instruction_chars": MAX_INSTRUCTION_CHARS,
        "max_subject_chars": MAX_SUBJECT_CHARS,
        "max_body_chars": MAX_BODY_CHARS,
        "draft_full_body": None,
        "draft_warnings": [],
        "draft_words": 0,
    }
    if draft:
        context["draft_full_body"] = compose_full_body(draft.body, settings.signature or "",
                                                       get_optout_line(settings, draft.language))
        context["draft_warnings"] = review_draft(draft.subject, draft.body, get_card_facts(settings),
                                                 get_usable_findings(prospect), settings.signature or "",
                                                 extra_allowed=prospect.name)
        context["draft_words"] = count_words(draft.body)
    return context


@router.get("/firma/{prospect_id}", response_class=HTMLResponse)
def show_prospect_card(prospect_id: int, request: Request, db: Session = Depends(get_db),
                       admin=Depends(admin_required)):
    # Firma kartı: solda bilgiler/puan/kanıtlar, sağda taslak ve gönderim, altta zaman çizelgesi
    redirect = check_access(admin)
    if redirect:
        return redirect
    prospect = _get_prospect_or_none(db, prospect_id)
    if not prospect:
        return RedirectResponse(BASE, status_code=302)
    message = None
    for key, (kind, text) in _CARD_MESSAGES.items():
        if request.query_params.get(key):
            message = (kind, text)
    error_code = request.query_params.get("hata", "")
    return templates.TemplateResponse(request, "prospecting/card.html", _build_card_context(
        db, admin, prospect, message=message,
        error_message=_CARD_ERRORS.get(error_code) or _ERROR_MESSAGES.get(error_code),
    ))


@router.post("/firma/{prospect_id}/duzenle", response_class=HTMLResponse)
async def update_prospect(prospect_id: int, request: Request, db: Session = Depends(get_db),
                          admin=Depends(admin_required)):
    # Firma bilgilerini düzenle; başka bir kayıtla çakışırsa kaydetme
    redirect = check_access(admin)
    if redirect:
        return redirect
    prospect = _get_prospect_or_none(db, prospect_id)
    if not prospect:
        return RedirectResponse(BASE, status_code=302)
    if not check_same_origin(request):
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=origin", status_code=303)
    form = await request.form()
    parsed = _read_prospect_form(form)
    values = parsed["values"]
    if not parsed["errors"]:
        duplicate = find_duplicate(db, parsed["domain"], normalize_company_name(values["name"]),
                                   parsed["country"], exclude_id=prospect.id)
        if duplicate:
            parsed["errors"].append(f"Bu bilgilerle başka bir kayıt var: {duplicate.name} (#{duplicate.id}).")
    if parsed["errors"]:
        return templates.TemplateResponse(request, "prospecting/card.html", _build_card_context(
            db, admin, prospect, edit_errors=parsed["errors"],
        ), status_code=400)

    changes = []
    new_values = {
        "name": values["name"], "country": parsed["country"], "website": normalize_website(values["website"]),
        "phone": values["phone"][:100] or None, "city": values["city"] or None, "address": values["address"] or None, "note": values["note"] or None,
    }
    labels = {"name": "ad", "country": "ülke", "website": "web", "phone": "telefon", "city": "şehir",
              "address": "adres", "note": "not"}
    for key, value in new_values.items():
        if getattr(prospect, key) != value:
            changes.append(labels[key])
            setattr(prospect, key, value)
    if changes:
        prospect.name_normalized = normalize_company_name(prospect.name)
        prospect.domain = parsed["domain"]
        add_event(db, prospect.id, "duzenlendi", "Bilgiler düzenlendi: " + ", ".join(changes),
                  get_user_email(admin))
        db.commit()
    return RedirectResponse(f"{BASE}/firma/{prospect_id}?kaydedildi=1", status_code=303)


@router.post("/firma/{prospect_id}/durum")
async def update_prospect_status(prospect_id: int, request: Request, db: Session = Depends(get_db),
                                 admin=Depends(admin_required)):
    # Durum ve hatırlatma tarihini elle güncelle
    redirect = check_access(admin)
    if redirect:
        return redirect
    prospect = _get_prospect_or_none(db, prospect_id)
    if not prospect:
        return RedirectResponse(BASE, status_code=302)
    if not check_same_origin(request):
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=origin", status_code=303)
    form = await request.form()
    status = form.get("status") or prospect.status
    if status not in STATUS_LABELS:
        status = prospect.status
    reminder_raw = (form.get("reminder_date") or "").strip()
    try:
        reminder = date.fromisoformat(reminder_raw) if reminder_raw else None
    except ValueError:
        reminder = prospect.reminder_date
    parts = []
    if status != prospect.status:
        parts.append(f"Durum: {STATUS_LABELS[prospect.status]} → {STATUS_LABELS[status]}")
        prospect.status = status
    if reminder != prospect.reminder_date:
        parts.append(f"Hatırlatma: {reminder.strftime('%d.%m.%Y')}" if reminder else "Hatırlatma kaldırıldı")
        prospect.reminder_date = reminder
    if parts:
        add_event(db, prospect.id, "durum", "; ".join(parts), get_user_email(admin))
        db.commit()
    return RedirectResponse(f"{BASE}/firma/{prospect_id}?durum=1", status_code=303)


@router.post("/firma/{prospect_id}/not")
async def add_prospect_note(prospect_id: int, request: Request, db: Session = Depends(get_db),
                            admin=Depends(admin_required)):
    # Zaman çizelgesine serbest not ekle
    redirect = check_access(admin)
    if redirect:
        return redirect
    prospect = _get_prospect_or_none(db, prospect_id)
    if not prospect:
        return RedirectResponse(BASE, status_code=302)
    if not check_same_origin(request):
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=origin", status_code=303)
    form = await request.form()
    text = (form.get("text") or "").strip()[:5000]
    if text:
        add_event(db, prospect.id, "not", text, get_user_email(admin))
        db.commit()
    return RedirectResponse(f"{BASE}/firma/{prospect_id}?not=1#zaman-cizelgesi", status_code=303)


# ── Bilgileri bul (arka plan işi) ─────────────────────────────────────────────

def _start_find_job(db: Session, prospect: Prospect, admin, background_tasks: BackgroundTasks) -> bool:
    # Bilgi bulma işini aç ve arka planda başlat; zaten süren iş varsa False
    job, is_new = create_job(db, prospect.id, info_finder.JOB_KIND, get_user_email(admin))
    if is_new:
        add_event(db, prospect.id, "bilgi_bul", "Bilgi bulma başlatıldı", get_user_email(admin))
        db.commit()
        background_tasks.add_task(run_job, job.id)
    return is_new


@router.post("/firma/{prospect_id}/bilgi-bul")
def start_find_info(prospect_id: int, request: Request, background_tasks: BackgroundTasks,
                    db: Session = Depends(get_db), admin=Depends(admin_required)):
    # "Bilgileri bul": site araması (gerekirse) + tarama + adres çıkarma
    redirect = check_access(admin)
    if redirect:
        return redirect
    prospect = _get_prospect_or_none(db, prospect_id)
    if not prospect:
        return RedirectResponse(BASE, status_code=302)
    if not check_same_origin(request):
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=origin", status_code=303)
    started = _start_find_job(db, prospect, admin, background_tasks)
    flag = "bilgi" if started else "suruyor"
    return RedirectResponse(f"{BASE}/firma/{prospect_id}?{flag}=1#bilgi-bul", status_code=303)


@router.get("/is/{job_id}")
def show_job_status(job_id: int, db: Session = Depends(get_db), admin=Depends(admin_required)):
    # İş ilerlemesi (ekrandaki ilerleme çubuğu bunu sorgular)
    if not admin or not admin.has_permission("musteri_bulma"):
        return JSONResponse({"error": "yetki"}, status_code=403)
    job = db.get(ProspectJob, job_id)
    if not job:
        return JSONResponse({"error": "yok"}, status_code=404)
    return JSONResponse(describe_job(job))


@router.post("/firma/{prospect_id}/site-sec")
async def choose_site_candidate(prospect_id: int, request: Request, background_tasks: BackgroundTasks,
                                db: Session = Depends(get_db), admin=Depends(admin_required)):
    # Aramadan gelen adaylardan birini firmanın sitesi yap ve taramayı başlat
    redirect = check_access(admin)
    if redirect:
        return redirect
    prospect = _get_prospect_or_none(db, prospect_id)
    if not prospect:
        return RedirectResponse(BASE, status_code=302)
    if not check_same_origin(request):
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=origin", status_code=303)
    if prospect.website:
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=site_var", status_code=303)
    form = await request.form()
    url = (form.get("url") or "").strip()
    latest = get_latest_job(db, prospect.id, info_finder.JOB_KIND)
    allowed = {candidate["url"] for candidate in ((latest.result or {}).get("candidates") or [])} if latest else set()
    domain = extract_domain(url)
    if url not in allowed or not domain:
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=site_gecersiz", status_code=303)
    duplicate = find_duplicate(db, domain, prospect.name_normalized, prospect.country, exclude_id=prospect.id)
    if duplicate and duplicate.domain == domain:
        return RedirectResponse(f"{BASE}/firma/{duplicate.id}?mukerrer=1", status_code=303)
    info_finder.set_prospect_website(db, prospect, url)
    add_event(db, prospect.id, "bilgi_bul", f"Web sitesi adaylardan seçildi: {domain}", get_user_email(admin))
    db.commit()
    _start_find_job(db, prospect, admin, background_tasks)
    return RedirectResponse(f"{BASE}/firma/{prospect_id}?site=1#bilgi-bul", status_code=303)


# ── Uygunluk puanı (arka plan işi) ────────────────────────────────────────────

@router.post("/firma/{prospect_id}/puanla")
def start_scoring(prospect_id: int, request: Request, background_tasks: BackgroundTasks,
                  db: Session = Depends(get_db), admin=Depends(admin_required)):
    # Claude ile tespit çıkar, alıntıları doğrula, puanı kodla hesapla
    redirect = check_access(admin)
    if redirect:
        return redirect
    prospect = _get_prospect_or_none(db, prospect_id)
    if not prospect:
        return RedirectResponse(BASE, status_code=302)
    if not check_same_origin(request):
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=origin", status_code=303)
    if not prospect.pages:
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=sayfa_yok#puan", status_code=303)
    job, is_new = create_job(db, prospect.id, score_job.JOB_KIND, get_user_email(admin))
    if not is_new:
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?puan_suruyor=1#puan", status_code=303)
    add_event(db, prospect.id, "puan", "Puanlama başlatıldı", get_user_email(admin))
    db.commit()
    background_tasks.add_task(run_job, job.id)
    return RedirectResponse(f"{BASE}/firma/{prospect_id}?puanla=1#puan", status_code=303)


# ── Mail taslağı (hazırla, notla yeniden yaz, elle düzenle, eski sürüme dön) ──

def _start_draft_job(db: Session, prospect: Prospect, admin, params: dict,
                     background_tasks: BackgroundTasks) -> RedirectResponse:
    # Taslak işini başlat; süren iş varsa yenisini açma
    job, is_new = create_job(db, prospect.id, draft_job.JOB_KIND, get_user_email(admin), params)
    if not is_new:
        return RedirectResponse(f"{BASE}/firma/{prospect.id}?taslak_suruyor=1#taslak", status_code=303)
    db.commit()
    background_tasks.add_task(run_job, job.id)
    return RedirectResponse(f"{BASE}/firma/{prospect.id}?taslak=1#taslak", status_code=303)


def _get_draft_or_none(db: Session, prospect_id: int, draft_id: int) -> Optional[EmailDraft]:
    # Taslak bu firmaya mı ait?
    draft = db.get(EmailDraft, draft_id)
    return draft if draft and draft.prospect_id == prospect_id else None


def _draft_guard(db: Session, request: Request, admin, prospect_id: int):
    # Ortak kontroller → (firma, hata yönlendirmesi)
    redirect = check_access(admin)
    if redirect:
        return None, redirect
    prospect = _get_prospect_or_none(db, prospect_id)
    if not prospect:
        return None, RedirectResponse(BASE, status_code=302)
    if not check_same_origin(request):
        return None, RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=origin", status_code=303)
    return prospect, None


@router.post("/firma/{prospect_id}/taslak-hazirla")
async def start_drafting(prospect_id: int, request: Request, background_tasks: BackgroundTasks,
                         db: Session = Depends(get_db), admin=Depends(admin_required)):
    # Seçilen dil / teklif / istekle yeni taslak yazdır (gönderim yok)
    prospect, redirect = _draft_guard(db, request, admin, prospect_id)
    if redirect:
        return redirect
    form = await request.form()
    language = (form.get("language") or "").strip()
    offer_type = (form.get("offer_type") or "").strip()
    ask_type = (form.get("ask_type") or "otomatik").strip()
    if language not in LANGUAGE_LABELS or offer_type not in OFFER_LABELS or ask_type not in ASK_LABELS:
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=taslak_ayar#taslak", status_code=303)
    return _start_draft_job(db, prospect, admin, {"language": language, "offer_type": offer_type,
                                                  "ask_type": ask_type}, background_tasks)


@router.post("/firma/{prospect_id}/taslak/{draft_id}/yeniden-yaz")
async def rewrite_draft(prospect_id: int, draft_id: int, request: Request, background_tasks: BackgroundTasks,
                        db: Session = Depends(get_db), admin=Depends(admin_required)):
    # "daha kısa", "daha resmi" gibi notla yeni sürüm yazdır
    prospect, redirect = _draft_guard(db, request, admin, prospect_id)
    if redirect:
        return redirect
    draft = _get_draft_or_none(db, prospect_id, draft_id)
    if not draft:
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=taslak_yok#taslak", status_code=303)
    form = await request.form()
    instruction = " ".join((form.get("instruction") or "").split())[:MAX_INSTRUCTION_CHARS]
    if not instruction:
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=not_bos#taslak", status_code=303)
    return _start_draft_job(db, prospect, admin, {"base_draft_id": draft.id, "instruction": instruction},
                            background_tasks)


@router.post("/firma/{prospect_id}/taslak/{draft_id}/duzenle")
async def edit_draft(prospect_id: int, draft_id: int, request: Request, db: Session = Depends(get_db),
                     admin=Depends(admin_required)):
    # Elle düzenleme: yeni sürüm açar (eski sürümler değişmez)
    prospect, redirect = _draft_guard(db, request, admin, prospect_id)
    if redirect:
        return redirect
    draft = _get_draft_or_none(db, prospect_id, draft_id)
    if not draft:
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=taslak_yok#taslak", status_code=303)
    form = await request.form()
    subject = (form.get("subject") or "").strip()
    body = (form.get("body") or "").replace("\r\n", "\n").strip()
    if not subject or not body:
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=taslak_bos#taslak", status_code=303)
    if len(subject) > MAX_SUBJECT_CHARS or "\n" in subject:
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=konu_uzun#taslak", status_code=303)
    if len(body) > MAX_BODY_CHARS:
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=govde_uzun#taslak", status_code=303)
    if subject == draft.subject and body == draft.body:
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?degisiklik_yok=1#taslak", status_code=303)
    fields = copy_draft_fields(draft)
    # Metin değiştiği için eski çeviri artık geçerli değil
    fields.update(subject=subject, body=body, subject_tr=None, body_tr=None, model=None)
    new_draft = save_draft_version(db, prospect.id, origin="elle", created_by=get_user_email(admin), **fields)
    add_event(db, prospect.id, "taslak", f"Taslak v{new_draft.version} elle düzenlendi (v{draft.version} üzerinden).",
              get_user_email(admin), data={"draft_id": new_draft.id, "version": new_draft.version})
    if prospect.status in (ProspectStatus.YENI, ProspectStatus.BILGI_BULUNDU):
        prospect.status = ProspectStatus.TASLAK_HAZIR
    db.commit()
    return RedirectResponse(f"{BASE}/firma/{prospect_id}?duzenlendi=1#taslak", status_code=303)


@router.post("/firma/{prospect_id}/taslak/{draft_id}/geri-al")
def restore_draft(prospect_id: int, draft_id: int, request: Request, db: Session = Depends(get_db),
                  admin=Depends(admin_required)):
    # Eski bir sürümü en son sürüm olarak yeniden aç (kopya; geçmiş silinmez)
    prospect, redirect = _draft_guard(db, request, admin, prospect_id)
    if redirect:
        return redirect
    draft = _get_draft_or_none(db, prospect_id, draft_id)
    if not draft:
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=taslak_yok#taslak", status_code=303)
    latest = get_latest_draft(db, prospect_id)
    if latest and latest.id == draft.id:
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?degisiklik_yok=1#taslak", status_code=303)
    new_draft = save_draft_version(db, prospect.id, origin="geri_al", created_by=get_user_email(admin),
                                   instruction=f"v{draft.version} sürümüne dönüldü", **copy_draft_fields(draft))
    add_event(db, prospect.id, "taslak", f"Taslak v{new_draft.version}: v{draft.version} sürümüne dönüldü.",
              get_user_email(admin), data={"draft_id": new_draft.id, "version": new_draft.version})
    db.commit()
    return RedirectResponse(f"{BASE}/firma/{prospect_id}?geri_alindi=1#taslak", status_code=303)


# ── Gönder (onay ekranı, gönderim, IMAP tekrar, belirsiz sonuç) ───────────────

def _render_send_confirm(request: Request, db: Session, admin, prospect: Prospect, draft: EmailDraft,
                         error_message: Optional[str] = None, override_reason: str = ""):
    # Son onay ekranı: alıcı, konu, gövde, ekler, engeller ve uyarılar
    settings = get_settings(db)
    check = sending.check_send(db, prospect, draft, settings)
    return templates.TemplateResponse(request, "prospecting/send_confirm.html", {
        "current_user": admin,
        "prospect": prospect,
        "draft": draft,
        "check": check,
        "settings": settings,
        "error_message": error_message,
        "override_reason": override_reason,
        "min_reason": sending.MIN_OVERRIDE_REASON,
        "draft_warnings": review_draft(draft.subject, draft.body, get_card_facts(settings),
                                       get_usable_findings(prospect), settings.signature or "",
                                       extra_allowed=prospect.name),
        "draft_words": count_words(draft.body),
        "language_labels": LANGUAGE_LABELS,
        "send_status_labels": sending.SEND_STATUS_LABELS,
    }, status_code=200 if not error_message else 409)


@router.get("/firma/{prospect_id}/gonder/{draft_id}", response_class=HTMLResponse)
def show_send_confirm(prospect_id: int, draft_id: int, request: Request, db: Session = Depends(get_db),
                      admin=Depends(admin_required)):
    # Gönder → önce bu onay ekranı açılır; mail yalnızca buradaki onayla gider
    redirect = check_access(admin)
    if redirect:
        return redirect
    prospect = _get_prospect_or_none(db, prospect_id)
    if not prospect:
        return RedirectResponse(BASE, status_code=302)
    draft = _get_draft_or_none(db, prospect_id, draft_id)
    if not draft:
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=taslak_yok#taslak", status_code=303)
    return _render_send_confirm(request, db, admin, prospect, draft)


@router.post("/firma/{prospect_id}/gonder/{draft_id}")
async def send_email(prospect_id: int, draft_id: int, request: Request, background_tasks: BackgroundTasks,
                     db: Session = Depends(get_db), admin=Depends(admin_required)):
    # Onaylanan taslağı gönder (kontroller sunucuda yeniden yapılır; çift gönderim kilitle engellenir)
    prospect, redirect = _draft_guard(db, request, admin, prospect_id)
    if redirect:
        return redirect
    draft = _get_draft_or_none(db, prospect_id, draft_id)
    if not draft:
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=taslak_yok#taslak", status_code=303)
    form = await request.form()
    reason = (form.get("override_reason") or "").strip()[:1000]
    if form.get("confirm") != "1":
        return _render_send_confirm(request, db, admin, prospect, draft,
                                    "Göndermek için onay kutusunu işaretleyin.", reason)
    contact_id = _parse_int(form.get("contact_id"), 1, 2 ** 31)
    # SMTP bağlantısı uzun sürebilir; olay döngüsünü kilitlememek için iş parçacığında çalışır
    outcome = await run_in_threadpool(sending.send_draft, db, prospect, draft, get_settings(db),
                                      get_user_email(admin), contact_id, reason)
    if outcome.code == "engel":
        return _render_send_confirm(request, db, admin, prospect, draft, outcome.message, reason)
    if outcome.queue_imap and outcome.email:
        background_tasks.add_task(sending.run_imap_append, outcome.email.id)
    query = {"gonderildi": "gonderildi=1", "test": "test_gonderildi=1", "belirsiz": "belirsiz=1",
             "zaten": "zaten=1", "hata": "hata=smtp"}[outcome.code]
    return RedirectResponse(f"{BASE}/firma/{prospect_id}?{query}#gonderimler", status_code=303)


def _get_email_or_none(db: Session, prospect_id: int, email_id: int) -> Optional[OutgoingEmail]:
    # Gönderim kaydı bu firmaya mı ait?
    row = db.get(OutgoingEmail, email_id)
    return row if row and row.prospect_id == prospect_id else None


@router.post("/firma/{prospect_id}/gonderim/{email_id}/imap-tekrar")
def retry_imap_append(prospect_id: int, email_id: int, request: Request, background_tasks: BackgroundTasks,
                      db: Session = Depends(get_db), admin=Depends(admin_required)):
    # Yalnızca Gönderilmiş klasörüne eklemeyi tekrar dene (mail yeniden gönderilmez)
    prospect, redirect = _draft_guard(db, request, admin, prospect_id)
    if redirect:
        return redirect
    row = _get_email_or_none(db, prospect_id, email_id)
    if not row or row.status != SendStatus.GONDERILDI or row.imap_status == "eklendi":
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=gonderim_yok#gonderimler", status_code=303)
    row.imap_status, row.imap_error = "bekliyor", None
    db.commit()
    background_tasks.add_task(sending.run_imap_append, row.id)
    return RedirectResponse(f"{BASE}/firma/{prospect_id}?imap_tekrar=1#gonderimler", status_code=303)


@router.post("/firma/{prospect_id}/gonderim/{email_id}/sonuc")
async def resolve_uncertain_send(prospect_id: int, email_id: int, request: Request,
                                 background_tasks: BackgroundTasks, db: Session = Depends(get_db),
                                 admin=Depends(admin_required)):
    # Belirsiz gönderimi kullanıcının kontrolüne göre "gitti" / "gitmedi" olarak işaretle
    prospect, redirect = _draft_guard(db, request, admin, prospect_id)
    if redirect:
        return redirect
    row = _get_email_or_none(db, prospect_id, email_id)
    form = await request.form()
    result = form.get("result")
    if not row or result not in ("gitti", "gitmedi"):
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=gonderim_yok#gonderimler", status_code=303)
    if not sending.resolve_uncertain(db, row, result == "gitti", get_user_email(admin)):
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=gonderim_yok#gonderimler", status_code=303)
    if result == "gitti":
        background_tasks.add_task(sending.run_imap_append, row.id)
    return RedirectResponse(f"{BASE}/firma/{prospect_id}?isaretlendi=1#gonderimler", status_code=303)


# ── İzin / mevcut iş ilişkisi kayıtları ("önce izin" ülkeleri) ───────────────

@router.post("/firma/{prospect_id}/izin")
async def add_consent(prospect_id: int, request: Request, db: Session = Depends(get_db),
                      admin=Depends(admin_required)):
    # İzin veya mevcut iş ilişkisi kaydı ekle (tür, tarih, açıklama zorunlu)
    prospect, redirect = _draft_guard(db, request, admin, prospect_id)
    if redirect:
        return redirect
    form = await request.form()
    kind = form.get("kind")
    description = " ".join((form.get("description") or "").split())[:2000]
    try:
        record_date = date.fromisoformat((form.get("record_date") or "").strip())
    except ValueError:
        record_date = None
    if kind not in CONSENT_KIND_LABELS or not description or not record_date or record_date > get_local_today():
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=izin_gecersiz#ulke-kurali", status_code=303)
    db.add(ConsentRecord(prospect_id=prospect.id, kind=kind, record_date=record_date, description=description,
                         created_by=get_user_email(admin), created_at=utcnow()))
    add_event(db, prospect.id, "izin", f"{CONSENT_KIND_LABELS[kind]} kaydı eklendi ({record_date.strftime('%d.%m.%Y')}): "
              f"{description}", get_user_email(admin))
    db.commit()
    return RedirectResponse(f"{BASE}/firma/{prospect_id}?izin=1#ulke-kurali", status_code=303)


@router.post("/firma/{prospect_id}/izin/{consent_id}/sil")
def delete_consent(prospect_id: int, consent_id: int, request: Request, db: Session = Depends(get_db),
                   admin=Depends(admin_required)):
    # Yanlış girilen izin kaydını sil
    prospect, redirect = _draft_guard(db, request, admin, prospect_id)
    if redirect:
        return redirect
    record = db.get(ConsentRecord, consent_id)
    if not record or record.prospect_id != prospect.id:
        return RedirectResponse(f"{BASE}/firma/{prospect_id}#ulke-kurali", status_code=303)
    label = CONSENT_KIND_LABELS.get(record.kind, record.kind)
    prospect.consents.remove(record)
    db.delete(record)
    add_event(db, prospect.id, "izin", f"{label} kaydı silindi ({record.record_date.strftime('%d.%m.%Y')}).",
              get_user_email(admin))
    db.commit()
    return RedirectResponse(f"{BASE}/firma/{prospect_id}?izin_silindi=1#ulke-kurali", status_code=303)


# ── Mail adresleri (elle ekleme, birincil, kaldırma) ─────────────────────────

@router.post("/firma/{prospect_id}/adres-ekle")
async def add_contact_manually(prospect_id: int, request: Request, db: Session = Depends(get_db),
                               admin=Depends(admin_required)):
    # Elle adres ekle: sözdizimi + MX kontrolünden geçmeli
    redirect = check_access(admin)
    if redirect:
        return redirect
    prospect = _get_prospect_or_none(db, prospect_id)
    if not prospect:
        return RedirectResponse(BASE, status_code=302)
    if not check_same_origin(request):
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=origin", status_code=303)
    form = await request.form()
    back = f"{BASE}/firma/{prospect_id}"
    email = normalize_email(form.get("email") or "")
    if not email:
        return RedirectResponse(f"{back}?hata=adres_gecersiz#adresler", status_code=303)
    if not check_plausible(email):
        return RedirectResponse(f"{back}?hata=adres_kullanissiz#adresler", status_code=303)
    if any(contact.email == email for contact in prospect.contacts):
        return RedirectResponse(f"{back}?hata=adres_var#adresler", status_code=303)
    if donotcontact.is_blocked(db, email):
        return RedirectResponse(f"{back}?hata=adres_engelli#adresler", status_code=303)
    mx_ok = info_finder._dependencies["mx_checker"](email.split("@")[1])
    if mx_ok is False:
        return RedirectResponse(f"{back}?hata=mx_yok#adresler", status_code=303)
    category = form.get("category") if form.get("category") in MANUAL_CATEGORIES else "genel"
    source_url = (form.get("source_url") or "").strip()[:1000]
    if source_url and not source_url.startswith(("http://", "https://")):
        source_url = ""
    contact = ProspectContact(
        prospect_id=prospect.id, email=email, category=category, priority=CATEGORY_PRIORITY[category],
        person_name=(form.get("person_name") or "").strip()[:200] or None,
        person_title=(form.get("person_title") or "").strip()[:200] or None,
        source_url=source_url or None, found_at=utcnow(), is_manual=True, mx_ok=mx_ok,
    )
    db.add(contact)
    prospect.contacts.append(contact)
    info_finder.select_primary_contact(prospect)
    mx_note = "" if mx_ok else " (MX kontrol edilemedi)"
    add_event(db, prospect.id, "adres", f"Adres elle eklendi: {email}{mx_note}", get_user_email(admin))
    db.commit()
    return RedirectResponse(f"{back}?adres=1#adresler", status_code=303)


def _get_contact_or_none(db: Session, prospect_id: int, contact_id: int) -> Optional[ProspectContact]:
    # Adres bu firmaya mı ait?
    contact = db.get(ProspectContact, contact_id)
    return contact if contact and contact.prospect_id == prospect_id else None


@router.post("/firma/{prospect_id}/adres/{contact_id}/birincil")
def set_primary_contact(prospect_id: int, contact_id: int, request: Request, db: Session = Depends(get_db),
                        admin=Depends(admin_required)):
    # Mailin gideceği birincil adresi seç
    redirect = check_access(admin)
    if redirect:
        return redirect
    contact = _get_contact_or_none(db, prospect_id, contact_id)
    if not contact or not check_same_origin(request):
        return RedirectResponse(f"{BASE}/firma/{prospect_id}#adresler", status_code=303)
    for other in contact.prospect.contacts:
        other.is_primary = other.id == contact.id
    add_event(db, prospect_id, "adres", f"Birincil adres: {contact.email}", get_user_email(admin))
    db.commit()
    return RedirectResponse(f"{BASE}/firma/{prospect_id}?birincil=1#adresler", status_code=303)


@router.post("/firma/{prospect_id}/adres/{contact_id}/kaldir")
def remove_contact(prospect_id: int, contact_id: int, request: Request, db: Session = Depends(get_db),
                   admin=Depends(admin_required)):
    # Yanlış/ilgisiz adresi listeden kaldır ("bir daha yazma" listesine eklemez)
    redirect = check_access(admin)
    if redirect:
        return redirect
    contact = _get_contact_or_none(db, prospect_id, contact_id)
    if not contact or not check_same_origin(request):
        return RedirectResponse(f"{BASE}/firma/{prospect_id}#adresler", status_code=303)
    prospect = contact.prospect
    was_primary = contact.is_primary
    email = contact.email
    prospect.contacts.remove(contact)
    db.delete(contact)
    if was_primary:
        info_finder.select_primary_contact(prospect)
    add_event(db, prospect_id, "adres", f"Adres listeden kaldırıldı: {email}", get_user_email(admin))
    db.commit()
    return RedirectResponse(f"{BASE}/firma/{prospect_id}?kaldirildi=1#adresler", status_code=303)


@router.post("/firma/{prospect_id}/adres/{contact_id}/kisiyi-sil")
def delete_person(prospect_id: int, contact_id: int, request: Request, db: Session = Depends(get_db),
                  admin=Depends(admin_required)):
    # Kişisel verileri sil; adresin yalnızca hash'i "bir daha yazma" listesinde kalır
    redirect = check_access(admin)
    if redirect:
        return redirect
    contact = _get_contact_or_none(db, prospect_id, contact_id)
    if not contact or not check_same_origin(request):
        return RedirectResponse(f"{BASE}/firma/{prospect_id}#adresler", status_code=303)
    still_in_crm = conversion.customer_has_email(db, contact.prospect, contact.email)
    summary = donotcontact.delete_person(db, contact, get_user_email(admin))
    # Zaman çizelgesine adres yazılmaz
    add_event(db, prospect_id, "kisi_sil", "Kişi silindi: adres ve ad kayıtlardan temizlendi, adresin hash'i "
              "\"bir daha yazma\" listesine eklendi.", get_user_email(admin), data={"temizlenen": summary})
    db.commit()
    flag = "kisi_silindi_crm" if still_in_crm else "kisi_silindi"
    return RedirectResponse(f"{BASE}/firma/{prospect_id}?{flag}=1#adresler", status_code=303)


# ── CRM müşterisine çevirme ───────────────────────────────────────────────────

@router.post("/firma/{prospect_id}/musteriye-cevir")
async def convert_prospect_to_customer(prospect_id: int, request: Request, db: Session = Depends(get_db),
                                       admin=Depends(admin_required)):
    # Yeni CRM müşterisi aç veya seçilen mevcut müşteriye bağla
    redirect = check_access(admin)
    if redirect:
        return redirect
    prospect = _get_prospect_or_none(db, prospect_id)
    if not prospect:
        return RedirectResponse(BASE, status_code=302)
    if not check_same_origin(request):
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=origin", status_code=303)
    form = await request.form()
    existing_id = None
    if "customer_id" in form:
        # "Buna bağla" formu: geçersiz numara yeni kayıt açmaya dönüşmez
        existing_id = _parse_int(form.get("customer_id"), 1, 2**31 - 1)
        if existing_id is None:
            return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=musteri_yok#crm-musteri", status_code=303)
    result = conversion.convert_to_customer(db, prospect, get_user_email(admin), existing_customer_id=existing_id)
    flags = {"olusturuldu": "musteri_acildi=1", "baglandi": "musteri_baglandi=1",
             "zaten": "musteri_zaten=1", "bulunamadi": "hata=musteri_yok"}
    return RedirectResponse(f"{BASE}/firma/{prospect_id}?{flags[result.code]}#crm-musteri", status_code=303)


@router.post("/firma/{prospect_id}/musteri-baglantisi/kaldir")
def unlink_prospect_customer(prospect_id: int, request: Request, db: Session = Depends(get_db),
                             admin=Depends(admin_required)):
    # Bağlantıyı kaldır; müşteri kaydı CRM'de kalır
    redirect = check_access(admin)
    if redirect:
        return redirect
    prospect = _get_prospect_or_none(db, prospect_id)
    if not prospect:
        return RedirectResponse(BASE, status_code=302)
    if not check_same_origin(request):
        return RedirectResponse(f"{BASE}/firma/{prospect_id}?hata=origin", status_code=303)
    conversion.unlink_customer(db, prospect, get_user_email(admin))
    return RedirectResponse(f"{BASE}/firma/{prospect_id}?musteri_kaldirildi=1#crm-musteri", status_code=303)


# ── Anahtar kelime + ülke ile firma arama (arka plan işi) ─────────────────────

def _render_search_form(request: Request, db: Session, admin, values: dict, error: Optional[str] = None,
                        status_code: int = 200):
    # Arama formu + son aramalar
    return templates.TemplateResponse(request, "prospecting/search.html", {
        "current_user": admin, "values": values, "error": error,
        "country_choices": get_country_choices(), "breadth_labels": discovery.BREADTH_LABELS,
        "searches": discovery.get_recent_searches(db),
        "search_ready": bool(get_serpapi_key()), "ai_ready": ai_client.check_api_key(),
    }, status_code=status_code)


def _get_search_or_none(db: Session, job_id: int) -> Optional[ProspectJob]:
    # Yalnızca firma arama işleri
    job = db.get(ProspectJob, job_id)
    return job if job and job.kind == discovery.JOB_KIND else None


@router.get("/ara", response_class=HTMLResponse)
def show_search_form(request: Request, db: Session = Depends(get_db), admin=Depends(admin_required)):
    # Firma arama ekranı
    redirect = check_access(admin)
    if redirect:
        return redirect
    return _render_search_form(request, db, admin, {
        "keyword": "", "country": "", "city": "", "breadth": "normal", "sources": ["web", "harita"],
        "local_language": True})


@router.post("/ara", response_class=HTMLResponse)
async def start_search(request: Request, background_tasks: BackgroundTasks, db: Session = Depends(get_db),
                       admin=Depends(admin_required)):
    # Aramayı arka planda başlat; süren arama varsa ona yönlendir
    redirect = check_access(admin)
    if redirect:
        return redirect
    form = await request.form()
    breadth = form.get("breadth")
    values = {
        "keyword": " ".join((form.get("keyword") or "").split())[:discovery.MAX_KEYWORD_CHARS],
        "country": normalize_country(form.get("country")) or "",
        "city": " ".join((form.get("city") or "").split())[:100],
        "breadth": breadth if breadth in discovery.BREADTH_LIMITS else "normal",
        "sources": [source for source in discovery.SOURCE_LABELS if source in form.getlist("sources")],
        "local_language": bool(form.get("local_language")),
    }
    error = None
    if not check_same_origin(request):
        error = _ERROR_MESSAGES["origin"]
    elif not values["keyword"]:
        error = "Anahtar kelime yazın."
    elif not values["country"]:
        error = "Ülke seçin."
    elif not values["sources"]:
        error = "En az bir kaynak seçin."
    elif not get_serpapi_key():
        error = "SERPAPI_KEY tanımlı değil; arama yapılamaz."
    if error:
        return _render_search_form(request, db, admin, values, error, 400)
    job, is_new = create_job(db, None, discovery.JOB_KIND, get_user_email(admin), values)
    if is_new:
        background_tasks.add_task(run_job, job.id)
    return RedirectResponse(f"{BASE}/ara/{job.id}" + ("" if is_new else "?suruyor=1"), status_code=303)


@router.get("/ara/{job_id}", response_class=HTMLResponse)
def show_search_results(job_id: int, request: Request, db: Session = Depends(get_db),
                        admin=Depends(admin_required)):
    # Arama ilerlemesi, bitince firma + iletişim listesi
    redirect = check_access(admin)
    if redirect:
        return redirect
    job = _get_search_or_none(db, job_id)
    if not job:
        return RedirectResponse(f"{BASE}/ara", status_code=302)
    state = describe_job(job)
    return templates.TemplateResponse(request, "prospecting/search_results.html", {
        "current_user": admin, "job": job, "is_done": state["done"], "params": job.params or {},
        "result": job.result or {}, "rows": discovery.build_rows(db, job) if state["done"] else [],
        "source_labels": discovery.SOURCE_LABELS,
        "already_running": bool(request.query_params.get("suruyor")),
        "origin_error": bool(request.query_params.get("hata")),
        "added": _parse_int(request.query_params.get("eklendi"), 0, 1000),
        "skipped": _parse_int(request.query_params.get("atlandi"), 0, 1000),
    })


@router.get("/ara/{job_id}/disa-aktar")
def export_search_results(job_id: int, db: Session = Depends(get_db), admin=Depends(admin_required)):
    # Arama sonucunu Excel olarak indir
    redirect = check_access(admin)
    if redirect:
        return redirect
    job = _get_search_or_none(db, job_id)
    if not job:
        return RedirectResponse(f"{BASE}/ara", status_code=302)
    content = discovery.build_results_xlsx(discovery.build_rows(db, job), (job.params or {}).get("country"))
    return Response(content, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="firma-arama-{job.id}.xlsx"'})


@router.post("/ara/{job_id}/ekle")
async def add_search_results(job_id: int, request: Request, db: Session = Depends(get_db),
                             admin=Depends(admin_required)):
    # Kullanıcının seçtiği firmaları aday listesine ekle
    redirect = check_access(admin)
    if redirect:
        return redirect
    job = _get_search_or_none(db, job_id)
    if not job:
        return RedirectResponse(f"{BASE}/ara", status_code=303)
    if not check_same_origin(request):
        return RedirectResponse(f"{BASE}/ara/{job_id}?hata=origin", status_code=303)
    form = await request.form()
    names = {int(value): form.get(f"name__{value}") for value in form.getlist("selected") if value.isdecimal()}
    # Eşzamanlı iki isteğe karşı satırı kilitle (PostgreSQL'de FOR UPDATE)
    db.query(ProspectJob).filter(ProspectJob.id == job_id).with_for_update().first()
    summary = discovery.add_selected(db, job, names, get_user_email(admin))
    return RedirectResponse(f"{BASE}/ara/{job_id}?eklendi={summary['created']}&atlandi={summary['skipped']}",
                            status_code=303)


# ── Excel / CSV yükleme ───────────────────────────────────────────────────────

@router.get("/yukle", response_class=HTMLResponse)
def show_upload_form(request: Request, admin=Depends(admin_required)):
    # Dosya yükleme ekranı
    redirect = check_access(admin)
    if redirect:
        return redirect
    return templates.TemplateResponse(request, "prospecting/upload.html", {
        "current_user": admin, "error": None, "fields": IMPORT_FIELDS,
    })


@router.post("/yukle", response_class=HTMLResponse)
async def upload_file(request: Request, file: UploadFile = File(...), db: Session = Depends(get_db),
                      admin=Depends(admin_required)):
    # Dosyayı ayrıştır, ham satırları sakla, eşleme/önizleme ekranına geç
    redirect = check_access(admin)
    if redirect:
        return redirect
    error = None
    if not check_same_origin(request):
        error = _ERROR_MESSAGES["origin"]
    else:
        content = await file.read(MAX_FILE_BYTES + 1)
        try:
            headers, rows = parse_upload(file.filename or "", content)
        except ImportFileError as exc:
            error = str(exc)
    if error:
        return templates.TemplateResponse(request, "prospecting/upload.html", {
            "current_user": admin, "error": error, "fields": IMPORT_FIELDS,
        }, status_code=400)
    batch = ImportBatch(filename=(file.filename or "dosya")[:300], headers=headers, rows=rows,
                        mapping=guess_mapping(headers), created_by=get_user_email(admin))
    db.add(batch)
    db.commit()
    return RedirectResponse(f"{BASE}/yukle/{batch.id}", status_code=303)


@router.get("/yukle/{batch_id}", response_class=HTMLResponse)
def show_import_preview(batch_id: int, request: Request, db: Session = Depends(get_db),
                        admin=Depends(admin_required)):
    # Sütun eşleme + satır satır önizleme; aktarılmışsa sonuç özeti
    redirect = check_access(admin)
    if redirect:
        return redirect
    batch = db.get(ImportBatch, batch_id)
    if not batch:
        return RedirectResponse(f"{BASE}/yukle", status_code=302)
    mapping = batch.mapping or {}
    missing = get_missing_required(mapping)
    checks = [] if missing or batch.status == "aktarildi" else validate_rows(db, batch.rows, mapping)
    return templates.TemplateResponse(request, "prospecting/import_preview.html", {
        "current_user": admin,
        "batch": batch,
        "fields": IMPORT_FIELDS,
        "mapping": mapping,
        "missing": missing,
        "checks": checks,
        "importable_count": sum(1 for check in checks if check.is_importable),
        "error_count": sum(1 for check in checks if check.errors),
        "duplicate_count": sum(1 for check in checks
                               if check.duplicate_of is not None or check.duplicate_in_file is not None),
    })


@router.post("/yukle/{batch_id}/esle")
async def save_import_mapping(batch_id: int, request: Request, db: Session = Depends(get_db),
                              admin=Depends(admin_required)):
    # Kullanıcının seçtiği sütun eşlemesini kaydet ve önizlemeyi yenile
    redirect = check_access(admin)
    if redirect:
        return redirect
    batch = db.get(ImportBatch, batch_id)
    if not batch or batch.status == "aktarildi" or not check_same_origin(request):
        return RedirectResponse(f"{BASE}/yukle/{batch_id}", status_code=303)
    form = await request.form()
    batch.mapping = clean_mapping({key: form.get(f"map__{key}") for key, _l, _r in IMPORT_FIELDS},
                                  len(batch.headers))
    db.commit()
    return RedirectResponse(f"{BASE}/yukle/{batch_id}", status_code=303)


@router.post("/yukle/{batch_id}/aktar")
async def run_import(batch_id: int, request: Request, db: Session = Depends(get_db),
                     admin=Depends(admin_required)):
    # Sağlam satırları içe al (aynı dosya ikinci kez aktarılmaz)
    redirect = check_access(admin)
    if redirect:
        return redirect
    batch = db.get(ImportBatch, batch_id)
    if not batch or not check_same_origin(request):
        return RedirectResponse(f"{BASE}/yukle/{batch_id}", status_code=303)
    if batch.status != "aktarildi" and not get_missing_required(batch.mapping or {}):
        # Eşzamanlı iki isteğe karşı satırı kilitle (PostgreSQL'de FOR UPDATE)
        db.query(ImportBatch).filter(ImportBatch.id == batch_id).with_for_update().first()
        db.refresh(batch)
        commit_import(db, batch, get_user_email(admin))
    return RedirectResponse(f"{BASE}/yukle/{batch_id}", status_code=303)


# ── Ayarlar ───────────────────────────────────────────────────────────────────

@router.get("/ayarlar", response_class=HTMLResponse)
def show_settings(request: Request, db: Session = Depends(get_db), admin=Depends(admin_required)):
    # Ayarlar ekranı: bilgi kartı, mail hesabı, imza, ülke kuralları, ağırlıklar, limitler
    redirect = check_access(admin)
    if redirect:
        return redirect
    return _render_settings(request, db, admin, request.query_params.get("sekme", "kart"))


def _render_settings(request: Request, db: Session, admin, tab: str, connection_results=None):
    # Ayarlar şablonunu verilen sekmeyle göster
    settings = get_settings(db)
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
        "connection_results": connection_results,
        "account_missing": sending.check_account_settings(settings),
        "dnc_count": donotcontact.count_entries(db),
        "sent_today": sending.count_sent_today(db),
    })


@router.post("/ayarlar/mail-test", response_class=HTMLResponse)
def test_mail_connection(request: Request, db: Session = Depends(get_db), admin=Depends(admin_required)):
    # SMTP ve IMAP girişini dene, Gönderilmiş klasörünü bul (mail göndermez)
    redirect = check_access(admin)
    if redirect:
        return redirect
    if not check_same_origin(request):
        return _redirect_settings("mail", error="origin")
    settings = get_settings(db)
    results = sending.check_connection(settings)
    db.commit()   # bulunan Gönderilmiş klasörü önbelleğe yazılır
    return _render_settings(request, db, admin, "mail", connection_results=results)


@router.post("/ayarlar/bir-daha-yazma")
async def add_do_not_contact(request: Request, db: Session = Depends(get_db), admin=Depends(admin_required)):
    # Cevapla "yazmayın" diyen adresi listeye ekle; adres değil yalnızca hash'i saklanır
    redirect = check_access(admin)
    if redirect:
        return redirect
    if not check_same_origin(request):
        return _redirect_settings("limit", error="origin")
    form = await request.form()
    email = normalize_email(form.get("email") or "")
    if not email:
        return _redirect_settings("limit", error="eposta")
    added = donotcontact.add_to_list(db, email, "elle eklendi", get_user_email(admin))
    db.commit()
    return _redirect_settings("limit", ok="dnc" if added else "dnc_var")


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
    # Puanlanmış firmalar kayıtlı tespitlerden yeniden hesaplanır (model çağrılmaz)
    recompute_all_scores(db, get_score_weights(settings))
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
