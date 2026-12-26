""""Mail hazırla" / "Notla yeniden yaz" işi.

Model yalnızca öneri yazar: taslak yeni bir sürüm olarak kaydedilir, hiçbir şey
gönderilmez. Kullanılan tespitler kodla süzülür; imza ve çıkış cümlesi gösterimde
ve gönderimde kodla eklenir.
"""
from typing import Callable

from sqlalchemy.orm import Session

from ..countries import get_country_name_en
from ..models import EmailDraft, JobStatus, Prospect, ProspectJob, ProspectStatus
from . import ai_client
from .drafting import (
    _ASK_BRIEFS, _OFFER_BRIEFS, ASK_LABELS, LANGUAGE_LABELS, LANGUAGE_NAMES_EN, MAX_INSTRUCTION_CHARS,
    OFFER_LABELS, DraftOutput, _escape_untrusted, build_findings_block, describe_recipient,
    filter_used_findings, get_card_facts, get_primary_contact, get_usable_findings, save_draft_version,
)
from .jobs import finish_job, register_job_handler
from .settings_service import add_event, get_settings

JOB_KIND = "taslak"


def _render_card(facts) -> str:
    # Bilgi kartı satırları
    return "\n".join(f"- {fact['key']}: {fact['value']}" for fact in facts) or "(empty)"


def build_draft_prompt(db: Session, prospect: Prospect, params: dict, base: EmailDraft = None) -> tuple:
    # (system, user, kullanılabilir tespitler) — testler de bu fonksiyonu kullanır
    settings = get_settings(db)
    findings = get_usable_findings(prospect)
    language = params.get("language") or "en"
    rewrite = ""
    if base is not None:
        note = (params.get("instruction") or "").strip()[:MAX_INSTRUCTION_CHARS]
        rewrite = ("\n<previous_draft>\nSubject: " + _escape_untrusted(base.subject) + "\n\n"
                   + _escape_untrusted(base.body) + "\n</previous_draft>\n\n<user_note>\n"
                   + _escape_untrusted(note) + "\n</user_note>\n\nRewrite the previous draft following the note.")
    user = ai_client.render_prompt(ai_client.load_prompt("draft_user"), {
        "company_name": _escape_untrusted(prospect.name),
        "country": get_country_name_en(prospect.country) or prospect.country,
        "website": prospect.website or "unknown",
        "company_type": prospect.company_type or "bilinmiyor",
        "language": LANGUAGE_NAMES_EN.get(language, "English"),
        "recipient": describe_recipient(get_primary_contact(prospect)),
        "offer": _OFFER_BRIEFS[params.get("offer_type") or "ikisi"],
        "ask": _ASK_BRIEFS[params.get("ask_type") or "otomatik"],
        "company_card": _render_card(get_card_facts(settings)),
        "forbidden_claims": (settings.forbidden_claims or "").strip() or "(none)",
        "findings": build_findings_block(findings),
        "rewrite": rewrite,
    })
    return ai_client.load_prompt("draft_system"), user, findings


def run_drafting(db: Session, job: ProspectJob, progress: Callable):
    # "Mail hazırla" işinin gövdesi
    prospect = db.get(Prospect, job.prospect_id)
    if not prospect:
        finish_job(db, job, JobStatus.HATA, "Firma bulunamadı.")
        return
    params = dict(job.params or {})
    base = None
    if params.get("base_draft_id"):
        base = db.get(EmailDraft, params["base_draft_id"])
        if base is None or base.prospect_id != prospect.id:
            finish_job(db, job, JobStatus.HATA, "Yeniden yazılacak taslak bulunamadı.")
            return
        # Yeniden yazımda dil, teklif ve istek önceki sürümden gelir
        params.setdefault("language", base.language)
        params.setdefault("offer_type", base.offer_type)
        params.setdefault("ask_type", base.ask_type or "otomatik")

    progress(20, "Taslak hazırlanıyor")
    system, user, findings = build_draft_prompt(db, prospect, params, base)
    progress(35, "Claude taslağı yazıyor")
    try:
        output = ai_client.request_structured(system, user, DraftOutput)
    except ai_client.AIError as exc:
        add_event(db, prospect.id, "taslak", f"Taslak hazırlanamadı: {exc}", job.created_by)
        finish_job(db, job, JobStatus.HATA, str(exc))
        return

    progress(90, "Taslak kaydediliyor")
    language = params["language"]
    used = filter_used_findings(output.used_finding_ids, findings)
    draft = save_draft_version(
        db, prospect.id,
        language=language, offer_type=params["offer_type"], ask_type=params.get("ask_type") or "otomatik",
        subject=output.subject, body=output.body,
        subject_tr=None if language == "tr" else " ".join(output.subject_tr.split())[:500] or None,
        body_tr=None if language == "tr" else output.body_tr.strip() or None,
        used_findings=used, instruction=(params.get("instruction") or None) if base else None,
        origin="ai", model=ai_client.get_model_name(), created_by=job.created_by,
    )
    if prospect.status in (ProspectStatus.YENI, ProspectStatus.BILGI_BULUNDU):
        prospect.status = ProspectStatus.TASLAK_HAZIR

    label = f"{LANGUAGE_LABELS.get(language, language)}, {OFFER_LABELS.get(params['offer_type'], '')}"
    if base is not None:
        message = f"Taslak v{draft.version} yeniden yazıldı (not: \"{params.get('instruction')}\")."
    else:
        message = f"Taslak v{draft.version} hazırlandı ({label}; istek: {ASK_LABELS.get(draft.ask_type, '')})."
    if not used:
        message += " Doğrulanmış tespit kullanılmadı; açılış nötr."
    add_event(db, prospect.id, "taslak", message, job.created_by,
              data={"draft_id": draft.id, "version": draft.version, "used": len(used)})
    finish_job(db, job, JobStatus.TAMAM, message, {"draft_id": draft.id, "version": draft.version})


register_job_handler(JOB_KIND, run_drafting)
