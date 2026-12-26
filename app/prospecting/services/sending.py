"""Mail gönderimi: kontroller, tek seferlik kilit, SMTP (TLS), Gönderilmiş klasörüne IMAP APPEND.

Kurallar:
- İnsan onayı olmadan hiçbir mail gitmez; bu modül yalnızca onay ekranından gelen
  isteği işler. Toplu veya otomatik gönderim yoktur.
- Aynı taslak sürümü için tek satır açılabilir (lock_key tekil). Çift tıklama veya
  tekrar deneme ikinci maili göndermez.
- SMTP sonucu net değilse (bağlantı veri gönderilirken koptu, zaman aşımı) durum
  'belirsiz' olur ve kilit korunur: otomatik tekrar gönderim YOKTUR; kullanıcı
  kontrol edip "gitti" / "gitmedi" diye işaretler.
- Sunucu maili açıkça reddederse durum 'hata' olur ve kilit boşaltılır (mail gitmedi).
- IMAP hatası maili gönderilmemiş yapmaz; yalnızca klasöre ekleme tekrar denenir.
- Şifre loglara, hata mesajlarına ve arayüze yazılmaz.
"""
import imaplib
import logging
import re
import smtplib
import ssl
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from email.message import EmailMessage
from email.policy import SMTP as SMTP_POLICY
from email.utils import format_datetime, formataddr, make_msgid
from typing import Callable, List, Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import (
    CountryRuleValue, EmailDraft, OutgoingEmail, Prospect, ProspectContact, ProspectSettings, ProspectStatus,
    SendStatus, utcnow,
)
from . import crypto
from .donotcontact import is_blocked
from .drafting import compose_full_body, get_latest_draft
from .listing import LOCAL_TZ, get_local_today
from .settings_service import add_event, check_signature_complete, get_country_rule, get_optout_line

logger = logging.getLogger(__name__)

SMTP_TIMEOUT = 30
IMAP_TIMEOUT = 30
MIN_OVERRIDE_REASON = 10
REMINDER_DAYS = 7
TEST_SUBJECT_PREFIX = "[TEST] "

# Günlük limite ve 30 gün kuralına sayılan durumlar ('hata' = mail gitmedi, sayılmaz)
COUNTED_STATUSES = (SendStatus.GONDERILIYOR, SendStatus.GONDERILDI, SendStatus.BELIRSIZ)

SEND_STATUS_LABELS = {
    SendStatus.GONDERILIYOR: "Gönderiliyor",
    SendStatus.GONDERILDI: "Gönderildi",
    SendStatus.BELIRSIZ: "Sonuç belirsiz",
    SendStatus.HATA: "Gitmedi",
}
IMAP_STATUS_LABELS = {"bekliyor": "Klasöre ekleniyor", "eklendi": "Gönderilmiş klasöründe", "hata": "Klasöre eklenemedi"}

# Testlerde sahte sunucularla değiştirilir
_dependencies = {
    "smtp_ssl_factory": smtplib.SMTP_SSL,
    "smtp_factory": smtplib.SMTP,
    "imap_factory": imaplib.IMAP4_SSL,
}


def set_dependencies(**overrides):
    # Dış servisleri değiştir (testler için)
    _dependencies.update(overrides)


# ── Hesap ────────────────────────────────────────────────────────────────────

@dataclass
class MailAccount:
    """Çözülmüş hesap bilgisi; yalnızca bellekte yaşar, kaydedilmez ve loglanmaz."""
    from_name: str
    address: str
    user: str
    password: str = field(repr=False)
    smtp_host: str = ""
    smtp_port: int = 465
    imap_host: str = ""
    imap_port: int = 993


def check_account_settings(settings: ProspectSettings) -> List[str]:
    # Hesap ayarlarında eksik ne var? (şifre çözülmeden)
    missing = []
    if not settings.mail_address:
        missing.append("gönderen adresi")
    if not settings.mail_user:
        missing.append("kullanıcı adı")
    if not settings.mail_password_encrypted:
        missing.append("şifre")
    if not settings.smtp_host or not settings.smtp_port:
        missing.append("SMTP sunucusu")
    if not settings.imap_host or not settings.imap_port:
        missing.append("IMAP sunucusu")
    if not crypto.check_encryption_key():
        missing.append("MAIL_ENCRYPTION_KEY")
    return missing


