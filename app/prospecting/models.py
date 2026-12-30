"""Müşteri Bulma modülünün tabloları.

Tüm tarih alanları saat dilimi olmadan UTC tutulur (projenin geri kalanıyla aynı).
customers tablosuna bağlanan prospects.customer_id kolonunun yabancı anahtarı
migration'da tanımlıdır; ORM tarafında ayrı metadata olduğu için düz Integer'dır.
"""
from datetime import datetime, timezone

from sqlalchemy import (
    JSON, Boolean, Column, Date, DateTime, ForeignKey, Integer, String, Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from .db import ProspectBase


def utcnow() -> datetime:
    # Saat dilimsiz UTC zaman damgası döndür
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ── Sabit değer kümeleri (DB'de düz string; yeni değer migration gerektirmez) ──

class ProspectStatus:
    YENI = "yeni"
    BILGI_BULUNDU = "bilgi_bulundu"
    TASLAK_HAZIR = "taslak_hazir"
    GONDERILDI = "gonderildi"
    CEVAP_GELDI = "cevap_geldi"
    GORUSULUYOR = "gorusuluyor"
    MUSTERI = "musteri"
    OLUMSUZ = "olumsuz"


STATUS_LABELS = {
    ProspectStatus.YENI: "Yeni",
    ProspectStatus.BILGI_BULUNDU: "Bilgi bulundu",
    ProspectStatus.TASLAK_HAZIR: "Taslak hazır",
    ProspectStatus.GONDERILDI: "Gönderildi",
    ProspectStatus.CEVAP_GELDI: "Cevap geldi",
    ProspectStatus.GORUSULUYOR: "Görüşülüyor",
    ProspectStatus.MUSTERI: "Müşteri",
    ProspectStatus.OLUMSUZ: "Olumsuz",
}

COMPANY_TYPE_LABELS = {
    "zincir_market": "Zincir market",
    "toptanci": "Toptancı",
    "distributor": "Distribütör",
    "uretici": "Üretici (rakip)",
    "diger": "Diğer",
    "bilinmiyor": "Bilinmiyor",
}


class CountryRuleValue:
    SERBEST = "serbest"
    UYARI = "uyari"
    ONCE_IZIN = "once_izin"


COUNTRY_RULE_LABELS = {
    CountryRuleValue.SERBEST: "Serbest",
    CountryRuleValue.UYARI: "Uyarı",
    CountryRuleValue.ONCE_IZIN: "Önce izin",
}


class SendStatus:
    GONDERILIYOR = "gonderiliyor"   # Kilit alındı, SMTP sürüyor
    GONDERILDI = "gonderildi"
    BELIRSIZ = "belirsiz"           # SMTP sonucu bilinmiyor; otomatik tekrar YOK
    HATA = "hata"                   # Sunucu açıkça reddetti; mail gitmedi


class JobStatus:
    BEKLIYOR = "bekliyor"
    CALISIYOR = "calisiyor"
    TAMAM = "tamam"
    HATA = "hata"
    YARIDA_KALDI = "yarida_kaldi"   # Uygulama yeniden başlarken çalışıyordu


# ── Tablolar ──────────────────────────────────────────────────────────────────

class Prospect(ProspectBase):
    """Aday firma. Mükerrer kontrolü domain, yoksa name_normalized + country ile yapılır."""
    __tablename__ = "prospects"

    id = Column(Integer, primary_key=True)
    name = Column(String(300), nullable=False)
    name_normalized = Column(String(300), nullable=False, index=True)
    country = Column(String(2), nullable=False, index=True)      # ISO 3166-1 alpha-2
    address = Column(Text, nullable=True)
    city = Column(String(200), nullable=True)
    website = Column(String(500), nullable=True)
    domain = Column(String(255), nullable=True, index=True)       # www'suz, küçük harf
    phone = Column(String(100), nullable=True)
    note = Column(Text, nullable=True)

    status = Column(String(30), nullable=False, default=ProspectStatus.YENI, index=True)
    # Puan kodla hesaplanır; dökümü score_breakdown'da saklanır
    score = Column(Integer, nullable=True, index=True)
    score_breakdown = Column(JSON, nullable=True)
    company_type = Column(String(30), nullable=True, index=True)
    is_competitor = Column(Boolean, nullable=False, default=False)

    supplier_form_url = Column(String(1000), nullable=True)
    supplier_form_found_on = Column(String(1000), nullable=True)

    reminder_date = Column(Date, nullable=True, index=True)
    customer_id = Column(Integer, nullable=True)                  # customers.id (FK migration'da)
    source = Column(String(30), nullable=False, default="elle")   # elle | excel | csv | arama

    created_by = Column(String(255), nullable=True)
    created_at = Column(DateTime, nullable=False, default=utcnow)
    updated_at = Column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)
    info_found_at = Column(DateTime, nullable=True)
    scored_at = Column(DateTime, nullable=True)

    contacts = relationship("ProspectContact", back_populates="prospect",
                            cascade="all, delete-orphan", order_by="ProspectContact.priority")
    pages = relationship("ProspectPage", back_populates="prospect", cascade="all, delete-orphan")
    findings = relationship("ProspectFinding", back_populates="prospect", cascade="all, delete-orphan")
    drafts = relationship("EmailDraft", back_populates="prospect", cascade="all, delete-orphan",
                          order_by="EmailDraft.version")
    emails = relationship("OutgoingEmail", back_populates="prospect", cascade="all, delete-orphan",
                          order_by="OutgoingEmail.created_at")
    events = relationship("ProspectEvent", back_populates="prospect", cascade="all, delete-orphan",
                          order_by="ProspectEvent.created_at")
    consents = relationship("ConsentRecord", back_populates="prospect", cascade="all, delete-orphan")


class ProspectContact(ProspectBase):
    """Bulunan veya elle eklenen mail adresi. Tahmin edilmiş adres burada yer almaz."""
    __tablename__ = "prospect_contacts"

    id = Column(Integer, primary_key=True)
    prospect_id = Column(Integer, ForeignKey("prospects.id", ondelete="CASCADE"), nullable=False, index=True)
    email = Column(String(320), nullable=False)
    # satin_alma_kisi | satin_alma_departman | genel | kisi | diger | ilgisiz (services/emails.py)
    category = Column(String(30), nullable=False, default="diger")
    priority = Column(Integer, nullable=False, default=9)        # küçük = öncelikli
    person_name = Column(String(200), nullable=True)
    person_title = Column(String(200), nullable=True)
    source_url = Column(String(1000), nullable=True)             # elle eklenende boş olabilir
    found_at = Column(DateTime, nullable=False, default=utcnow)
    is_manual = Column(Boolean, nullable=False, default=False)
    mx_ok = Column(Boolean, nullable=True)
    is_primary = Column(Boolean, nullable=False, default=False)

    prospect = relationship("Prospect", back_populates="contacts")

    __table_args__ = (UniqueConstraint("prospect_id", "email", name="uq_prospect_contact_email"),)


class ProspectPage(ProspectBase):
    """Taranan sayfanın düz metni. Alıntı doğrulaması bu metin üzerinden yapılır."""
    __tablename__ = "prospect_pages"

    id = Column(Integer, primary_key=True)
    prospect_id = Column(Integer, ForeignKey("prospects.id", ondelete="CASCADE"), nullable=False, index=True)
    url = Column(String(1000), nullable=False)
    page_kind = Column(String(30), nullable=True)                # ana | iletisim | kunye | tedarikci | hakkimizda | markalar
    title = Column(String(500), nullable=True)
    text = Column(Text, nullable=True)
    status_code = Column(Integer, nullable=True)
    fetched_at = Column(DateTime, nullable=False, default=utcnow)

    prospect = relationship("Prospect", back_populates="pages")


class ProspectFinding(ProspectBase):
    """Modelin bir tespiti. Kaynak URL + alıntı kodla doğrulanmadıysa verified=False."""
    __tablename__ = "prospect_findings"

    id = Column(Integer, primary_key=True)
    prospect_id = Column(Integer, ForeignKey("prospects.id", ondelete="CASCADE"), nullable=False, index=True)
    # sells_capsules | has_private_label | shelf_brands | company_type | size
    key = Column(String(50), nullable=False)
    value = Column(JSON, nullable=True)
    source_url = Column(String(1000), nullable=True)
    quote = Column(Text, nullable=True)
    verified = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, nullable=False, default=utcnow)

    prospect = relationship("Prospect", back_populates="findings")


