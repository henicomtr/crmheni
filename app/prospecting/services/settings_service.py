"""Modül ayarları, ülke kuralları ve zaman çizelgesi yardımcıları."""
import copy
from typing import Optional

from sqlalchemy.orm import Session

from .. import defaults
from ..models import (
    COUNTRY_RULE_LABELS, CountryRule, CountryRuleValue, ProspectEvent, ProspectSettings, utcnow,
)


def get_settings(db: Session) -> ProspectSettings:
    # Tekil ayar satırını getir; yoksa varsayılanlarla oluştur
    settings = db.query(ProspectSettings).order_by(ProspectSettings.id).first()
    if settings:
        return settings
    settings = ProspectSettings(
        company_card=copy.deepcopy(defaults.DEFAULT_COMPANY_CARD),
        forbidden_claims=defaults.DEFAULT_FORBIDDEN_CLAIMS,
        signature=defaults.DEFAULT_SIGNATURE,
        optout_lines=dict(defaults.DEFAULT_OPTOUT_LINES),
        score_weights=dict(defaults.DEFAULT_SCORE_WEIGHTS),
        daily_limit=20,
        cooldown_days=30,
        test_mode=True,
        mail_from_name=defaults.DEFAULT_SMTP["from_name"],
        mail_address=defaults.DEFAULT_SMTP["address"],
        mail_user=defaults.DEFAULT_SMTP["address"],
        smtp_host=defaults.DEFAULT_SMTP["host"],
        smtp_port=defaults.DEFAULT_SMTP["smtp_port"],
        imap_host=defaults.DEFAULT_SMTP["host"],
        imap_port=defaults.DEFAULT_SMTP["imap_port"],
    )
    db.add(settings)
    db.commit()
    db.refresh(settings)
    return settings


def get_score_weights(settings: ProspectSettings) -> dict:
    # Kayıtlı ağırlıkları varsayılanlarla tamamla (yeni anahtar eklenirse eksik kalmasın)
    weights = dict(defaults.DEFAULT_SCORE_WEIGHTS)
    weights.update({k: v for k, v in (settings.score_weights or {}).items() if k in weights})
    return weights


def get_optout_line(settings: ProspectSettings, language: str) -> str:
    # Mail diline uygun çıkış cümlesi; yoksa İngilizce
    lines = dict(defaults.DEFAULT_OPTOUT_LINES)
    lines.update(settings.optout_lines or {})
    return lines.get((language or "en").lower()) or lines["en"]


def check_signature_complete(signature: Optional[str]) -> bool:
    # İmzada doldurulmamış [yer tutucu] kalmış mı?
    return bool(signature and signature.strip()) and "[" not in signature


def get_country_rule(db: Session, country: Optional[str]) -> str:
    # Ülkenin kuralı; tabloda yoksa 'uyarı'
    if not country:
        return CountryRuleValue.UYARI
    row = db.get(CountryRule, country.upper())
    return row.rule if row else CountryRuleValue.UYARI


def set_country_rule(db: Session, country: str, rule: str, note: Optional[str], user_email: str) -> None:
    # Ülke kuralını ekle/güncelle; 'uyarı' varsayılan olduğu için satırı silmek yerine saklarız
    if rule not in COUNTRY_RULE_LABELS:
        raise ValueError("Geçersiz ülke kuralı.")
    code = country.upper()
    row = db.get(CountryRule, code)
    if row is None:
        row = CountryRule(country=code, rule=rule)
        db.add(row)
    row.rule = rule
    row.note = note or None
    row.updated_by = user_email
    row.updated_at = utcnow()


def add_event(db: Session, prospect_id: int, kind: str, summary: str,
              user_email: Optional[str] = None, data: Optional[dict] = None) -> ProspectEvent:
    # Firma kartı zaman çizelgesine kayıt ekle (commit çağırana aittir)
    event = ProspectEvent(prospect_id=prospect_id, kind=kind, summary=summary,
                          user_email=user_email, data=data)
    db.add(event)
    return event