def load_account(settings: ProspectSettings) -> MailAccount:
    # Şifreyi çözerek hesabı hazırla; eksikse EncryptionKeyMissing / ValueError
    missing = check_account_settings(settings)
    if missing:
        raise ValueError("Mail hesabı eksik: " + ", ".join(missing))
    password = crypto.decrypt_secret(settings.mail_password_encrypted)
    return MailAccount(
        from_name=settings.mail_from_name or "", address=settings.mail_address, user=settings.mail_user,
        password=password, smtp_host=settings.smtp_host, smtp_port=int(settings.smtp_port),
        imap_host=settings.imap_host, imap_port=int(settings.imap_port),
    )


def _clean_error(text: str, account: Optional[MailAccount] = None) -> str:
    # Hata metninden şifreyi ayıkla ve kısalt
    text = str(text or "")
    if account and account.password:
        text = text.replace(account.password, "***")
    return text[:500]


# ── Gönderim kontrolleri ─────────────────────────────────────────────────────

def get_local_day_start_utc(now: Optional[datetime] = None) -> datetime:
    # Türkiye saatine göre bugünün başlangıcı (UTC, saat dilimsiz)
    local_now = (now or datetime.now(timezone.utc)).astimezone(LOCAL_TZ)
    start_local = datetime.combine(local_now.date(), time.min, tzinfo=LOCAL_TZ)
    return start_local.astimezone(timezone.utc).replace(tzinfo=None)


def count_sent_today(db: Session, now: Optional[datetime] = None, up_to_id: Optional[int] = None) -> int:
    # Bugün sayılan gönderim sayısı (test gönderimleri dahil: sunucu limiti hepsini sayar)
    query = db.query(OutgoingEmail.id).filter(OutgoingEmail.status.in_(COUNTED_STATUSES),
                                              OutgoingEmail.created_at >= get_local_day_start_utc(now))
    if up_to_id is not None:
        query = query.filter(OutgoingEmail.id <= up_to_id)
    return query.count()


def get_recent_send(db: Session, prospect_id: int, cooldown_days: int,
                    exclude_id: Optional[int] = None) -> Optional[OutgoingEmail]:
    # Son N günde bu firmaya giden (veya gitmiş olabilecek) gerçek mail; test gönderimleri sayılmaz
    if cooldown_days <= 0:
        return None
    since = utcnow() - timedelta(days=cooldown_days)
    query = db.query(OutgoingEmail).filter(
        OutgoingEmail.prospect_id == prospect_id, OutgoingEmail.is_test.is_(False),
        OutgoingEmail.status.in_(COUNTED_STATUSES), OutgoingEmail.created_at >= since)
    if exclude_id is not None:
        query = query.filter(OutgoingEmail.id < exclude_id)
    return query.order_by(OutgoingEmail.created_at.desc()).first()


def lock_key_for(draft_id: int, is_test: bool) -> str:
    # Sürüm başına bir gerçek ve bir test gönderimi (test sonrası aynı sürüm firmaya gönderilebilsin)
    return f"draft:{draft_id}" + (":test" if is_test else "")


def get_draft_send(db: Session, draft_id: int, is_test: bool = False) -> Optional[OutgoingEmail]:
    # Bu taslak sürümünün kilidini tutan gönderim kaydı (gitmedi olanlar hariç)
    return db.query(OutgoingEmail).filter(OutgoingEmail.lock_key == lock_key_for(draft_id, is_test)).first()


@dataclass
class SendCheck:
    """Onay ekranında gösterilen ve gönderimde yeniden yapılan kontrollerin sonucu."""
    blockers: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    needs_reason: bool = False                 # 30 gün kuralı: yazılı gerekçe gerekir
    recent_send: Optional[OutgoingEmail] = None
    contact: Optional[ProspectContact] = None
    delivered_to: Optional[str] = None
    is_test: bool = False
    country_rule: str = CountryRuleValue.UYARI
    sent_today: int = 0
    daily_limit: int = 0
    final_subject: str = ""
    final_body: str = ""

    @property
    def can_send(self) -> bool:
        return not self.blockers


