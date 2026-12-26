""""Puanla" işi: taranan sayfalar → Claude tespitleri → alıntı doğrulama → kodla puan.

Model yalnızca öneri üretir; firmaya yazılan her değer kodun doğruladığı
tespitlerden ve Ayarlar'daki ağırlıklardan hesaplanır.
"""
from typing import Callable

from sqlalchemy.orm import Session

from ..countries import get_country_name_en
from ..models import JobStatus, Prospect, ProspectJob, ProspectPage, utcnow
from . import ai_client
from .jobs import finish_job, register_job_handler
from .scoring import ScoreOutput, apply_score, build_pages_block, save_findings, verify_output
from .settings_service import add_event, get_score_weights, get_settings

JOB_KIND = "puanla"


def run_scoring(db: Session, job: ProspectJob, progress: Callable):
    # "Puanla" işinin gövdesi
    prospect = db.get(Prospect, job.prospect_id)
    if not prospect:
        finish_job(db, job, JobStatus.HATA, "Firma bulunamadı.")
        return
    pages = db.query(ProspectPage).filter(ProspectPage.prospect_id == prospect.id).all()
    pages = [page for page in pages if (page.text or "").strip()]
    if not pages:
        finish_job(db, job, JobStatus.HATA, "Taranmış sayfa yok; önce \"Bilgileri bul\" çalıştırın.")
        return

    progress(15, "Sayfalar hazırlanıyor")
    pages_block, full_texts, truncated = build_pages_block(pages)
    system = ai_client.load_prompt("score_system")
    user = ai_client.render_prompt(ai_client.load_prompt("score_user"), {
        "company_name": prospect.name,
        "country": get_country_name_en(prospect.country) or prospect.country,
        "website": prospect.website or "",
        "pages": pages_block,
    })

    progress(30, "Claude sayfaları inceliyor")
    try:
        output = ai_client.request_structured(system, user, ScoreOutput)
    except ai_client.AIError as exc:
        add_event(db, prospect.id, "puan", f"Puanlama yapılamadı: {exc}", job.created_by)
        finish_job(db, job, JobStatus.HATA, str(exc))
        return

    progress(85, "Alıntılar doğrulanıyor")
    result = verify_output(output, full_texts)
    save_findings(db, prospect, result)
    model_name = ai_client.get_model_name()
    score = apply_score(prospect, result, get_score_weights(get_settings(db)), {
        "model": model_name, "pages": len(pages), "truncated": truncated, "dropped": result.dropped,
    })
    prospect.scored_at = utcnow()

    verified = sum(1 for item in result.findings if item["verified"])
    parts = [f"{verified} tespit doğrulandı"]
    if result.dropped:
        parts.append(f"{result.dropped} tespit alıntısı doğrulanamadığı için atıldı")
    if prospect.is_competitor:
        parts.append("rakip üretici olarak işaretlendi")
    message = f"Puanlandı: {score}/100 ({', '.join(parts)})."
    add_event(db, prospect.id, "puan", message, job.created_by,
              data={"score": score, "model": model_name, "dropped": result.dropped})
    finish_job(db, job, JobStatus.TAMAM, message, {"score": score, "verified": verified, "dropped": result.dropped})


register_job_handler(JOB_KIND, run_scoring)
