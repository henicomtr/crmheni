"""Arka plan işleri (FastAPI BackgroundTasks + prospect_jobs tablosu).

Projede kuyruk sistemi yok; uygulama tek uvicorn süreci olarak çalışıyor. İş
satırı önce kaydedilir, ardından BackgroundTasks ile aynı süreçte çalıştırılır.
İlerleme tabloya yazılır ve ekrandan sorgulanır. Uygulama yeniden başlarken
yarım kalan işler 'yarida_kaldi' olarak işaretlenir (otomatik tekrar yok).
"""
import logging
from typing import Callable, Dict, Optional

from sqlalchemy.orm import Session

from ..models import JobStatus, ProspectJob, utcnow

logger = logging.getLogger(__name__)

ACTIVE_STATUSES = (JobStatus.BEKLIYOR, JobStatus.CALISIYOR)

# iş türü → çalıştırıcı (session, job, progress) — modüller kendini kaydeder
_HANDLERS: Dict[str, Callable] = {}


def register_job_handler(kind: str, handler: Callable):
    # İş türü için çalıştırıcıyı kaydet
    _HANDLERS[kind] = handler


def get_active_job(db: Session, prospect_id: int, kind: str) -> Optional[ProspectJob]:
    # Bu firma için aynı türde süren iş var mı?
    return (db.query(ProspectJob)
            .filter(ProspectJob.prospect_id == prospect_id, ProspectJob.kind == kind,
                    ProspectJob.status.in_(ACTIVE_STATUSES))
            .order_by(ProspectJob.id.desc()).first())


def get_latest_job(db: Session, prospect_id: int, kind: str) -> Optional[ProspectJob]:
    # Bu firmanın bu türdeki en son işi
    return (db.query(ProspectJob)
            .filter(ProspectJob.prospect_id == prospect_id, ProspectJob.kind == kind)
            .order_by(ProspectJob.id.desc()).first())


def create_job(db: Session, prospect_id: int, kind: str, user_email: str,
               params: Optional[dict] = None) -> tuple:
    # İş aç; aynı türde süren iş varsa yenisini açmadan onu döndür → (job, yeni_mi)
    active = get_active_job(db, prospect_id, kind)
    if active:
        return active, False
    job = ProspectJob(prospect_id=prospect_id, kind=kind, status=JobStatus.BEKLIYOR, progress=0,
                      message="Sırada", params=params or {}, created_by=user_email)
    db.add(job)
    db.commit()
    return job, True


def run_job(job_id: int, session_factory: Optional[Callable[[], Session]] = None):
    # İşi kendi DB oturumunda çalıştır; hata olursa iş 'hata' olarak kapanır
    if session_factory is None:
        from ...database import SessionLocal
        session_factory = SessionLocal
    db = session_factory()
    try:
        job = db.get(ProspectJob, job_id)
        if not job or job.status != JobStatus.BEKLIYOR:
            return
        handler = _HANDLERS.get(job.kind)
        if not handler:
            job.status, job.message, job.finished_at = JobStatus.HATA, "Bilinmeyen iş türü.", utcnow()
            db.commit()
            return
        job.status, job.started_at, job.progress, job.message = JobStatus.CALISIYOR, utcnow(), 1, "Başladı"
        db.commit()

        def progress(percent: int, message: str):
            # İlerlemeyi kaydet (yalnızca iş satırı)
            job.progress = max(0, min(99, int(percent)))
            job.message = (message or "")[:500]
            db.commit()

        try:
            handler(db, job, progress)
        except Exception:  # noqa: BLE001 — iş ne olursa olsun kapanmalı
            logger.exception("Müşteri Bulma işi başarısız: #%s (%s)", job_id, job.kind)
            db.rollback()
            job = db.get(ProspectJob, job_id)
            job.status, job.message, job.finished_at = JobStatus.HATA, "Beklenmeyen hata; ayrıntı sunucu logunda.", utcnow()
            db.commit()
            return
        if job.status == JobStatus.CALISIYOR:
            job.status, job.progress, job.finished_at = JobStatus.TAMAM, 100, utcnow()
            db.commit()
    finally:
        db.close()


def finish_job(db: Session, job: ProspectJob, status: str, message: str, result: Optional[dict] = None):
    # İşi verilen durum ve mesajla kapat (çalıştırıcılar kullanır)
    job.status = status
    job.message = (message or "")[:500]
    job.result = result
    job.progress = 100
    job.finished_at = utcnow()
    db.commit()


def mark_interrupted_jobs(session_factory: Optional[Callable[[], Session]] = None) -> int:
    # Uygulama açılışında süren işleri 'yarida_kaldi' yap; kaç iş etkilendi
    if session_factory is None:
        from ...database import SessionLocal
        session_factory = SessionLocal
    db = session_factory()
    try:
        jobs = db.query(ProspectJob).filter(ProspectJob.status.in_(ACTIVE_STATUSES)).all()
        for job in jobs:
            job.status = JobStatus.YARIDA_KALDI
            job.message = "Uygulama yeniden başladığı için yarıda kaldı; tekrar başlatın."
            job.finished_at = utcnow()
        db.commit()
        return len(jobs)
    except Exception:  # noqa: BLE001 — tablo henüz yoksa (migration çalışmadıysa) açılışı engelleme
        db.rollback()
        logger.warning("Müşteri Bulma: yarım kalan işler işaretlenemedi (tablo yok olabilir).")
        return 0
    finally:
        db.close()


def describe_job(job: Optional[ProspectJob]) -> Optional[dict]:
    # İlerleme sorgusu için JSON gösterimi
    if not job:
        return None
    return {
        "id": job.id,
        "kind": job.kind,
        "status": job.status,
        "progress": job.progress,
        "message": job.message or "",
        "done": job.status not in ACTIVE_STATUSES,
    }