def check_send(db: Session, prospect: Prospect, draft: Optional[EmailDraft],
               settings: ProspectSettings) -> SendCheck:
    # Gönderimi engelleyen ve uyarı gerektiren her şeyi topla (gönderim yapmaz)
    result = SendCheck(daily_limit=settings.daily_limit, is_test=bool(settings.test_mode))
    result.country_rule = get_country_rule(db, prospect.country)

    if draft is None:
        result.blockers.append("Gönderilecek taslak yok.")
    else:
        latest = get_latest_draft(db, prospect.id)
        if latest and latest.id != draft.id:
            result.blockers.append(f"Yalnızca en son sürüm (v{latest.version}) gönderilebilir.")
        existing = get_draft_send(db, draft.id, result.is_test)
        if existing:
            label = SEND_STATUS_LABELS.get(existing.status, existing.status)
            result.blockers.append(f"Bu sürüm için gönderim kaydı var ({label}); aynı sürüm ikinci kez gönderilmez.")
        result.final_subject = (TEST_SUBJECT_PREFIX if result.is_test else "") + draft.subject
        result.final_body = compose_full_body(draft.body, settings.signature or "",
                                              get_optout_line(settings, draft.language))

    in_progress = db.query(OutgoingEmail.id).filter(OutgoingEmail.prospect_id == prospect.id,
                                                    OutgoingEmail.status == SendStatus.GONDERILIYOR).first()
    if in_progress:
        result.blockers.append("Bu firma için süren bir gönderim var; bitmesini bekleyin.")

    contact = next((item for item in prospect.contacts if item.is_primary), None)
    result.contact = contact
    if contact is None:
        result.blockers.append("Birincil mail adresi yok; kartta bir adresi birincil yapın.")
    else:
        if is_blocked(db, contact.email):
            result.blockers.append("Alıcı \"bir daha yazma\" listesinde.")
        if contact.category == "ilgisiz":
            result.warnings.append("Alıcı adresi ilgisiz bir departmana ait görünüyor (İK, basın, KVKK…).")
        if contact.mx_ok is None:
            result.warnings.append("Alıcının MX kaydı kontrol edilemedi.")

    if not check_signature_complete(settings.signature):
        result.blockers.append("İmza tamamlanmamış (Ayarlar → İmza).")
    missing = check_account_settings(settings)
    if missing:
        result.blockers.append("Mail hesabı eksik (Ayarlar → Mail hesabı): " + ", ".join(missing) + ".")
    if result.is_test:
        if not settings.test_address:
            result.blockers.append("Test modu açık ama test adresi yok (Ayarlar → Limitler ve test modu).")
        result.delivered_to = settings.test_address
    else:
        result.delivered_to = contact.email if contact else None

    result.sent_today = count_sent_today(db)
    if result.sent_today >= settings.daily_limit:
        result.blockers.append(f"Günlük gönderim limiti doldu ({result.sent_today}/{settings.daily_limit}).")

    if result.country_rule == CountryRuleValue.ONCE_IZIN and not prospect.consents:
        result.blockers.append("Ülke kuralı \"önce izin\": izin veya mevcut iş ilişkisi kaydı olmadan gönderilemez. "
                               "Telefon, tedarikçi formu veya fuar teması tercih edin; izin alındıysa kartın "
                               "\"Ülke kuralı\" bölümünden kaydedin.")
    elif result.country_rule == CountryRuleValue.UYARI:
        result.warnings.append("Bu ülke için doğrulanmış gönderim kuralı yok; alıcının iş adresi olduğundan emin olun.")

    if not result.is_test:
        result.recent_send = get_recent_send(db, prospect.id, settings.cooldown_days)
        result.needs_reason = result.recent_send is not None
    if prospect.is_competitor:
        result.warnings.append("Firma rakip üretici olarak işaretli.")
    if prospect.status == ProspectStatus.OLUMSUZ:
        result.warnings.append("Firmanın durumu \"Olumsuz\".")
    if prospect.status == ProspectStatus.MUSTERI:
        result.warnings.append("Firma zaten müşteri.")
    return result


# ── Mail oluşturma ───────────────────────────────────────────────────────────

