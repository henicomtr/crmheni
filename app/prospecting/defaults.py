"""Ayarların ilk değerleri.

Bilgi kartı, aden reposundaki sahibin onayladığı facts/company.yaml dosyasından
(2026-10-08 / 2026-11-14 onayları) doldurulmuştur. Değerler İngilizce yazılır;
model taslağı hangi dilde yazarsa yazsın anlamı bu metinlerden alır.
Ayarlar ekranından değiştirilebilir; boş bırakılan alan taslağa girmez.
"""

DEFAULT_COMPANY_CARD = [
    {"key": "company", "label": "Şirket",
     "value": "Aden Kozmetik Kimya A.Ş. (Aden Kimya), detergent capsule manufacturer, "
              "Eskişehir Organized Industrial Zone, Türkiye. Founded 2013."},
    {"key": "products", "label": "Ürün",
     "value": "Dishwasher detergent capsules and laundry detergent capsules."},
    {"key": "structure", "label": "Yapı",
     "value": "Water-soluble PVA film; 3 chambers: 2 gel + 1 powder."},
    {"key": "ice_fresh_dishwasher", "label": "Ice Fresh bulaşık kapsülü",
     "value": "Ice Fresh dishwasher capsules: 30 capsules per opaque, child-resistant doypack."},
    {"key": "ice_fresh_laundry", "label": "Ice Fresh çamaşır kapsülü",
     "value": "Ice Fresh laundry capsules: 22 capsules per opaque, child-resistant doypack."},
    {"key": "private_label", "label": "Private label üretim",
     "value": "Private label production available: custom fragrance, colour, packaging and label "
              "design support; labels in the languages the destination market requires."},
    {"key": "capacity", "label": "Kapasite",
     "value": "5 fully automatic production lines; about 15 million capsules per month."},
    {"key": "web", "label": "Web", "value": "https://adenkimya.com.tr/en"},
    {"key": "certifications", "label": "Sertifikalar",
     "value": "Capsules are manufactured in a facility with ISO 9001, ISO 14001 and ISO 45001 "
              "certified management systems and ISO 22716 (GMP). These are company "
              "management-system certificates, not product certificates."},
    {"key": "moq", "label": "Minimum sipariş",
     "value": "Private label: 15,552 packs per SKU. Ice Fresh brand: 792 packs (1 pallet)."},
    {"key": "lead_time", "label": "Teslim süresi",
     "value": "Ice Fresh from stock: dispatch in 1-2 days. Private label first order: about 1 month "
              "for packaging artwork and printing, then about 7 days for filling and dispatch."},
    {"key": "samples", "label": "Numune politikası",
     "value": "Samples are free (courier paid by Aden Kimya) for B2B buyers who have agreed pricing "
              "and commercial details, when only product quality approval remains."},
    {"key": "documents", "label": "Belgeler",
     "value": "SDS, TDS, COA, Certificate of Origin, invoice and packing list provided. "
              "Incoterms: EXW, FOB, CIF, DAP."},
    # Kapsül ihracatı henüz başlamadı; 70 ülke geçmiş sıvı/toz deterjan ihracatıdır.
    # Spesifikasyon sıvı deterjan üretimini yasak iddia saydığı için bilerek boş bırakıldı.
    {"key": "reference_countries", "label": "Referans ihracat ülkeleri", "value": ""},
]

DEFAULT_FORBIDDEN_CLAIMS = "\n".join([
    "EU Ecolabel sahibi olmak (henüz yok).",
    "Tablet deterjan veya sıvı deterjan üretmek.",
    "Bilgi kartında olmayan fiyat, sertifika, müşteri veya referans.",
    "Kapsülleri belirli ülkelere ihraç ettiğimiz veya Ice Fresh'in bir ülkede satıldığı "
    "(kapsül ihracatı henüz başlamadı).",
    "'ISO sertifikalı kapsül' gibi ürün sertifikası ifadesi; ISO 13485'in deterjanı kapsadığı.",
    "Çevre dostu, biyobozunur, AB uyumlu veya rakiplerden üstün olmak gibi kanıtsız performans iddiaları.",
])

