"""Firma listesi sorgusu (filtreler, sıralama) ve Excel'e aktarma."""
import io
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_
from sqlalchemy.orm import Session, selectinload

from ..countries import get_country_name
from ..models import COMPANY_TYPE_LABELS, STATUS_LABELS, OutgoingEmail, Prospect, ProspectStatus, SendStatus

LOCAL_TZ = ZoneInfo("Europe/Istanbul")
CLOSED_STATUSES = (ProspectStatus.MUSTERI, ProspectStatus.OLUMSUZ)


def get_local_today() -> date:
    # Hatırlatma tarihleri Türkiye saatine göre değerlendirilir
    return datetime.now(LOCAL_TZ).date()


def format_local_datetime(value: Optional[datetime], pattern: str = "%d.%m.%Y %H:%M") -> str:
    # Veritabanındaki UTC zamanı (tz'siz) Türkiye saatiyle yaz
    if not value:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(LOCAL_TZ).strftime(pattern)


@dataclass
class ListFilters:
    """Liste filtreleri (URL sorgu parametrelerinden)."""
    country: str = ""
    status: str = ""
    company_type: str = ""
    min_score: Optional[int] = None
    search: str = ""
    view: str = ""            # "" | "hatirlatma"

    @classmethod
    def from_query(cls, params) -> "ListFilters":
        # Sorgu parametrelerini doğrulayarak filtreye çevir
        min_score = params.get("puan", "")
        try:
            min_score_value = int(min_score) if min_score != "" else None
        except ValueError:
            min_score_value = None
        status = params.get("durum", "")
        company_type = params.get("tip", "")
        return cls(
            country=(params.get("ulke", "") or "").upper()[:2],
            status=status if status in STATUS_LABELS else "",
            company_type=company_type if company_type in COMPANY_TYPE_LABELS else "",
            min_score=min_score_value,
            search=(params.get("q", "") or "").strip()[:100],
            view="hatirlatma" if params.get("gorunum") == "hatirlatma" else "",
        )

    def to_query(self) -> dict:
        # Excel'e aktarma linki için aynı filtreleri sorgu parametresine çevir
        query = {"ulke": self.country, "durum": self.status, "tip": self.company_type,
                 "puan": "" if self.min_score is None else str(self.min_score), "q": self.search,
                 "gorunum": self.view}
        return {key: value for key, value in query.items() if value}


def query_prospects(db: Session, filters: ListFilters, limit: int = 500) -> list:
    # Filtrelenmiş liste: rakipler en altta, sonra puan (boşlar sonda), sonra en yeni
    query = db.query(Prospect).options(selectinload(Prospect.contacts))
    if filters.country:
        query = query.filter(Prospect.country == filters.country)
    if filters.status:
        query = query.filter(Prospect.status == filters.status)
    if filters.company_type:
        if filters.company_type == "bilinmiyor":
            query = query.filter(or_(Prospect.company_type.is_(None), Prospect.company_type == "bilinmiyor"))
        else:
            query = query.filter(Prospect.company_type == filters.company_type)
    if filters.min_score is not None:
        query = query.filter(Prospect.score >= filters.min_score)
    if filters.search:
        pattern = f"%{filters.search.lower()}%"
        query = query.filter(or_(func.lower(Prospect.name).like(pattern),
                                 func.lower(Prospect.domain).like(pattern),
                                 func.lower(Prospect.city).like(pattern)))
    if filters.view == "hatirlatma":
        query = query.filter(Prospect.reminder_date.isnot(None),
                             Prospect.reminder_date <= get_local_today(),
                             Prospect.status.notin_(CLOSED_STATUSES))
        return query.order_by(Prospect.reminder_date.asc(), Prospect.id.asc()).limit(limit).all()
    return (query.order_by(Prospect.is_competitor.asc(), Prospect.score.desc().nullslast(),
                           Prospect.created_at.desc(), Prospect.id.desc())
            .limit(limit).all())


def count_due_reminders(db: Session) -> int:
    # "Bugün hatırlatılacaklar" sayacı
    return (db.query(func.count(Prospect.id))
            .filter(Prospect.reminder_date.isnot(None), Prospect.reminder_date <= get_local_today(),
                    Prospect.status.notin_(CLOSED_STATUSES))
            .scalar() or 0)


def get_country_options(db: Session) -> list:
    # Listede bulunan ülkeler (filtre kutusu için), Türkçe ada göre sıralı
    codes = [row[0] for row in db.query(Prospect.country).distinct().all() if row[0]]
    return sorted(((code, get_country_name(code)) for code in codes), key=lambda item: item[1])


def get_primary_email(prospect: Prospect) -> str:
    # Birincil işaretli adres, yoksa en öncelikli adres
    contacts = list(prospect.contacts or [])
    for contact in contacts:
        if contact.is_primary:
            return contact.email
    return contacts[0].email if contacts else ""


def build_export_xlsx(db: Session, prospects: list) -> bytes:
    # Listeyi Excel dosyasına dök (filtrelenmiş hâliyle)
    from openpyxl import Workbook
    from openpyxl.styles import Font

    last_sent = dict(
        db.query(OutgoingEmail.prospect_id, func.max(OutgoingEmail.sent_at))
        .filter(OutgoingEmail.status == SendStatus.GONDERILDI)
        .group_by(OutgoingEmail.prospect_id).all()
    )
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Firmalar"
    headers = ["Firma", "Ülke", "Şehir", "Web sitesi", "Firma tipi", "Rakip", "Puan", "Durum",
               "Birincil e-posta", "Telefon", "Tedarikçi formu", "Hatırlatma", "Son gönderim", "CRM müşteri no", "Not",
               "Eklenme"]
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    for prospect in prospects:
        sent_at = last_sent.get(prospect.id)
        sheet.append([
            prospect.name,
            get_country_name(prospect.country),
            prospect.city or "",
            prospect.website or "",
            COMPANY_TYPE_LABELS.get(prospect.company_type or "bilinmiyor", prospect.company_type or ""),
            "Evet" if prospect.is_competitor else "",
            prospect.score,
            STATUS_LABELS.get(prospect.status, prospect.status),
            get_primary_email(prospect),
            prospect.phone or "",
            prospect.supplier_form_url or "",
            prospect.reminder_date,
            format_local_datetime(sent_at, "%Y-%m-%d %H:%M"),
            prospect.customer_id or "",
            prospect.note or "",
            prospect.created_at.strftime("%Y-%m-%d") if prospect.created_at else "",
        ])
    widths = [34, 16, 16, 30, 16, 8, 8, 16, 30, 24, 30, 12, 17, 14, 40, 12]
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[sheet.cell(row=1, column=index).column_letter].width = width
    sheet.freeze_panes = "A2"
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