def build_message(email_row: OutgoingEmail, from_name: str) -> bytes:
    # Kayıttan MIME mesajı üret (aynı kayıt hep aynı baytları verir; IMAP'e aynısı eklenir)
    message = EmailMessage(policy=SMTP_POLICY)
    message["From"] = formataddr((from_name or "", email_row.from_address))
    message["To"] = email_row.delivered_to
    message["Subject"] = email_row.subject
    message["Date"] = format_datetime(email_row.created_at.replace(tzinfo=timezone.utc))
    message["Message-ID"] = email_row.message_id
    # Düz metin; izleme pikseli veya bağlantı takibi yok
    message.set_content(email_row.body, charset="utf-8", cte="quoted-printable")
    return message.as_bytes()


def new_message_id(from_address: str) -> str:
    # Gönderen alan adıyla tekil Message-ID
    domain = from_address.rsplit("@", 1)[-1] if "@" in from_address else "localhost"
    return make_msgid(domain=domain)


# ── SMTP ─────────────────────────────────────────────────────────────────────

def smtp_send(account: MailAccount, to_address: str, data: bytes) -> tuple:
    """Maili SMTP ile gönder → (durum, hata metni).

    Bağlantı / giriş aşamasındaki hatalar 'hata'dır (mail kesinlikle gitmedi).
    Sunucunun açık reddi (alıcı, gönderen, veri) 'hata'dır. Veri aşamasındaki
    diğer her sorun (zaman aşımı, kopan bağlantı) 'belirsiz'dir.
    """
    context = ssl.create_default_context()
    server = None
    try:
        if account.smtp_port == 465:
            server = _dependencies["smtp_ssl_factory"](account.smtp_host, account.smtp_port,
                                                       timeout=SMTP_TIMEOUT, context=context)
        else:
            # 465 dışındaki portta STARTTLS zorunlu; şifresiz bağlantıyla gönderilmez
            server = _dependencies["smtp_factory"](account.smtp_host, account.smtp_port, timeout=SMTP_TIMEOUT)
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()
        server.login(account.user, account.password)
    except smtplib.SMTPAuthenticationError:
        _close_smtp(server)
        return SendStatus.HATA, "SMTP girişi reddedildi (kullanıcı adı veya şifre)."
    except (smtplib.SMTPException, OSError, ssl.SSLError) as exc:
        _close_smtp(server)
        return SendStatus.HATA, _clean_error(f"SMTP sunucusuna bağlanılamadı ({type(exc).__name__}).", account)

    try:
        refused = server.sendmail(account.address, [to_address], data)
    except smtplib.SMTPRecipientsRefused:
        _close_smtp(server)
        return SendStatus.HATA, "Sunucu alıcı adresini reddetti."
    except smtplib.SMTPSenderRefused as exc:
        _close_smtp(server)
        return SendStatus.HATA, _clean_error(f"Sunucu gönderen adresini reddetti ({exc.smtp_code}).", account)
    except smtplib.SMTPDataError as exc:
        _close_smtp(server)
        return SendStatus.HATA, _clean_error(f"Sunucu maili reddetti ({exc.smtp_code}).", account)
    except Exception as exc:  # noqa: BLE001 — veri aşamasında ne olduğu bilinmiyor
        _close_smtp(server)
        return SendStatus.BELIRSIZ, _clean_error(
            f"Gönderim sırasında bağlantı sorunu ({type(exc).__name__}); mail gitmiş olabilir.", account)
    _close_smtp(server, quit_first=True)
    if refused:
        return SendStatus.HATA, "Sunucu alıcı adresini reddetti."
    return SendStatus.GONDERILDI, None


def _close_smtp(server, quit_first: bool = False):
    # Bağlantıyı kapat; kapanış hatası sonucu değiştirmez
    if server is None:
        return
    try:
        if quit_first:
            server.quit()
        else:
            server.close()
    except Exception:  # noqa: BLE001
        try:
            server.close()
        except Exception:  # noqa: BLE001
            pass


# ── Gönder ───────────────────────────────────────────────────────────────────

@dataclass
class SendOutcome:
    """Gönder isteğinin sonucu (route bunu ekrana çevirir)."""
    code: str                                  # gonderildi | test | belirsiz | hata | engel | zaten
    email: Optional[OutgoingEmail] = None
    message: str = ""
    queue_imap: bool = False


