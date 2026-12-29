from sqlalchemy import Column, Integer, String, Text, DateTime, Float, ForeignKey, UniqueConstraint, Boolean
from sqlalchemy.orm import relationship
from datetime import datetime
from .database import Base
from sqlalchemy.sql import func

SUPPORTED_LANGS = ["en", "tr", "de", "fr", "ar", "ru", "es"]
DEFAULT_LANG    = "en"


class User(Base):
    __tablename__ = "users"
    id            = Column(Integer, primary_key=True)
    email         = Column(String, unique=True)
    password      = Column(String)
    role          = Column(String)
    is_superadmin = Column(Boolean, default=False)
    permissions   = Column(Text, default="[]")  # JSON: ["urunler", "musteriler", ...]

    def get_permissions(self) -> list:
        """İzin listesini JSON'dan çözer."""
        import json
        try:
            return json.loads(self.permissions or "[]")
        except Exception:
            return []

    def has_permission(self, perm: str) -> bool:
        """Superadmin her şeye erişir; diğerleri izin listesine göre."""
        if self.is_superadmin:
            return True
        return perm in self.get_permissions()


class Product(Base):
    __tablename__ = "products"

    id               = Column(Integer, primary_key=True, index=True)
    category         = Column(String)
    unit_price       = Column(Float)
    stock            = Column(Integer)
    barcode          = Column(String)
    rating           = Column(Float, default=5.0)
    image            = Column(String)
    product_video    = Column(String)
    loading_video    = Column(String)
    msds             = Column(String)
    tds              = Column(String)
    analysis_doc     = Column(String)
    quality_doc      = Column(String)
    export_countries = Column(String)
    slug             = Column(String, unique=True, index=True)

    # Lojistik
    pieces_per_box         = Column(Integer, default=1)
    boxes_per_pallet       = Column(Integer, default=1)
    min_pallet_order       = Column(Integer, default=1)
    pallets_20ft           = Column(Integer, default=10)
    pallets_40ft           = Column(Integer, default=20)
    discount_1_pallet      = Column(Float, default=0.0)
    discount_2_pallet      = Column(Float, default=0.0)
    discount_3_pallet      = Column(Float, default=0.0)
    discount_4_pallet      = Column(Float, default=0.0)
    discount_5_plus_pallet = Column(Float, default=0.0)

    # Kullanıcı değerlendirme sayısı (ProductRating tablosundan hesaplanır)
    rating_count = Column(Integer, default=0)

    # Son güncelleme tarihi — sitemap lastmod ve cache invalidation için
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    translations = relationship(
        "ProductTranslation",
        back_populates="product",
        cascade="all, delete-orphan"
    )
    ratings = relationship(
        "ProductRating",
        back_populates="product",
        cascade="all, delete-orphan"
    )

    def get_translation(self, lang: str) -> "ProductTranslation":
        for t in self.translations:
            if t.lang == lang:
                return t
        for t in self.translations:
            if t.lang == DEFAULT_LANG:
                return t
        return self.translations[0] if self.translations else None


    def get_slug_for(self, lang: str) -> str:
        """Dile özgü slug: once translation.slug, yoksa Product.slug (EN fallback)."""
        t = self.get_translation(lang)
        if t and t.slug:
            return t.slug
        return self.slug or ""

    def calculate_discounted_price(self, pallets):
        tiers = [
            (5, self.discount_5_plus_pallet),
            (4, self.discount_4_pallet),
            (3, self.discount_3_pallet),
            (2, self.discount_2_pallet),
            (1, self.discount_1_pallet),
        ]
        for limit, disc in tiers:
            if pallets >= limit:
                return disc or 0.0
        return 0.0


class ProductTranslation(Base):
    __tablename__ = "product_translations"
    __table_args__ = (
        UniqueConstraint("product_id", "lang", name="uq_product_lang"),
    )

    id                = Column(Integer, primary_key=True, index=True)
    product_id        = Column(Integer, ForeignKey("products.id"), nullable=False)
    lang              = Column(String(5), nullable=False)
    name              = Column(String, nullable=False)
    slug              = Column(String, nullable=True, index=True)  # Dile özgü SEO slug
    short_description = Column(String)
    long_description  = Column(Text)
    meta_title        = Column(String)
    meta_description  = Column(String)
    faq_json          = Column(Text, nullable=True)  # JSON: [{"q": "...", "a": "..."}]

    product = relationship("Product", back_populates="translations")