# İmza: ad ve unvan sahibi tarafından doldurulmalı; köşeli parantez kalırsa gönderim engellenir.
DEFAULT_SIGNATURE = "\n".join([
    "Melih Tolu",
    "Kurumsal İlişkiler Yöneticisi",
    "Aden Kimya",
    "M +90 505 299 81 31",
    "T +90 222 228 21 67",
    "A 75. Yıl OSB, 14. Cd. No:17, 26170 Odunpazarı / Eskişehir, Türkiye",
    "sales2@adenkimya.com.tr",
    "https://adenkimya.com.tr/en",
])

# Mailin sonuna kodla eklenen tek cümle (model yazmaz). Dil yoksa İngilizce kullanılır.
DEFAULT_OPTOUT_LINES = {
    "en": "If you would prefer not to hear from us again, simply reply to this email and let us know.",
    "tr": "Bir daha yazmamamızı isterseniz bu maile cevap vermeniz yeterli.",
    "de": "Wenn Sie keine weiteren Nachrichten von uns wünschen, antworten Sie einfach auf diese E-Mail.",
    "fr": "Si vous ne souhaitez plus recevoir de messages de notre part, il suffit de répondre à cet e-mail.",
    "es": "Si prefiere que no volvamos a escribirle, basta con responder a este correo.",
    "it": "Se preferisce non ricevere altre email da parte nostra, è sufficiente rispondere a questa email.",
    "pl": "Jeśli nie chcą Państwo otrzymywać od nas kolejnych wiadomości, wystarczy odpowiedzieć na tego e-maila.",
    "nl": "Wilt u geen berichten meer van ons ontvangen? Beantwoord dan gewoon deze e-mail.",
    "pt": "Se preferir não voltar a receber mensagens nossas, basta responder a este e-mail.",
    "ro": "Dacă preferați să nu vă mai scriem, este suficient să răspundeți la acest e-mail.",
    "ar": "إذا كنتم تفضلون عدم مراسلتكم مرة أخرى، يكفي الرد على هذه الرسالة.",
    "ru": "Если вы не хотите получать от нас письма, просто ответьте на это сообщение.",
}

# Puan ağırlıkları: toplam puanı model değil kod hesaplar (bkz. services/scoring.py).
DEFAULT_SCORE_WEIGHTS = {
    "sells_capsules": 30,          # bulaşık/çamaşır kapsülü satıyor
    "has_private_label": 25,       # kendi markalı temizlik ürünü var
    "type_zincir_market": 25,
    "type_toptanci": 20,
    "type_distributor": 25,
    "type_diger": 5,
    "shelf_brands_known": 10,      # raftaki deterjan markaları kanıtla biliniyor
    "size_known": 10,              # büyüklük / mağaza sayısı kanıtla biliniyor
}

SCORE_WEIGHT_LABELS = {
    "sells_capsules": "Kapsül satıyor",
    "has_private_label": "Private label temizlik ürünü var",
    "type_zincir_market": "Tip: zincir market",
    "type_toptanci": "Tip: toptancı",
    "type_distributor": "Tip: distribütör",
    "type_diger": "Tip: diğer",
    "shelf_brands_known": "Raftaki markalar biliniyor",
    "size_known": "Büyüklük biliniyor",
}

# Başlangıç ülke kuralları (hukuki görüş değildir; uzman onayıyla güncellenecek)
DEFAULT_COUNTRY_RULES = {"DE": "once_izin", "PL": "once_izin", "AT": "once_izin",
                         "IT": "once_izin", "ES": "once_izin"}

DEFAULT_SMTP = {"host": "srvm13.trwww.com", "smtp_port": 465, "imap_port": 993,
                "address": "sales2@adenkimya.com.tr", "from_name": "Aden Kimya"}