def send_draft(db: Session, prospect: Prospect, draft: EmailDraft, settings: ProspectSettings,
               user_email: str, contact_id: Optional[int], override_reason: str = "",
               now: Optional[datetime] = None) -> SendOutcome:
    """Onaylanmış taslağı gönder. Kontroller burada yeniden yapılır (ekrana güvenilmez)."""
    check = check_send(db, prospect, draft, settings)
    existing = get_draft_send(db, draft.id, check.is_test)
    if existing:
        return SendOutcome("zaten", existing, "Bu sürüm zaten gönderildi veya gönderiliyor.")
    if not check.can_send:
        return SendOutcome("engel", message=check.blockers[0])
    if check.contact is None or check.contact.id != contact_id:
        return SendOutcome("engel", message="Alıcı onay ekranından sonra değişti; onay ekranını yeniden açın.")
    reason = " ".join((override_reason or "").split())
    if check.needs_reason and len(reason) < MIN_OVERRIDE_REASON:
        return SendOutcome("engel", message=f"Son {settings.cooldown_days} günde bu firmaya mail gitti; "
                                            f"göndermek için en az {MIN_OVERRIDE_REASON} karakterlik gerekçe yazın.")
    try:
        account = load_account(settings)
    except (ValueError, crypto.EncryptionKeyMissing) as exc:
        return SendOutcome("engel", message=str(exc))

    # 1) Kilidi al: aynı sürüm için ikinci satır açılamaz (çift tıklama / tekrar deneme)
    row = OutgoingEmail(
        prospect_id=prospect.id, draft_id=draft.id, lock_key=lock_key_for(draft.id, check.is_test),
        from_address=account.address, to_email=check.contact.email, delivered_to=check.delivered_to,
        subject=check.final_subject, body=check.final_body, message_id=new_message_id(account.address),
        status=SendStatus.GONDERILIYOR, is_test=check.is_test, override_reason=reason or None,
        sent_by=user_email, created_at=now or utcnow(),
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return SendOutcome("zaten", get_draft_send(db, draft.id, check.is_test),
                           "Bu sürüm zaten gönderildi veya gönderiliyor.")

    # 2) Aynı anda gelen iki istek kontrolleri birlikte geçmiş olabilir: sıraya göre yeniden say
    race_message = None
    if count_sent_today(db, up_to_id=row.id) > settings.daily_limit:
        race_message = f"Günlük gönderim limiti doldu ({settings.daily_limit})."
    elif not row.is_test and not row.override_reason and get_recent_send(
            db, prospect.id, settings.cooldown_days, exclude_id=row.id):
        race_message = "Bu firmaya az önce başka bir mail gönderildi; onay ekranını yeniden açın."
    if race_message:
        db.delete(row)
        db.commit()
        return SendOutcome("engel", message=race_message)

    # 3) SMTP
    data = build_message(row, account.from_name)
    status, error = smtp_send(account, row.delivered_to, data)
    row.status = status
    row.error = error
    user = user_email
    if status == SendStatus.GONDERILDI:
        row.sent_at = utcnow()
        row.imap_status = "bekliyor"
        if row.is_test:
            add_event(db, prospect.id, "gonderim",
                      f"Test maili gönderildi → {row.delivered_to} (gerçek alıcı olacaktı: {row.to_email}; "
                      f"v{draft.version}).", user, data={"email_id": row.id, "message_id": row.message_id})
        else:
            _mark_prospect_sent(prospect)
            add_event(db, prospect.id, "gonderim", f"Mail gönderildi → {row.to_email} (v{draft.version}): "
                      f"{row.subject}" + (f" — 30 gün kuralı gerekçesi: {row.override_reason}"
                                          if row.override_reason else ""),
                      user, data={"email_id": row.id, "message_id": row.message_id})
        db.commit()
        return SendOutcome("test" if row.is_test else "gonderildi", row, queue_imap=True)
    if status == SendStatus.BELIRSIZ:
        add_event(db, prospect.id, "gonderim", f"Gönderim sonucu belirsiz → {row.delivered_to}: {error} "
                  "Otomatik tekrar gönderilmez; kontrol edip kartta işaretleyin.", user,
                  data={"email_id": row.id, "message_id": row.message_id})
        db.commit()
        return SendOutcome("belirsiz", row, error)
    # Kesin hata: mail gitmedi, kilit boşaltılır (onayla yeniden gönderilebilir)
    row.lock_key = None
    add_event(db, prospect.id, "gonderim", f"Mail gönderilemedi → {row.delivered_to}: {error}", user,
              data={"email_id": row.id})
    db.commit()
    return SendOutcome("hata", row, error)


def _mark_prospect_sent(prospect: Prospect):
    # Gerçek gönderimden sonra durum ve hatırlatma (hatırlatma yoksa 7 gün sonrası)
    if prospect.status in (ProspectStatus.YENI, ProspectStatus.BILGI_BULUNDU, ProspectStatus.TASLAK_HAZIR):
        prospect.status = ProspectStatus.GONDERILDI
    if prospect.reminder_date is None:
        prospect.reminder_date = get_local_today() + timedelta(days=REMINDER_DAYS)


def resolve_uncertain(db: Session, email_row: OutgoingEmail, went: bool, user_email: str) -> bool:
    # 'Belirsiz' gönderimi kullanıcı kararıyla kapat; False → kayıt belirsiz değil
    if email_row.status != SendStatus.BELIRSIZ:
        return False
    prospect = email_row.prospect
    if went:
        email_row.status = SendStatus.GONDERILDI
        email_row.sent_at = email_row.sent_at or utcnow()
        email_row.imap_status = "bekliyor"
        if not email_row.is_test:
            _mark_prospect_sent(prospect)
        add_event(db, prospect.id, "gonderim", f"Belirsiz gönderim \"gitti\" olarak işaretlendi ({email_row.delivered_to}).",
                  user_email, data={"email_id": email_row.id})
    else:
        email_row.status = SendStatus.HATA
        email_row.lock_key = None
        add_event(db, prospect.id, "gonderim", f"Belirsiz gönderim \"gitmedi\" olarak işaretlendi "
                  f"({email_row.delivered_to}); sürüm yeniden gönderilebilir.", user_email,
                  data={"email_id": email_row.id})
    db.commit()
    return True


def mark_interrupted_sends(session_factory: Optional[Callable[[], Session]] = None) -> int:
    # Açılışta 'gönderiliyor' kalan kayıtları 'belirsiz' yap (süreç SMTP sırasında durmuş olabilir)
    if session_factory is None:
        from ...database import SessionLocal
        session_factory = SessionLocal
    db = session_factory()
    try:
        rows = db.query(OutgoingEmail).filter(OutgoingEmail.status == SendStatus.GONDERILIYOR).all()
        for row in rows:
            row.status = SendStatus.BELIRSIZ
            row.error = "Uygulama gönderim sırasında yeniden başladı; mail gitmiş olabilir."
            add_event(db, row.prospect_id, "gonderim", "Gönderim sırasında uygulama yeniden başladı; sonuç "
                      "belirsiz. Otomatik tekrar gönderilmez; kontrol edip kartta işaretleyin.", None,
                      data={"email_id": row.id})
        db.commit()
        return len(rows)
    except Exception:  # noqa: BLE001 — tablo yoksa açılışı engelleme
        db.rollback()
        logger.warning("Müşteri Bulma: yarım kalan gönderimler işaretlenemedi (tablo yok olabilir).")
        return 0
    finally:
        db.close()


# ── IMAP: Gönderilmiş klasörü ────────────────────────────────────────────────

_LIST_RE = re.compile(r'^\((?P<flags>[^)]*)\)\s+(?P<delim>"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.+)$', re.IGNORECASE)
_SENT_NAMES = ("sent", "sent items", "sent messages", "sent mail", "gönderilmiş öğeler", "gönderilmiş",
               "gonderilmis", "gesendet", "gesendete elemente", "envoyés", "elementos enviados", "posta inviata")


def _decode_list_line(item) -> str:
    # imaplib LIST yanıtı: bytes veya (önek, literal) çifti
    if isinstance(item, tuple):
        prefix, literal = item[0], item[1]
        prefix = re.sub(rb"\{\d+\}$", b"", prefix.rstrip())
        return (prefix + b' "' + literal.replace(b'"', b'\\"') + b'"').decode("utf-8", "replace")
    if isinstance(item, bytes):
        return item.decode("utf-8", "replace")
    return str(item or "")


def _unquote(name: str) -> str:
    # "INBOX.Sent" → INBOX.Sent
    name = name.strip()
    if len(name) >= 2 and name[0] == name[-1] == '"':
        return re.sub(r'\\(.)', r"\1", name[1:-1])
    return name


def parse_folder_list(lines) -> List[dict]:
    # LIST yanıtını [{name, flags, delimiter}] listesine çevir
    folders = []
    for item in lines or []:
        match = _LIST_RE.match(_decode_list_line(item).strip())
        if not match:
            continue
        delimiter = match.group("delim")
        folders.append({
            "name": _unquote(match.group("name")),
            "flags": {flag.lower() for flag in match.group("flags").split()},
            "delimiter": None if delimiter.upper() == "NIL" else _unquote(delimiter),
        })
    return folders


def choose_sent_folder(folders: List[dict]) -> Optional[str]:
    # Önce sunucunun \Sent işareti, sonra bilinen adlar; bulunamazsa None (klasör oluşturulmaz)
    for folder in folders:
        if "\\sent" in folder["flags"] and "\\noselect" not in folder["flags"]:
            return folder["name"]
    for wanted in _SENT_NAMES:
        for folder in folders:
            if "\\noselect" in folder["flags"]:
                continue
            last = folder["name"]
            if folder["delimiter"]:
                last = last.split(folder["delimiter"])[-1]
            if last.strip().lower() == wanted:
                return folder["name"]
    return None


def quote_folder(name: str) -> str:
    # IMAP komutu için klasör adını tırnakla
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _open_imap(account: MailAccount):
    # IMAP SSL bağlantısı aç ve giriş yap
    imap = _dependencies["imap_factory"](account.imap_host, account.imap_port,
                                         ssl_context=ssl.create_default_context(), timeout=IMAP_TIMEOUT)
    imap.login(account.user, account.password)
    return imap


def _close_imap(imap):
    # Oturumu kapat; hata önemsiz
    if imap is None:
        return
    try:
        imap.logout()
    except Exception:  # noqa: BLE001
        pass


def discover_sent_folder(imap) -> Optional[str]:
    # Sunucudaki klasörlerden Gönderilmiş'i bul
    status, lines = imap.list()
    if status != "OK":
        return None
    return choose_sent_folder(parse_folder_list(lines))


def append_to_sent(db: Session, email_row: OutgoingEmail, settings: ProspectSettings) -> tuple:
    """Gönderilen maili Gönderilmiş klasörüne ekle → (başarılı mı, mesaj).

    Önce aynı Message-ID klasörde var mı bakılır; varsa tekrar eklenmez (tekrar
    denemede çift kopya olmasın). Maili yeniden GÖNDERMEZ.
    """
    account = load_account(settings)
    imap = None
    try:
        imap = _open_imap(account)
        folder = settings.sent_folder
        if folder:
            status, _ = imap.select(quote_folder(folder), readonly=True)
            if status != "OK":
                folder = None
        if not folder:
            folder = discover_sent_folder(imap)
            if not folder:
                return False, "Sunucuda Gönderilmiş klasörü bulunamadı (klasör otomatik oluşturulmaz)."
            settings.sent_folder = folder
            status, _ = imap.select(quote_folder(folder), readonly=True)
            if status != "OK":
                return False, f"Gönderilmiş klasörü açılamadı: {folder}"
        status, found = imap.search(None, "HEADER", "Message-ID", quote_folder(email_row.message_id))
        if status == "OK" and found and found[0] and found[0].split():
            return True, folder
        sent_at = (email_row.sent_at or email_row.created_at).replace(tzinfo=timezone.utc)
        status, response = imap.append(quote_folder(folder), "(\\Seen)", imaplib.Time2Internaldate(sent_at),
                                       build_message(email_row, account.from_name))
        if status != "OK":
            return False, _clean_error(f"Sunucu klasöre eklemeyi reddetti: {response!r}", account)
        return True, folder
    except imaplib.IMAP4.error as exc:
        return False, _clean_error(f"IMAP hatası: {exc}", account)
    except (OSError, ssl.SSLError) as exc:
        return False, _clean_error(f"IMAP sunucusuna bağlanılamadı ({type(exc).__name__}).", account)
    finally:
        _close_imap(imap)


def run_imap_append(email_id: int, session_factory: Optional[Callable[[], Session]] = None):
    # Arka planda Gönderilmiş klasörüne ekle; sonucu kayda yaz
    if session_factory is None:
        from ...database import SessionLocal
        session_factory = SessionLocal
    db = session_factory()
    try:
        row = db.get(OutgoingEmail, email_id)
        if not row or row.status != SendStatus.GONDERILDI or row.imap_status == "eklendi":
            return
        from .settings_service import get_settings
        settings = get_settings(db)
        row.imap_attempts = (row.imap_attempts or 0) + 1
        try:
            ok, detail = append_to_sent(db, row, settings)
        except (ValueError, crypto.EncryptionKeyMissing) as exc:
            ok, detail = False, str(exc)
        except Exception:  # noqa: BLE001 — beklenmeyen hata maili gönderilmemiş yapmaz
            logger.exception("Müşteri Bulma: IMAP ekleme hatası (gönderim #%s)", email_id)
            ok, detail = False, "Beklenmeyen IMAP hatası; ayrıntı sunucu logunda."
        if ok:
            row.imap_status, row.imap_folder, row.imap_error = "eklendi", detail, None
            if row.imap_attempts > 1:
                add_event(db, row.prospect_id, "gonderim", f"Gönderilmiş klasörüne eklendi ({detail}).", None,
                          data={"email_id": row.id})
        else:
            row.imap_status, row.imap_error = "hata", detail
            add_event(db, row.prospect_id, "gonderim", f"Mail gönderildi ama Gönderilmiş klasörüne eklenemedi: "
                      f"{detail}", None, data={"email_id": row.id})
        db.commit()
    finally:
        db.close()


def check_connection(settings: ProspectSettings) -> List[tuple]:
    # Ayarlar ekranı: SMTP ve IMAP girişini dene, Gönderilmiş klasörünü bul (mail göndermez)
    results = []
    try:
        account = load_account(settings)
    except (ValueError, crypto.EncryptionKeyMissing) as exc:
        return [("hata", str(exc))]
    server = None
    try:
        if account.smtp_port == 465:
            server = _dependencies["smtp_ssl_factory"](account.smtp_host, account.smtp_port,
                                                       timeout=SMTP_TIMEOUT, context=ssl.create_default_context())
        else:
            server = _dependencies["smtp_factory"](account.smtp_host, account.smtp_port, timeout=SMTP_TIMEOUT)
            server.ehlo()
            server.starttls(context=ssl.create_default_context())
            server.ehlo()
        server.login(account.user, account.password)
        results.append(("ok", f"SMTP girişi başarılı ({account.smtp_host}:{account.smtp_port})."))
    except smtplib.SMTPAuthenticationError:
        results.append(("hata", "SMTP girişi reddedildi (kullanıcı adı veya şifre)."))
    except (smtplib.SMTPException, OSError, ssl.SSLError) as exc:
        results.append(("hata", _clean_error(f"SMTP sunucusuna bağlanılamadı ({type(exc).__name__}).", account)))
    finally:
        _close_smtp(server, quit_first=True)
    imap = None
    try:
        imap = _open_imap(account)
        results.append(("ok", f"IMAP girişi başarılı ({account.imap_host}:{account.imap_port})."))
        folder = discover_sent_folder(imap)
        if folder:
            settings.sent_folder = folder
            results.append(("ok", f"Gönderilmiş klasörü bulundu: {folder}"))
        else:
            results.append(("hata", "Gönderilmiş klasörü bulunamadı."))
    except imaplib.IMAP4.error as exc:
        results.append(("hata", _clean_error(f"IMAP girişi başarısız: {exc}", account)))
    except (OSError, ssl.SSLError) as exc:
        results.append(("hata", _clean_error(f"IMAP sunucusuna bağlanılamadı ({type(exc).__name__}).", account)))
    finally:
        _close_imap(imap)
    return results