class ProductRating(Base):
    """Tarayıcı başına bir kez oy kullanılan ürün değerlendirmesi."""
    __tablename__ = "product_ratings"
    __table_args__ = (
        UniqueConstraint("product_id", "browser_id", name="uq_rating_product_browser"),
    )

    id         = Column(Integer, primary_key=True, index=True)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="CASCADE"), nullable=False)
    # Tarayıcıya özgü UUID — localStorage'da saklanır, sunucuya gönderilir
    browser_id = Column(String, nullable=False)
    # 1–5 arası tam sayı puan
    rating     = Column(Integer, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    product = relationship("Product", back_populates="ratings")


class QuoteRequest(Base):
    __tablename__ = "quote_requests"
    id                = Column(Integer, primary_key=True, index=True)
    company_name      = Column(String, nullable=False)
    contact_person    = Column(String, nullable=False)
    email             = Column(String, nullable=False)
    phone             = Column(String, nullable=True)
    country           = Column(String, nullable=True)
    total_price       = Column(Float, nullable=False)
    currency          = Column(String, default="USD")
    cart_data         = Column(Text, nullable=False)
    created_at        = Column(DateTime(timezone=True), server_default=func.now())
    # Okundu/okunmadı takibi
    is_read           = Column(Boolean, default=False)
    # Son iletişim tarihi — listeleme sıralaması için
    last_contacted_at = Column(DateTime, nullable=True)

    messages = relationship(
        "RequestMessage",
        back_populates="request",
        cascade="all, delete-orphan",
    )
    attachments = relationship(
        "RequestAttachment",
        back_populates="request",
        cascade="all, delete-orphan",
        foreign_keys="RequestAttachment.request_id",
    )


class RequestMessage(Base):
    """Talep konuşma geçmişi — mail, whatsapp veya dahili not."""
    __tablename__ = "request_messages"

    id          = Column(Integer, primary_key=True, index=True)
    request_id  = Column(Integer, ForeignKey("quote_requests.id", ondelete="CASCADE"), nullable=False)
    # Kanal: email | whatsapp | note
    channel     = Column(String(20), nullable=False)
    # Yön: outgoing (admin→müşteri) | incoming (müşteri→admin)
    direction   = Column(String(20), nullable=False, default="outgoing")
    content     = Column(Text, nullable=False)
    admin_name  = Column(String, nullable=True)
    created_at  = Column(DateTime, default=datetime.utcnow)
    # Geçmiş import için dış kaynak ID (IMAP Message-ID veya WA message key); duplicate önler
    external_id = Column(String(255), nullable=True, index=True)

    request     = relationship("QuoteRequest", back_populates="messages")
    attachments = relationship(
        "RequestAttachment",
        back_populates="message",
        cascade="save-update, merge",
        foreign_keys="RequestAttachment.message_id",
    )


class RequestAttachment(Base):
    """Talep mesajına bağlı dosya ekleri (görsel, video, belge)."""
    __tablename__ = "request_attachments"

    id                = Column(Integer, primary_key=True, index=True)
    request_id        = Column(Integer, ForeignKey("quote_requests.id", ondelete="CASCADE"), nullable=False)
    # message_id: mesaja bağlıysa dolu; doğrudan talebe eklendiyse NULL
    message_id        = Column(Integer, ForeignKey("request_messages.id", ondelete="SET NULL"), nullable=True)
    # URL yolu: /static/upload/requests/{id}/filename.jpg
    file_path         = Column(String, nullable=False)
    original_filename = Column(String, nullable=False)
    # image | video | audio | document
    file_type         = Column(String(20), nullable=False)
    mime_type         = Column(String(100), nullable=True)
    file_size         = Column(Integer, nullable=True)
    created_at        = Column(DateTime, default=datetime.utcnow)

    request = relationship("QuoteRequest", back_populates="attachments", foreign_keys=[request_id])
    message = relationship("RequestMessage", back_populates="attachments", foreign_keys=[message_id])


class Message(Base):
    __tablename__ = "messages"
    id         = Column(Integer, primary_key=True)
    sender     = Column(String)
    content    = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)


class Customer(Base):
    __tablename__ = "customers"
    id             = Column(Integer, primary_key=True)
    name           = Column(String)
    country        = Column(String)
    email          = Column(String, nullable=True)
    phone          = Column(String, nullable=True)
    contact_person = Column(String, nullable=True)
    notes          = Column(String, nullable=True)
    created_at     = Column(DateTime, default=datetime.utcnow)


class Supplier(Base):
    __tablename__ = "suppliers"
    id              = Column(Integer, primary_key=True)
    name            = Column(String, nullable=False)
    contact_person  = Column(String, nullable=True)
    email           = Column(String, nullable=True)
    phone           = Column(String, nullable=True)
    tax_id          = Column(String, nullable=True)
    billing_address = Column(String, nullable=True)
    city            = Column(String, nullable=True)
    district        = Column(String, nullable=True)
    notes           = Column(String, nullable=True)
    created_at      = Column(DateTime, default=datetime.utcnow)


class Lead(Base):
    __tablename__ = "leads"
    id                    = Column(Integer, primary_key=True)
    country               = Column(String)
    converted_to_customer = Column(Integer, default=0)
    created_at            = Column(DateTime, default=datetime.utcnow)


class Order(Base):
    __tablename__ = "orders"
    id         = Column(Integer, primary_key=True)
    product_id = Column(Integer)
    quantity   = Column(Integer)
    created_at = Column(DateTime, default=datetime.utcnow)