class EmailDraft(ProspectBase):
    """Mail taslağı sürümü. Her düzenleme veya yeniden yazdırma yeni sürüm açar."""
    __tablename__ = "prospect_email_drafts"

    id = Column(Integer, primary_key=True)
    prospect_id = Column(Integer, ForeignKey("prospects.id", ondelete="CASCADE"), nullable=False, index=True)
    version = Column(Integer, nullable=False)
    language = Column(String(10), nullable=False)
    offer_type = Column(String(20), nullable=False)              # ice_fresh | private_label | ikisi
    subject = Column(String(500), nullable=False)
    body = Column(Text, nullable=False)                          # imza ve çıkış cümlesi hariç gövde
    subject_tr = Column(String(500), nullable=True)              # Türkçe çeviri (yalnızca gösterim)
    body_tr = Column(Text, nullable=True)                        # Türkçe çeviri (yalnızca gösterim)
    ask_type = Column(String(20), nullable=True)                 # otomatik | fiyat_listesi | numune | dogru_kisi
    model = Column(String(100), nullable=True)                   # taslağı yazan model (elle ise boş)
    used_findings = Column(JSON, nullable=True)                  # [{finding_id, key, source_url, quote}]
    instruction = Column(Text, nullable=True)                    # "daha kısa" gibi yeniden yazma notu
    origin = Column(String(20), nullable=False, default="ai")    # ai | elle | geri_al
    created_by = Column(String(255), nullable=True)
    created_at = Column(DateTime, nullable=False, default=utcnow)

    prospect = relationship("Prospect", back_populates="drafts")

    __table_args__ = (UniqueConstraint("prospect_id", "version", name="uq_draft_version"),)


