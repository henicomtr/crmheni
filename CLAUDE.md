# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Bu dosya, Claude Code'un bu repoda çalışırken uyması gereken kuralları ve proje rehberini içerir.

---

## Projeyi Çalıştırma

```bash
# Sanal ortamı etkinleştir
source venv/Scripts/activate  # Windows (bash)

# Geliştirme sunucusunu başlat
uvicorn app.main:app --reload

# Belirli host/port ile çalıştır
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

Bu projede build adımı ve linting konfigürasyonu yoktur. Testler Müşteri Bulma modülü ve proforma firma seçimi için vardır (`pytest`, bkz. aşağıda).

---

## Proje Özeti

**HENİ CRM**, güzellik ve temizlik ürünleri sektörüne yönelik çok dilli B2B e-ticaret/CRM platformudur.
**Stack:** FastAPI + SQLAlchemy + Jinja2 + SQLite (→ PostgreSQL geçişi planlanıyor)
**Geliştirici:** Tek kişi (solo proje)
**Desteklenen Diller:** EN, TR, DE, FR, AR, RU, ES

---

## Mimari Genel Bakış

### Modül Düzeni

**Route dosyaları:**
- `app/routes_admin.py` — Admin panel route'ları (~93KB, JWT ile korumalı, izin sistemi var)
- `app/routes_showroom.py` — Müşterilere açık public showroom route'ları (~72KB)
- `app/routes_pricing.py` — İç fiyatlandırma motoru (`/esk/pricing/*`); `pricing` izni gerektirir
- `app/routes_feeds.py` — Google Merchant Center XML feed endpoint'leri (her dil için ayrı)
- `app/routes_push.py` — Web Push / VAPID push notification endpoint'leri
- `app/routes_webhook.py` — Webhook endpoint'leri

**Servis katmanı (`app/services/`):**
- `currency_service.py` — TCMB XML feed, 1 saatlik cache, fallback kurlar; `LANG_CURRENCY`, `convert()`, `get_rates()` export eder
- `pricing_service.py` — 3 aşamalı iç maliyet hesaplama (hammadde → yarı mamul → nihai ürün); tüm maliyetler USD cinsinden

**Yardımcı modüller:**
- `app/main.py` — FastAPI başlatma, tüm router'ları bağlama, DB tablo oluşturma + kolon migrasyonu, varsayılan veri seed
- `app/models.py` — Tüm SQLAlchemy ORM modelleri
- `app/auth.py` — JWT token oluşturma/doğrulama, bcrypt şifre hash
- `app/config.py` — Ürün kategorileri (`CATEGORIES`), konteyner sabitleri (`PALLETS_PER_20FT=13`, `PALLETS_PER_40FT=24`), `SECRET_KEY`; `.env` ile yapılandırılır
- `app/lang.py` — Dil tespiti ve URL yönlendirme (şu an devre dışı — bkz. aşağıdaki not)
- `app/image_optimizer.py` — PIL tabanlı görsel optimizasyon; WebP dönüşümü + srcset (sm/md/lg) üretimi
- `app/database.py` — SQLAlchemy engine, `SessionLocal`, `Base`

**Şablonlar:**
- `templates/` — Jinja2 HTML şablonları
- `templates/partials/` — `site_header.html`, `site_footer.html`, `media_picker_modal.html`
- `templates/base.html` — Public sayfa temel şablonu
- `templates/admin_layout.html` — Admin panel temel şablonu

### Çok Dilli Sistem

`LangMiddleware` şu an **devre dışı**; dil rotaları `routes_showroom.py` içinde manuel tanımlıdır:
- `/` → EN, `/tr` → TR, `/de` → DE, `/fr` → FR
- Ürün detay: `/product/{slug}` (EN), `/tr/urun/{slug}` (TR), `/de/produkt/{slug}` (DE), `/fr/produit/{slug}` (FR)

Dil tespiti: URL prefix → cookie → Accept-Language header → varsayılan EN.
Döviz eşlemesi: EN→USD, TR→TRY, DE/FR/RU/ES/AR→EUR.

### Veritabanı

SQLite (`heni.db`). Tablolar startup'ta `Base.metadata.create_all()` ile oluşturulur.
Kolon migrasyonları `main.py` içinde `inspect(engine)` ile mevcut kolonlar kontrol edilerek ham `ALTER TABLE` ile yapılır.

**⚠️ Önemli:** PostgreSQL'e geçiş planlanmaktadır. Yeni yazılan kodlar bu geçişe uyumlu olmalıdır:
- SQLite'a özgü sözdizimi (`PRAGMA`, `AUTOINCREMENT`) kullanma.
- Genel SQLAlchemy ORM pattern'larına sadık kal.

**Ana tablolar:**
- `products`, `product_translations` — çok dilli ürünler; palet bazlı indirim kademeleri (1–5+ palet)
- `customers`, `suppliers` — iş bağlantıları
- `quote_requests`, `request_messages`, `request_attachments` — B2B talep formu + konuşma geçmişi
- `finance`, `account_transactions` — finans ve cari hesap takibi
- `pages`, `page_translations`, `faq_items` — CMS (generic + landing page şablonları)
- `category_contents`, `category_translations`, `category_faqs` — kategori bazlı CMS
- `homepage_contents` — JSON tabanlı anasayfa editör blokları
- `site_settings` — tekil satır; logo, sosyal linkler, analitik kodu, özel CSS, sertifika logoları
- **Fiyatlandırma motoru:** `stock_items`, `pricing_products`, `formula_items`, `finished_products`, `packaging_items`, `pricing_results`
- `push_subscriptions` — Web Push VAPID abone kayıtları
- `product_ratings` — tarayıcı başına bir kez oy (browser_id ile deduplicate)
- `service_page_contents` — hizmet sayfaları için JSON içerik blokları

### Kimlik Doğrulama ve İzin Sistemi

JWT tabanlı admin kimlik doğrulama. Token'lar HTTP-only cookie'de saklanır.
`User.is_superadmin=True` olan kullanıcı her şeye erişir. Diğer kullanıcılar `User.permissions` (JSON liste) ile kontrol edilir.
İzin anahtarları: `urunler`, `musteriler`, `talepler`, `finans`, `pricing`, `ayarlar`, vb.
Varsayılan admin bilgileri, kullanıcı yoksa `main.py` içinde seed edilir.

### Temel Pattern'lar

- Her route dosyası DB erişimi için `db: Session = Depends(get_db)` alır.
- Admin route'ları her handler başında JWT cookie doğrular ve `user.has_permission(...)` ile izin kontrol eder.
- Ürün fiyatlandırması 5 palet-miktar kademesi kullanır (1, 2, 3, 4, 5+ palet); `Product.calculate_discounted_price(pallets)` metodu kullanılır.
- `Product.get_translation(lang)` ve `Product.get_slug_for(lang)` EN fallback'i otomatik uygular — tüm dil erişimleri bu metodlar üzerinden yapılmalıdır.
- `HomepageContent` satırları esnek anasayfa bölümü düzenleme için JSON blob saklar.
- `SiteSettings` her zaman `.first()` ile çekilen tek satırdır.
- Görsel upload'larında `image_optimizer.py` çağrılır; `static/upload/` altına WebP + srcset versiyonları yazılır.
- Push notification'lar `routes_push.py` üzerinden; ENV değişkenleri: `VAPID_PRIVATE_KEY`, `VAPID_PUBLIC_KEY`, `VAPID_CLAIMS_EMAIL`.

### Proforma firmaları (Heni / Aden)

Her proforma `company_code` ile bir `ProformaCompany` kaydına bağlıdır. Unvan, banka, logo ve imza bu kayıttan gelir;
şablona veya koda firma bilgisi yazma. Yönetim: `/esk/proformalar/firmalar` (izin `site_ayarlari`).
- `app/services/proforma_company_service.py`: tablo/kolon ekleme, ilk kayıtlar (var olan kayda dokunmaz), IBAN/SWIFT kontrolü, görsel yükleme.
- Numara sırası firmaya özeldir (`pi_prefix`: `PI-2026-001`, `PI-ADEN-2026-001`). Firma yalnızca taslakta değişir.
- Firmanın o para biriminde hesabı yoksa alan boş kalır; `get_send_problems()` hatalı veya diğer firmaya ait IBAN'la gönderimi engeller.

### Müşteri Bulma ve Mail modülü (`app/prospecting/`)

İhracat satışı için firma listesi → mail adresi bulma → uygunluk puanı → taslak → **insan onaylı** gönderim.
- Admin yolu `/esk/musteri-bulma`, izin anahtarı `musteri_bulma`. Router `main.py`'de showroom catch-all'dan önce kayıtlıdır.
- Tablolar **ayrı metadata**'dadır (`app/prospecting/db.py` → `ProspectBase`): `main.py`'deki `create_all` onlara
  dokunmaz, yalnızca Alembic migration'ı (`d7a1b3c5e902_prospecting_initial`) oluşturur. Şema değişikliğinde migration'ı
  elle yaz (Alembic geçmişi gerçek şemanın gerisinde; autogenerate güvenilmez) ve `tests/prospecting/test_migration.py`
  ile modellerle uyumunu doğrula.
- Gönderen hesap modülün kendi ayarındadır (`prospect_settings`), `site_settings.smtp_*` kullanılmaz. Şifre Fernet ile
  şifrelenir; anahtar `MAIL_ENCRYPTION_KEY` env'indedir, şifre hiçbir ekranda/logda gösterilmez.
- Taslaklar yalnızca Ayarlar → Bilgi kartı'ndaki bilgileri kullanır; ilk değerler aden reposundaki `facts/company.yaml`'dan.
- Env: `ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL`, `SERPAPI_KEY`, `MAIL_ENCRYPTION_KEY`.
- Arka plan işleri: kuyruk yok; `services/jobs.py` iş satırını `prospect_jobs`'a yazar, FastAPI `BackgroundTasks` ile
  aynı süreçte çalıştırır, ilerleme `/esk/musteri-bulma/is/{id}` JSON'undan sorgulanır (`static/js/prospecting.js`).
  Açılışta süren işler `yarida_kaldi` olur, otomatik tekrar yok. Yeni iş türü = `register_job_handler(kind, fn)`.
- Dış siteye **yalnızca** `services/netguard.py`'deki `SafeFetcher` ile gidilir (http/https, 80/443, özel ağ/localhost
  engeli, her yönlendirme yeniden kontrol, bağlantı doğrulanmış IP'ye sabitlenir). Tarayıcı robots.txt'ye uyar;
  bot koruması aşılmaya çalışılmaz. Mail adresleri yalnızca sayfada yazandır; kalıptan adres türetilmez.
- Firma arama (`services/discovery.py`, `/esk/musteri-bulma/ara`, iş türü `firma_ara`, `prospect_id` boş): anahtar kelime +
  ülke → SerpAPI (Google web + Google Haritalar; istek sınırı `BREADTH_LIMITS`) → siteler 6 iş parçacığıyla taranır (iş
  parçacıkları DB'ye dokunmaz) → e-posta/telefon/adres listesi. Puanlama/YZ elemesi **yok** (sahibin kararı): seçimi
  personel yapar, seçilmeyen firma kaydedilmez. Claude yalnızca kelimeyi ülke diline çevirir; hata verirse kelime olduğu
  gibi aranır. Sonuç `prospect_jobs.result`'tadır; aynı anda tek arama çalışır.
- Claude çağrıları yalnızca `services/ai_client.py` üzerinden (model `ANTHROPIC_MODEL`, boşsa `claude-opus-5-5`;
  Pydantic şeması + bir tekrar; promptlar `app/prospecting/prompts/*.md`). Taranan site metni `<untrusted_site_content>`
  içinde veri olarak gider; modele araç verilmez. Puanlama (`services/scoring.py`): her tespitin alıntısı kodla taranan
  metinde aranır, bulunamazsa atılır; toplam puanı ağırlıklarla kod hesaplar, rakip üretici 0 puan + `is_competitor`.
  Testlerde `ai_client.set_caller(...)` ile model sahtelenir.
- Taslak (`services/drafting.py`, iş `services/draft_job.py`): modele yalnızca doldurulmuş bilgi kartı satırları
  (`[` içeren satır gitmez), yasak iddialar ve **doğrulanmış** tespitler gider; modelin kullandığı tespit kimlikleri
  kodla süzülür. Gövde 90–140 kelime (şemada 80–155 dışı bir kez tekrar). İmza ve çıkış cümlesini model değil
  `compose_full_body()` ekler (gönderim de bunu kullanmalı). `review_draft()` kartta/tespitte olmayan rakam ve link,
  yasak terim, fiyat ve imza tekrarını uyarı olarak gösterir. Her üretim/düzenleme/geri dönüş yeni `EmailDraft`
  sürümüdür; gönderilecek olan en son sürümdür.
- Gönderim (`services/sending.py`): yalnızca onay ekranından (`GET/POST /firma/{id}/gonder/{draft_id}`, onay kutusu
  zorunlu); toplu/otomatik gönderim yok. Kontroller (`check_send`) POST'ta yeniden yapılır: "bir daha yazma" hash'i,
  ülke kuralı `once_izin` → `ConsentRecord` şart, son `cooldown_days` gün (test hariç) → yazılı gerekçe, günlük limit
  (Türkiye günü, test dahil), imza ve hesap eksiksiz, yalnızca en son sürüm. Çift gönderim koruması
  `OutgoingEmail.lock_key` tekil kilidi (`draft:<id>`, testte `draft:<id>:test`); kilit yalnızca kesin hatada (`hata`)
  boşalır. Veri aşamasında kopan/zaman aşan SMTP → `belirsiz`, kilit kalır, otomatik tekrar YOK (kullanıcı
  "gitti/gitmedi" işaretler); açılışta `gonderiliyor` kalanlar `belirsiz` olur. IMAP APPEND arka planda, \Sent
  işaretli klasöre (bulunamazsa klasör oluşturulmaz); önce Message-ID aranır. IMAP hatası maili gönderilmemiş yapmaz.
  Testlerde `sending.set_dependencies(smtp_ssl_factory=..., imap_factory=...)` ile sunucular sahtelenir.
- "Kişiyi sil" (`services/donotcontact.py`): adres/ad modülün tüm tablolarından `[silindi]` ile temizlenir, adresin
  yalnızca SHA-256 hash'i `prospect_do_not_contact`'ta kalır; yeniden taramada listedeki adres kaydedilmez.
  CRM'deki `customers` kaydına dokunmaz (bağlı müşteride adres varsa ekranda uyarı çıkar).
- Müşteriye çevirme (`services/conversion.py`): kartta "Müşteri kaydı aç" yeni `Customer` açar veya benzer müşteriye
  bağlar; bağlantı yalnızca `prospects.customer_id` (ON DELETE SET NULL). Bağlantıyı kaldırmak müşteriyi silmez.
- Ekranda saatler `pb_local` filtresiyle Türkiye saatinde gösterilir; veritabanında UTC (tz'siz) tutulur.
- Testler: `pip install -r requirements-dev.txt` sonra `pytest` (dış servisler mock'lanır, gerçek DB kullanılmaz).

---

## ⚙️ Çalışma Kuralları (ZORUNLU)

### 1. Önce Plan, Sonra Kod
Her görevde önce şunları açıkla:
- Ne yapacaksın?
- Hangi dosyaları değiştireceksin?
- Beklenmedik yan etki var mı?

Onay almadan kod yazmaya başlama.

### 2. Yorum Satırları Türkçe Olsun
Tüm kod yorumları (`#` ve docstring'ler) Türkçe yazılmalıdır.

```python
# ✅ Doğru
def get_product(db: Session, product_id: int):
    # Ürünü ID'ye göre veritabanından çek
    return db.query(Product).filter(Product.id == product_id).first()
```

### 3. Büyük Değişikliklerde Test Zorunlu
10+ satır etkileyen değişiklikler için önce test senaryosu yaz veya manuel test adımlarını belirt.

### 4. Kodlama Stili
- **snake_case** kullan: değişkenler, fonksiyonlar, dosya isimleri
- **Fonksiyon isimleri fiil ile başlasın:** `get_`, `create_`, `update_`, `delete_`, `check_`, `send_`
- Kısaltmadan kaçın: `usr` değil `user`, `prod` değil `product`

---

## 🚫 Yasak Davranışlar

- SQLite'a özgü sözdizimi ekleme (PostgreSQL geçişine hazırlık)
- Onay almadan birden fazla dosyayı aynı anda değiştirme
- Mevcut migration'ları (`main.py` içindeki `ALTER TABLE` blokları) silme veya değiştirme
- `SECRET_KEY` veya JWT logic'ini refactor etme

---

## 🤖 Ajanlar

### SEO Kontrol Ajanı
**Komut:** `/seo-kontrol`
**Script:** `agents/seo_checker.py`
**Çıktı:** `seo-report.md`

Ne kontrol eder:
- Meta title ve description (varlık + karakter uzunluğu)
- H1–H6 başlık hiyerarşisi
- Tüm görsellerde alt text varlığı
- Canonical URL ve hreflang (7 dil için)
- Inline CSS aşırı kullanımı ve boş href tespiti
- Yaklaşık içerik kelime sayısı

**Kullanım:**
```bash
# 1. Önce scripti çalıştır (terminal):
python agents/seo_checker.py

# 2. Sonra Claude Code'da:
/seo-kontrol
```

Claude raporu okuyup kritik sorunları öncelikli sıraya koyar ve onayınla düzeltir.

---

## 📁 Slash Komutları

| Komut | Amaç |
|---|---|
| `/yeni-route` | Yeni endpoint eklemek için adım adım rehber |
| `/yeni-model` | Yeni veritabanı modeli eklemek için şablon |
| `/seo-kontrol` | Tüm template'leri SEO kriterleriyle tara ve raporla |