class FinanceTransaction(Base):
    __tablename__ = "finance"
    id            = Column(Integer, primary_key=True)
    # "income" (gelir) veya "expense" (gider)
    type          = Column(String, nullable=False)
    amount        = Column(Float, nullable=False)
    currency      = Column(String, default="TRY")
    description   = Column(String, nullable=True)
    reference_no  = Column(String, nullable=True)    # fatura/fiş no
    # Kategori: kira, maaş, hammadde, satış, kargo, diğer...
    category      = Column(String, nullable=True)
    # Hesap kaynağı: "official" (şirket hesabı) veya "personal" (şahsi hesap/elden)
    account_source  = Column(String, default="official", nullable=False)
    # Transfer kayıtları
    is_transfer      = Column(Integer, default=0)
    transfer_pair_id = Column(Integer, nullable=True)
    # İlişkili taraf (biri dolu olur, diğeri boş)
    customer_id   = Column(Integer, ForeignKey("customers.id", ondelete="SET NULL"), nullable=True)
    supplier_id   = Column(Integer, ForeignKey("suppliers.id", ondelete="SET NULL"), nullable=True)
    # Tarih (manuel girilebilir, default = kayıt anı)
    transaction_date = Column(DateTime, default=datetime.utcnow)
    created_at    = Column(DateTime, default=datetime.utcnow)

    customer = relationship("Customer", foreign_keys=[customer_id])
    supplier = relationship("Supplier", foreign_keys=[supplier_id])


class AccountTransaction(Base):
    """
    Cari Hesap Hareketi - Müşteri ve Tedarikçilerle olan borç/alacak takibi
    """
    __tablename__ = "account_transactions"
    id               = Column(Integer, primary_key=True)
    # "debit" (borç - bize borçları) veya "credit" (alacak - bizim borçlarımız)
    type             = Column(String, nullable=False)
    amount           = Column(Float, nullable=False)
    currency         = Column(String, default="USD")
    description      = Column(String, nullable=True)  # ürün/hizmet açıklaması
    reference_no     = Column(String, nullable=True)  # fatura no
    # İlişkili taraf (biri dolu olur)
    customer_id      = Column(Integer, ForeignKey("customers.id", ondelete="CASCADE"), nullable=True)
    supplier_id      = Column(Integer, ForeignKey("suppliers.id", ondelete="CASCADE"), nullable=True)
    # Finans kaydıyla ilişkilendirme (opsiyonel - ödeme yapıldığında)
    finance_transaction_id = Column(Integer, ForeignKey("finance.id", ondelete="SET NULL"), nullable=True)
    transaction_date = Column(DateTime, default=datetime.utcnow)
    created_at       = Column(DateTime, default=datetime.utcnow)

    customer = relationship("Customer", foreign_keys=[customer_id], backref="account_transactions")
    supplier = relationship("Supplier", foreign_keys=[supplier_id], backref="account_transactions")
    finance_transaction = relationship("FinanceTransaction", foreign_keys=[finance_transaction_id])


# ─────────────────────────────────────────────────────────────────────
# CMS — Sayfalar, FAQ ve Site Ayarları
# ─────────────────────────────────────────────────────────────────────

class Page(Base):
    """
    Site sayfaları (anasayfa, hakkımızda, iletişim, vb.)
    slug: her dil için ayrı slug PageTranslation.slug üzerinden tutulur;
    bu alan EN için master slug'dır.
    """
    __tablename__ = "pages"

    id             = Column(Integer, primary_key=True, index=True)
    slug           = Column(String, unique=True, index=True, nullable=False)  # EN master slug
    template       = Column(String, default="page_generic.html")              # hangi Jinja2 şablonu
    is_published   = Column(Integer, default=1)                               # 1=yayında, 0=taslak
    sort_order     = Column(Integer, default=0)
    show_in_nav    = Column(Integer, default=0)                               # navbar'da göster
    # Landing page şablonları için paylaşılan görseller / config (JSON blob)
    shared_content = Column(Text, nullable=True)
    created_at     = Column(DateTime, default=datetime.utcnow)
    updated_at     = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def get_shared(self) -> dict:
        """shared_content JSON'unu dict olarak döner."""
        import json
        if self.shared_content:
            try:
                return json.loads(self.shared_content)
            except Exception:
                return {}
        return {}

    def set_shared(self, d: dict):
        """shared_content'i JSON olarak saklar."""
        import json
        from sqlalchemy.orm.attributes import flag_modified
        self.shared_content = json.dumps(d, ensure_ascii=False)
        flag_modified(self, "shared_content")

    translations = relationship(
        "PageTranslation",
        back_populates="page",
        cascade="all, delete-orphan",
    )
    faqs = relationship(
        "FaqItem",
        back_populates="page",
        cascade="all, delete-orphan",
        order_by="FaqItem.sort_order",
    )

    def get_translation(self, lang: str) -> "PageTranslation":
        for t in self.translations:
            if t.lang == lang:
                return t
        for t in self.translations:
            if t.lang == DEFAULT_LANG:
                return t
        return self.translations[0] if self.translations else None

    def get_slug_for(self, lang: str) -> str:
        t = self.get_translation(lang)
        if t and t.slug:
            return t.slug
        return self.slug or ""