class OutgoingEmail(ProspectBase):
    """Gönderim kaydı.

    lock_key tekil kilittir ("draft:<id>", test gönderiminde "draft:<id>:test"): aynı
    taslak sürümü için aynı modda ikinci bir satır açılamaz, yani çift tıklama veya tekrar deneme ikinci maili göndermez. Kilit yalnızca
    mailin kesinlikle gitmediği durumda (status=hata) boşaltılır; 'belirsiz' kilidi tutar.
    """
    __tablename__ = "prospect_outgoing_emails"

    id = Column(Integer, primary_key=True)
    prospect_id = Column(Integer, ForeignKey("prospects.id", ondelete="CASCADE"), nullable=False, index=True)
    draft_id = Column(Integer, ForeignKey("prospect_email_drafts.id", ondelete="SET NULL"), nullable=True, index=True)
    lock_key = Column(String(64), nullable=True, unique=True)
    from_address = Column(String(320), nullable=True)
    to_email = Column(String(320), nullable=False)               # firmanın adresi
    delivered_to = Column(String(320), nullable=False)           # test modunda test adresi
    subject = Column(String(500), nullable=False)
    body = Column(Text, nullable=False)                          # imzalı son hali
    message_id = Column(String(255), nullable=False, unique=True)
    status = Column(String(20), nullable=False, default=SendStatus.GONDERILIYOR, index=True)
    error = Column(Text, nullable=True)
    imap_status = Column(String(20), nullable=True)              # bekliyor | eklendi | hata (test/belirsizde boş)
    imap_error = Column(Text, nullable=True)
    imap_folder = Column(String(255), nullable=True)
    imap_attempts = Column(Integer, nullable=False, default=0)
    is_test = Column(Boolean, nullable=False, default=False)
    override_reason = Column(Text, nullable=True)                # 30 gün kuralı aşıldıysa gerekçe
    sent_by = Column(String(255), nullable=True)
    created_at = Column(DateTime, nullable=False, default=utcnow, index=True)
    sent_at = Column(DateTime, nullable=True)

    prospect = relationship("Prospect", back_populates="emails")


class ProspectEvent(ProspectBase):
    """Firma kartı zaman çizelgesi: kim, ne zaman, ne yaptı."""
    __tablename__ = "prospect_events"

    id = Column(Integer, primary_key=True)
    prospect_id = Column(Integer, ForeignKey("prospects.id", ondelete="CASCADE"), nullable=False, index=True)
    kind = Column(String(30), nullable=False)
    summary = Column(Text, nullable=False)
    data = Column(JSON, nullable=True)
    user_email = Column(String(255), nullable=True)
    created_at = Column(DateTime, nullable=False, default=utcnow)

    prospect = relationship("Prospect", back_populates="events")