class PageTranslation(Base):
    """Her sayfa × dil kombinasyonu için içerik ve SEO alanları."""
    __tablename__ = "page_translations"
    __table_args__ = (
        UniqueConstraint("page_id", "lang", name="uq_page_lang"),
    )

    id               = Column(Integer, primary_key=True, index=True)
    page_id          = Column(Integer, ForeignKey("pages.id"), nullable=False)
    lang             = Column(String(5), nullable=False)
    slug             = Column(String, nullable=True, index=True)   # dile özgü SEO slug
    title            = Column(String, nullable=False, default="")
    body             = Column(Text, nullable=True)                  # HTML içerik (generic sayfa)
    # Landing page bölüm içerikleri (JSON blob) — generic sayfalar bunu kullanmaz
    content          = Column(Text, nullable=True)
    meta_title       = Column(String, nullable=True)
    meta_description = Column(String, nullable=True)
    og_title         = Column(String, nullable=True)
    og_description   = Column(String, nullable=True)

    page = relationship("Page", back_populates="translations")

    def get_content(self) -> dict:
        """content JSON'unu dict olarak döner."""
        import json
        if self.content:
            try:
                return json.loads(self.content)
            except Exception:
                return {}
        return {}

    def set_content(self, d: dict):
        """content'i JSON olarak saklar."""
        import json
        from sqlalchemy.orm.attributes import flag_modified
        self.content = json.dumps(d, ensure_ascii=False)
        flag_modified(self, "content")


class FaqItem(Base):
    """Sayfa başına, dil başına SSS sorusu."""
    __tablename__ = "faq_items"
    __table_args__ = (
        UniqueConstraint("page_id", "lang", "sort_order", name="uq_faq_page_lang_order"),
    )

    id         = Column(Integer, primary_key=True, index=True)
    page_id    = Column(Integer, ForeignKey("pages.id"), nullable=False)
    lang       = Column(String(5), nullable=False)
    question   = Column(String, nullable=False)
    answer     = Column(Text, nullable=False)
    sort_order = Column(Integer, default=0)

    page = relationship("Page", back_populates="faqs")


# ─────────────────────────────────────────────────────────────────────
# KATEGORİ CMS — Kategori sayfaları için içerik, SEO ve FAQ
# ─────────────────────────────────────────────────────────────────────

class CategoryContent(Base):
    """
    Her ürün kategorisi için CMS içeriği.
    category_key: CATEGORY_LABELS'daki Türkçe anahtar (ör. "Genel Temizlik")
    category_slug: URL'de kullanılan slug (ör. "genel-temizlik")
    """
    __tablename__ = "category_contents"

    id            = Column(Integer, primary_key=True, index=True)
    category_key  = Column(String, unique=True, index=True, nullable=False)
    category_slug = Column(String, unique=True, index=True, nullable=False)
    is_published  = Column(Integer, default=1)
    sort_order    = Column(Integer, default=0)
    created_at    = Column(DateTime, default=datetime.utcnow)
    updated_at    = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    translations = relationship(
        "CategoryTranslation",
        back_populates="category",
        cascade="all, delete-orphan",
    )
    faqs = relationship(
        "CategoryFaq",
        back_populates="category",
        cascade="all, delete-orphan",
        order_by="CategoryFaq.sort_order",
    )

    def get_translation(self, lang: str) -> "CategoryTranslation":
        for t in self.translations:
            if t.lang == lang:
                return t
        for t in self.translations:
            if t.lang == "en":
                return t
        return self.translations[0] if self.translations else None


class CategoryTranslation(Base):
    """Her kategori × dil için içerik ve SEO."""
    __tablename__ = "category_translations"
    __table_args__ = (
        UniqueConstraint("category_id", "lang", name="uq_cat_lang"),
    )

    id               = Column(Integer, primary_key=True, index=True)
    category_id      = Column(Integer, ForeignKey("category_contents.id"), nullable=False)
    lang             = Column(String(5), nullable=False)
    title            = Column(String, nullable=True)
    intro            = Column(Text, nullable=True)   # Kısa giriş metni (hero altı)
    body             = Column(Text, nullable=True)   # Uzun HTML içerik (ürün listesi altı)
    meta_title       = Column(String, nullable=True)
    meta_description = Column(String, nullable=True)
    og_title         = Column(String, nullable=True)
    og_description   = Column(String, nullable=True)

    category = relationship("CategoryContent", back_populates="translations")


class CategoryFaq(Base):
    """Kategori başına, dil başına SSS sorusu."""
    __tablename__ = "category_faqs"
    __table_args__ = (
        UniqueConstraint("category_id", "lang", "sort_order", name="uq_catfaq_lang_order"),
    )

    id          = Column(Integer, primary_key=True, index=True)
    category_id = Column(Integer, ForeignKey("category_contents.id"), nullable=False)
    lang        = Column(String(5), nullable=False)
    question    = Column(String, nullable=False)
    answer      = Column(Text, nullable=False)
    sort_order  = Column(Integer, default=0)

    category = relationship("CategoryContent", back_populates="faqs")


# ─────────────────────────────────────────────────────────────────────
# ANASAYFA CMS — Her dil için anasayfa içeriği (JSON blob)
# ─────────────────────────────────────────────────────────────────────

class HomepageContent(Base):
    """
    Dil başına anasayfa içerik deposu.
    data: Tüm bölümlerin JSON olarak tutulduğu tek alan.
    """
    __tablename__ = "homepage_contents"

    id         = Column(Integer, primary_key=True, index=True)
    lang       = Column(String(5), unique=True, nullable=False, index=True)
    data       = Column(Text, nullable=True)       # JSON blob
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def get_data(self) -> dict:
        import json
        if self.data:
            try:
                return json.loads(self.data)
            except Exception:
                return {}
        return {}

    def set_data(self, d: dict):
        import json
        from sqlalchemy.orm.attributes import flag_modified
        self.data = json.dumps(d, ensure_ascii=False)
        flag_modified(self, "data")   # SQLAlchemy'ye Text alanının değiştiğini bildir


# ─────────────────────────────────────────────────────────────────────
# HİZMET SAYFASI CMS — slug × dil başına içerik (JSON blob)
# ─────────────────────────────────────────────────────────────────────

class ServicePageContent(Base):
    """
    Hizmet sayfaları (deterjan, kozmetik, parfüm) için içerik deposu.
    slug: Sayfa anahtarı (ör. "deterjan", "kozmetik", "parfum")
    lang: Dil kodu (ör. "tr", "en", "de")
    data: Tüm bölümlerin JSON olarak tutulduğu tek alan.
    """
    __tablename__ = "service_page_contents"
    __table_args__ = (
        UniqueConstraint("slug", "lang", name="uq_service_page_slug_lang"),
    )

    id         = Column(Integer, primary_key=True, index=True)
    slug       = Column(String(32), nullable=False, index=True)
    lang       = Column(String(5),  nullable=False, index=True)
    data       = Column(Text, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def get_data(self) -> dict:
        import json
        if self.data:
            try:
                return json.loads(self.data)
            except Exception:
                return {}
        return {}

    def set_data(self, d: dict):
        import json
        from sqlalchemy.orm.attributes import flag_modified
        self.data = json.dumps(d, ensure_ascii=False)
        flag_modified(self, "data")


class SiteSettings(Base):
    """
    Tek satır site ayarları (singleton tablo).
    id her zaman 1'dir.
    """
    __tablename__ = "site_settings"

    id                 = Column(Integer, primary_key=True, default=1)
    site_name          = Column(String, default="Heni")
    logo_url           = Column(String, nullable=True)
    logo_white_url     = Column(String, nullable=True)   # Koyu header (scroll) için beyaz logo
    favicon_url        = Column(String, nullable=True)
    contact_email      = Column(String, nullable=True)
    contact_phone      = Column(String, nullable=True)
    contact_address    = Column(String, nullable=True)
    social_linkedin    = Column(String, nullable=True)
    social_instagram   = Column(String, nullable=True)
    social_twitter     = Column(String, nullable=True)
    social_whatsapp    = Column(String, nullable=True)
    seo_title_template = Column(String, nullable=True)
    seo_description    = Column(String, nullable=True)
    analytics_code     = Column(Text, nullable=True)
    custom_css         = Column(Text, nullable=True)
    # Footer (anasayfa alt bilgi alanı)
    footer_description   = Column(Text, nullable=True)
    footer_copyright_lead = Column(String, nullable=True)  # Ana telif metni: "© 2024 Heni. All rights reserved."
    footer_copyright     = Column(String, nullable=True)   # Son ek: "| Industrial Manufacturing Excellence"
    footer_columns       = Column(Text, nullable=True)    # JSON: [{"title":"Company","links":[{"label":"About Us","url":"#about"},...]}, ...]
    footer_bg_image_url  = Column(String, nullable=True)
    i18n                 = Column(Text, nullable=True)   # JSON: {"en":{...},"tr":{...},...} — dil bazlı metinler
    default_og_image     = Column(String, nullable=True)  # Tüm sayfalar için fallback OG görseli (mutlak veya göreli URL)
    # Sertifika logoları — footer güven bandı (PNG/SVG beyaz versiyon yüklenebilir)
    cert_logo_iso9001_url  = Column(String, nullable=True)
    cert_logo_iso14001_url = Column(String, nullable=True)
    cert_logo_iso45001_url = Column(String, nullable=True)
    cert_logo_gmp_url      = Column(String, nullable=True)
    cert_logo_ce_url       = Column(String, nullable=True)
    cert_logo_fda_url      = Column(String, nullable=True)
    cert_logo_vegan_url    = Column(String, nullable=True)
    # Her dil için showroom sayfası meta başlık/açıklama — JSON: {"en":{"title":"...","description":"..."},...}
    showroom_i18n_meta     = Column(Text, nullable=True)
    # SMTP mail gönderim ayarları
    smtp_host          = Column(String, nullable=True)
    smtp_port          = Column(Integer, nullable=True, default=587)
    smtp_user          = Column(String, nullable=True)
    smtp_password      = Column(String, nullable=True)
    smtp_from_email    = Column(String, nullable=True)
    # Evolution API (WhatsApp) entegrasyon ayarları
    evolution_api_url  = Column(String, nullable=True)
    evolution_api_key  = Column(String, nullable=True)
    evolution_instance = Column(String, nullable=True)
    # IMAP gelen kutusu ayarları (müşteri email cevaplarını otomatik çekmek için)
    imap_host          = Column(String, nullable=True)
    imap_port          = Column(Integer, nullable=True, default=993)
    imap_user          = Column(String, nullable=True)
    imap_password      = Column(String, nullable=True)
    # CRM'in kendi URL'si — Evolution API webhook kaydında kullanılır
    crm_base_url       = Column(String, nullable=True)
    # Proforma PDF'inde satıcı imzası — bir kez yüklenir, tüm proformalarda kullanılır
    seller_signature_url = Column(String, nullable=True)
    updated_at         = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def get_footer_columns(self):
        """Footer sütunlarını JSON'dan listeye çevirir (legacy tek dil)."""
        import json
        if self.footer_columns:
            try:
                return json.loads(self.footer_columns)
            except Exception:
                pass
        return []

    def get_i18n_data(self):
        """i18n JSON'unu dict olarak döner."""
        import json
        if self.i18n:
            try:
                return json.loads(self.i18n)
            except Exception:
                pass
        return {}


# ─────────────────────────────────────────────────────────────────────
# STOK YÖNETİMİ — Ham madde ve malzeme stok takibi
# ─────────────────────────────────────────────────────────────────────

class StockItem(Base):
    """
    Stok kalemi — ham madde, ambalaj, sarf malzemesi vb.
    quantity: Mevcut stok miktarı (float, sarf edildikçe azalır)
    """
    __tablename__ = "stock_items"

    id         = Column(Integer, primary_key=True, index=True)
    name       = Column(String, nullable=False)          # Kalem adı (ör. SLES)
    unit       = Column(String, nullable=False)          # Birim (ör. kg, litre, adet)
    quantity   = Column(Float, nullable=False, default=0.0)  # Mevcut stok
    unit_price = Column(Float, nullable=True)            # Birim fiyat
    currency   = Column(String, default="USD")           # Para birimi
    category   = Column(String, nullable=True)           # Kategori (ör. hammadde, ambalaj)
    notes      = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    consumptions = relationship(
        "StockConsumption",
        back_populates="stock_item",
        cascade="all, delete-orphan",
        order_by="StockConsumption.created_at.desc()",
    )


class StockConsumption(Base):
    """
    Sarf kaydı — hangi stok kaleminden ne kadar kullanıldığı.
    Stok miktarı bu kayıt üzerinden düşülür.
    """
    __tablename__ = "stock_consumptions"

    id            = Column(Integer, primary_key=True, index=True)
    stock_item_id = Column(Integer, ForeignKey("stock_items.id", ondelete="CASCADE"), nullable=False)
    quantity_used = Column(Float, nullable=False)        # Kullanılan miktar
    note          = Column(String, nullable=True)        # Açıklama (ör. "Ocak üretimi")
    created_at    = Column(DateTime, default=datetime.utcnow)

    stock_item = relationship("StockItem", back_populates="consumptions")


# ─────────────────────────────────────────────────────────────────────
# WEB PUSH ABONELİKLERİ — restart'ta silinmemesi için DB'de saklanır
# ─────────────────────────────────────────────────────────────────────

class PushSubscription(Base):
    """Web Push abonelik kaydı (VAPID). Uygulama yeniden başlasa bile silinmez."""
    __tablename__ = "push_subscriptions"

    id         = Column(Integer, primary_key=True, index=True)
    endpoint   = Column(Text, unique=True, nullable=False)
    p256dh     = Column(Text, nullable=False)
    auth       = Column(Text, nullable=False)
    created_at = Column(DateTime, server_default=func.now())


# ─────────────────────────────────────────────────────────────────────
# FİYATLANDIRMA MOTORU — 3 aşamalı maliyet ve satış fiyatı hesaplama
# ─────────────────────────────────────────────────────────────────────

class PricingProduct(Base):
    """
    Fiyatlandırma sistemine özel ürün tanımı.
    Mevcut Product tablosundan bağımsızdır; formülasyon ve maliyet takibine yöneliktir.
    """
    __tablename__ = "pricing_products"

    id           = Column(Integer, primary_key=True, index=True)
    name         = Column(String, nullable=False)        # Ürün adı (title case)
    notes        = Column(String, nullable=True)
    created_at   = Column(DateTime, default=datetime.utcnow)
    updated_at   = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    formula_items     = relationship(
        "FormulaItem",
        back_populates="pricing_product",
        cascade="all, delete-orphan",
    )
    finished_products = relationship(
        "FinishedProduct",
        back_populates="pricing_product",
        cascade="all, delete-orphan",
    )


class FormulaItem(Base):
    """
    Formül satırı — bir PricingProduct için hangi StockItem'dan kaç kg/ton kullanılacağı.
    kg_per_ton: 1 ton ürün üretimi için gereken miktar (kg cinsinden).
    Toplam formül ağırlığı ~1000 kg olmalıdır.
    """
    __tablename__ = "formula_items"

    id                 = Column(Integer, primary_key=True, index=True)
    pricing_product_id = Column(Integer, ForeignKey("pricing_products.id", ondelete="CASCADE"), nullable=False)
    stock_item_id      = Column(Integer, ForeignKey("stock_items.id", ondelete="RESTRICT"), nullable=False)
    kg_per_ton         = Column(Float, nullable=False, default=0.0)  # ton başına kg miktarı
    created_at         = Column(DateTime, default=datetime.utcnow)

    pricing_product = relationship("PricingProduct", back_populates="formula_items")
    stock_item      = relationship("StockItem")


class FinishedProduct(Base):
    """
    Ambalajlı son ürün — belirli hacimde (litre) paketlenmiş PricingProduct.
    Aşama 2 hesaplamasının çıktısıdır.
    """
    __tablename__ = "finished_products"

    id                 = Column(Integer, primary_key=True, index=True)
    pricing_product_id = Column(Integer, ForeignKey("pricing_products.id", ondelete="CASCADE"), nullable=False)
    volume_liters      = Column(Float, nullable=False)   # Ambalaj hacmi (litre)
    label              = Column(String, nullable=True)   # Görüntülenecek etiket (ör. "5L")
    created_at         = Column(DateTime, default=datetime.utcnow)
    updated_at         = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    pricing_product  = relationship("PricingProduct", back_populates="finished_products")
    packaging_items  = relationship(
        "PackagingItem",
        back_populates="finished_product",
        cascade="all, delete-orphan",
    )
    pricing_results  = relationship(
        "PricingResult",
        back_populates="finished_product",
        cascade="all, delete-orphan",
    )


class PackagingItem(Base):
    """
    Ambalaj bileşeni — FinishedProduct için kullanılan ambalaj malzemesi.
    component_type: şişe, kapak, etiket, koli, bant, streç
    units_per_box: kolide kaç adet olduğu (koli bileşeni için maliyet paylaştırma).
    quantity_per_unit: birim başına kullanım miktarı (genellikle 1.0).
    """
    __tablename__ = "packaging_items"

    id                  = Column(Integer, primary_key=True, index=True)
    finished_product_id = Column(Integer, ForeignKey("finished_products.id", ondelete="CASCADE"), nullable=False)
    stock_item_id       = Column(Integer, ForeignKey("stock_items.id", ondelete="RESTRICT"), nullable=False)
    component_type      = Column(String, nullable=False)   # sise, kapak, etiket, koli, bant, strec
    quantity_per_unit   = Column(Float, nullable=False, default=1.0)  # birim ürün başına adet
    units_per_box       = Column(Integer, nullable=True)   # koli bileşeni için: kolide kaç adet
    created_at          = Column(DateTime, default=datetime.utcnow)

    finished_product = relationship("FinishedProduct", back_populates="packaging_items")
    stock_item       = relationship("StockItem")


class PricingResult(Base):
    """
    Nihai fiyat snapshot'ı — hesaplama anındaki tüm maliyet detaylarını JSON olarak saklar.
    Dinamik yeniden hesaplama için is_snapshot=True, güncel hesap için recalculate butonu kullanılır.
    """
    __tablename__ = "pricing_results"

    id                  = Column(Integer, primary_key=True, index=True)
    finished_product_id = Column(Integer, ForeignKey("finished_products.id", ondelete="CASCADE"), nullable=False)
    # Maliyet kırılımı
    internal_cost_per_ton = Column(Float, nullable=True)  # Aşama 1 çıktısı (USD/ton)
    raw_material_cost     = Column(Float, nullable=True)  # Birim ürün ham madde maliyeti
    packaging_cost        = Column(Float, nullable=True)  # Birim ürün ambalaj maliyeti
    total_unit_cost       = Column(Float, nullable=True)  # Aşama 2 çıktısı (USD/birim)
    overhead_rate         = Column(Float, default=0.20)   # Genel gider oranı
    profit_rate           = Column(Float, default=0.25)   # Kâr marjı oranı
    final_price           = Column(Float, nullable=True)  # Aşama 3 çıktısı (USD/birim)
    # Detaylı kırılım JSON olarak saklanır
    breakdown_json        = Column(Text, nullable=True)
    calculated_at         = Column(DateTime, default=datetime.utcnow)

    finished_product = relationship("FinishedProduct", back_populates="pricing_results")

    def get_breakdown(self) -> dict:
        """breakdown_json'u dict olarak döner."""
        import json
        if self.breakdown_json:
            try:
                return json.loads(self.breakdown_json)
            except Exception:
                return {}
        return {}

    def set_breakdown(self, d: dict):
        """breakdown'ı JSON olarak saklar."""
        import json
        self.breakdown_json = json.dumps(d, ensure_ascii=False)


# ─────────────────────────────────────────────────────────────────────
# PROFORMA INVOICE — Uluslararası B2B proforma fatura sistemi
# ─────────────────────────────────────────────────────────────────────

class ProformaCompany(Base):
    """Proformayı düzenleyen satıcı firma (Heni / Aden): kimlik, banka, logo ve imza."""
    __tablename__ = "proforma_companies"

    id             = Column(Integer, primary_key=True, index=True)
    code           = Column(String(20), unique=True, nullable=False, index=True)  # heni | aden
    short_name     = Column(String, nullable=False)   # Logo yoksa başlıkta görünür
    legal_name     = Column(String, nullable=False)
    account_name   = Column(String, nullable=True)    # Banka hesap adı
    address        = Column(Text,   nullable=True)
    city_line      = Column(String, nullable=True)    # İmza kutusundaki şehir / ülke
    tax_office     = Column(String, nullable=True)
    tax_number     = Column(String, nullable=True)
    phone          = Column(String, nullable=True)
    mobile         = Column(String, nullable=True)
    email          = Column(String, nullable=True)
    website        = Column(String, nullable=True)
    reply_to_email = Column(String, nullable=True)    # Müşteri yanıtlarının gideceği adres
    pi_prefix      = Column(String(20), nullable=False)  # PI → PI-2026-001
    logo_url       = Column(String, nullable=True)
    signature_url  = Column(String, nullable=True)
    bank_accounts  = Column(Text, nullable=True)      # JSON: {"USD": {"name","iban","swift"}}
    updated_at     = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def get_bank_accounts(self) -> dict:
        """Para birimine göre banka hesaplarını döner."""
        import json
        try:
            return json.loads(self.bank_accounts or "{}")
        except ValueError:
            return {}


class ProformaInvoice(Base):
    """
    Proforma fatura başlık bilgileri.
    revision_number: İlk oluşturmada 1, her revizyon sonrası artar.
    parent_id: Revize edilmiş proformanın orijinal kaydı (NULL ise ilk versiyon).
    status: draft | sent | revised | accepted | rejected
    """
    __tablename__ = "proforma_invoices"

    id               = Column(Integer, primary_key=True, index=True)
    pi_number        = Column(String, unique=True, nullable=False, index=True)  # ör. PI-2026-001
    # Proformayı düzenleyen firma (ProformaCompany.code)
    company_code     = Column(String(20), nullable=False, default="heni", server_default="heni")

    # Belge meta
    issue_date       = Column(String, nullable=False)   # ör. 26.05.2026
    validity_days    = Column(Integer, default=15)
    incoterm         = Column(String, nullable=True)    # FOB / EXW / CIF
    currency         = Column(String, default="USD")

    # Alıcı bilgileri
    buyer_company    = Column(String, nullable=True)
    buyer_country    = Column(String, nullable=True)
    buyer_address    = Column(Text,   nullable=True)
    buyer_contact    = Column(String, nullable=True)
    buyer_phone      = Column(String, nullable=True)
    buyer_email      = Column(String, nullable=True)

    # Sevkiyat bilgileri
    loading_port     = Column(String, nullable=True)
    destination_port = Column(String, nullable=True)
    delivery_time    = Column(String, nullable=True)    # ör. 21 Working Days
    payment_term     = Column(String, nullable=True)    # ör. 50% Advance – 50% Before Shipment

    # Nakliye & banka
    freight_cost     = Column(Float, default=0.0)
    bank_name        = Column(String, nullable=True)
    bank_iban        = Column(String, nullable=True)
    bank_swift       = Column(String, nullable=True)

    # Özel notlar / şartlar (Terms & Conditions override)
    notes            = Column(Text, nullable=True)

    # Revizyon takibi
    revision_number  = Column(Integer, default=1)
    parent_id        = Column(Integer, ForeignKey("proforma_invoices.id"), nullable=True)

    # Durum
    status           = Column(String, default="draft")  # draft | sent | revised | accepted | rejected
    sent_at          = Column(DateTime, nullable=True)
    created_at       = Column(DateTime, default=datetime.utcnow)
    updated_at       = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    created_by       = Column(Integer, ForeignKey("users.id"), nullable=True)

    items     = relationship("ProformaItem", back_populates="invoice", cascade="all, delete-orphan", order_by="ProformaItem.line_number")
    # Kendine referans: parent → çocuklar (revizyon zincirleme)
    revisions = relationship(
        "ProformaInvoice",
        foreign_keys="ProformaInvoice.parent_id",
        primaryjoin="ProformaInvoice.id == foreign(ProformaInvoice.parent_id)",
    )

    @property
    def subtotal(self) -> float:
        """Tüm kalemlerin toplamı (nakliye hariç)."""
        return sum(item.total for item in self.items)

    @property
    def grand_total(self) -> float:
        """Nakliye dahil genel toplam."""
        return self.subtotal + (self.freight_cost or 0.0)

    @property
    def status_label(self) -> str:
        """Durum etiketini Türkçe döner."""
        return {
            "draft":    "Taslak",
            "sent":     "Gönderildi",
            "revised":  "Revize Edildi",
            "accepted": "Kabul Edildi",
            "rejected": "Reddedildi",
        }.get(self.status, self.status)


class ProformaItem(Base):
    """Proforma fatura satır kalemi."""
    __tablename__ = "proforma_items"

    id                  = Column(Integer, primary_key=True, index=True)
    invoice_id          = Column(Integer, ForeignKey("proforma_invoices.id", ondelete="CASCADE"), nullable=False)
    line_number         = Column(Integer, nullable=False, default=1)
    product_description = Column(String, nullable=False)
    packaging           = Column(String, nullable=True)   # ör. 5L Bottle
    quantity            = Column(Float,  nullable=False, default=0.0)
    quantity_unit       = Column(String, default="PCS")
    unit_price          = Column(Float,  nullable=False, default=0.0)
    total               = Column(Float,  nullable=False, default=0.0)  # quantity × unit_price

    invoice = relationship("ProformaInvoice", back_populates="items")


class IndexingQueue(Base):
    """Google Search Console Indexing API gönderim kuyruğu."""
    __tablename__ = "indexing_queue"

    id         = Column(Integer, primary_key=True, index=True)
    url        = Column(String, nullable=False)
    action     = Column(String, default="URL_UPDATED")  # URL_UPDATED veya URL_DELETED
    status     = Column(String, default="pending")      # pending | sent | failed
    created_at = Column(DateTime, default=datetime.utcnow)
    sent_at    = Column(DateTime, nullable=True)
    error_msg  = Column(String, nullable=True)