class DoNotContact(ProspectBase):
    """"Bir daha yazma" listesi. Adres değil yalnızca SHA-256 hash'i saklanır."""
    __tablename__ = "prospect_do_not_contact"

    id = Column(Integer, primary_key=True)
    email_hash = Column(String(64), nullable=False, unique=True)
    reason = Column(String(200), nullable=True)
    created_by = Column(String(255), nullable=True)
    created_at = Column(DateTime, nullable=False, default=utcnow)


class CountryRule(ProspectBase):
    """Ülke gönderim kuralı. Tabloda olmayan ülke 'uyarı' sayılır."""
    __tablename__ = "prospect_country_rules"

    country = Column(String(2), primary_key=True)
    rule = Column(String(20), nullable=False)
    note = Column(Text, nullable=True)
    updated_by = Column(String(255), nullable=True)
    updated_at = Column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class ConsentRecord(ProspectBase):
    """'Önce izin' ülkelerinde gönderimi açan izin / mevcut iş ilişkisi kaydı."""
    __tablename__ = "prospect_consents"

    id = Column(Integer, primary_key=True)
    prospect_id = Column(Integer, ForeignKey("prospects.id", ondelete="CASCADE"), nullable=False, index=True)
    kind = Column(String(30), nullable=False)                    # izin | mevcut_iliski
    record_date = Column(Date, nullable=False)
    description = Column(Text, nullable=False)
    created_by = Column(String(255), nullable=True)
    created_at = Column(DateTime, nullable=False, default=utcnow)

    prospect = relationship("Prospect", back_populates="consents")


class ProspectJob(ProspectBase):
    """Arka plan işi (bilgi bulma, puanlama, taslak). İlerleme ekrandan sorgulanır."""
    __tablename__ = "prospect_jobs"

    id = Column(Integer, primary_key=True)
    prospect_id = Column(Integer, ForeignKey("prospects.id", ondelete="CASCADE"), nullable=True, index=True)
    kind = Column(String(30), nullable=False)
    status = Column(String(20), nullable=False, default=JobStatus.BEKLIYOR, index=True)
    progress = Column(Integer, nullable=False, default=0)        # 0-100
    message = Column(Text, nullable=True)
    params = Column(JSON, nullable=True)
    result = Column(JSON, nullable=True)
    created_by = Column(String(255), nullable=True)
    created_at = Column(DateTime, nullable=False, default=utcnow)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)


class ImportBatch(ProspectBase):
    """Yüklenen dosyanın ayrıştırılmış satırları; sütun eşleme ve önizleme için."""
    __tablename__ = "prospect_import_batches"

    id = Column(Integer, primary_key=True)
    filename = Column(String(300), nullable=False)
    headers = Column(JSON, nullable=False)
    rows = Column(JSON, nullable=False)
    mapping = Column(JSON, nullable=True)
    status = Column(String(20), nullable=False, default="yuklendi")   # yuklendi | aktarildi
    result = Column(JSON, nullable=True)
    created_by = Column(String(255), nullable=True)
    created_at = Column(DateTime, nullable=False, default=utcnow)


class ProspectSettings(ProspectBase):
    """Modül ayarları; tek satır. Mail şifresi yalnızca şifreli olarak tutulur."""
    __tablename__ = "prospect_settings"

    id = Column(Integer, primary_key=True)
    company_card = Column(JSON, nullable=False)                  # [{key, label, value}]
    forbidden_claims = Column(Text, nullable=True)
    signature = Column(Text, nullable=True)
    optout_lines = Column(JSON, nullable=True)                   # {dil: cümle}
    score_weights = Column(JSON, nullable=False)
    daily_limit = Column(Integer, nullable=False, default=20)
    cooldown_days = Column(Integer, nullable=False, default=30)

    test_mode = Column(Boolean, nullable=False, default=True)
    test_address = Column(String(320), nullable=True)

    mail_from_name = Column(String(200), nullable=True)
    mail_address = Column(String(320), nullable=True)
    mail_user = Column(String(320), nullable=True)
    mail_password_encrypted = Column(Text, nullable=True)
    smtp_host = Column(String(255), nullable=True)
    smtp_port = Column(Integer, nullable=True)
    imap_host = Column(String(255), nullable=True)
    imap_port = Column(Integer, nullable=True)
    sent_folder = Column(String(255), nullable=True)             # sunucudan bulunur, önbellek

    updated_by = Column(String(255), nullable=True)
    updated_at = Column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)
