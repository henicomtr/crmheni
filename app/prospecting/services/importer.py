"""Excel (.xlsx) / CSV yükleme: ayrıştırma, sütun eşleme, doğrulama, içe aktarma.

Akış: parse_upload → ImportBatch (ham satırlar) → guess_mapping / kullanıcı eşlemesi →
validate_rows (önizleme) → commit_import (sağlam satırlar kaydedilir, hatalılar nedeniyle listelenir).
"""
import csv
import io
import re
from dataclasses import dataclass, field
from typing import Optional

from sqlalchemy.orm import Session

from ..countries import normalize_country
from ..models import ImportBatch, Prospect, ProspectStatus
from .dedupe import (
    CrmIndex, extract_domain, find_duplicate, fold_text, normalize_company_name, normalize_website,
)
from .settings_service import add_event

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_ROWS = 2000

# Eşlenebilir alanlar: (anahtar, etiket, zorunlu mu)
IMPORT_FIELDS = [
    ("name", "Firma adı", True),
    ("country", "Ülke", True),
    ("website", "Web sitesi", False),
    ("city", "Şehir", False),
    ("address", "Adres", False),
    ("note", "Not", False),
]

# Sütun başlığı tahmini için eş anlamlılar (normalize edilmiş)
_HEADER_SYNONYMS = {
    "name": ["firma", "firma adi", "firma ismi", "sirket", "sirket adi", "unvan", "company", "company name",
             "name", "firma unvani", "musteri", "customer", "organisation", "organization", "account"],
    "country": ["ulke", "country", "land", "pays", "pais", "paese", "kraj"],
    "website": ["web", "website", "web sitesi", "site", "url", "web site", "homepage", "www", "internet"],
    "city": ["sehir", "il", "city", "town", "stadt", "ville", "ciudad"],
    "address": ["adres", "address", "adresse", "direccion", "indirizzo", "street"],
    "note": ["not", "notlar", "note", "notes", "aciklama", "comment", "comments", "remarks"],
}


class ImportFileError(ValueError):
    """Dosya okunamadı veya biçimi desteklenmiyor."""


@dataclass
class RowCheck:
    """Önizlemede tek satırın durumu."""
    row_number: int                       # dosyadaki satır no (başlık = 1)
    data: dict
    errors: list = field(default_factory=list)
    duplicate_of: Optional[Prospect] = None
    duplicate_in_file: Optional[int] = None
    crm_matches: list = field(default_factory=list)
    country_code: Optional[str] = None
    domain: Optional[str] = None
    name_normalized: str = ""

    @property
    def is_importable(self) -> bool:
        # Hatasız ve mükerrer olmayan satır içe alınır
        return not self.errors and self.duplicate_of is None and self.duplicate_in_file is None


def _fold_header(text: str) -> str:
    # Başlığı karşılaştırma için sadeleştir: aksan/harf katlama, noktalama yerine boşluk
    return " ".join(re.sub(r"[^a-z0-9]+", " ", fold_text(text or "")).split())


def _cell_to_text(value) -> str:
    # Hücre değerini metne çevir (sayılar ".0" olmadan)
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def parse_upload(filename: str, content: bytes) -> tuple:
    # Dosyayı (başlıklar, satırlar) olarak ayrıştır; satırlar başlık sırasıyla metin listesi
    if len(content) > MAX_FILE_BYTES:
        raise ImportFileError("Dosya 5 MB'tan büyük.")
    lower = (filename or "").lower()
    if lower.endswith(".xlsx"):
        table = _read_xlsx(content)
    elif lower.endswith(".csv") or lower.endswith(".txt"):
        table = _read_csv(content)
    else:
        raise ImportFileError("Yalnızca .xlsx ve .csv dosyaları desteklenir.")

    # Boş satırları at; ilk dolu satır başlıktır
    table = [[_cell_to_text(cell) for cell in row] for row in table]
    table = [row for row in table if any(row)]
    if not table:
        raise ImportFileError("Dosyada veri bulunamadı.")
    headers = table[0]
    width = len(headers)
    headers = [header or f"Sütun {index + 1}" for index, header in enumerate(headers)]
    rows = [(row + [""] * width)[:width] for row in table[1:]]
    if not rows:
        raise ImportFileError("Başlık satırından sonra veri yok.")
    if len(rows) > MAX_ROWS:
        raise ImportFileError(f"En fazla {MAX_ROWS} satır yüklenebilir; dosyada {len(rows)} satır var.")
    return headers, rows


def _read_xlsx(content: bytes) -> list:
    # İlk sayfanın değerlerini oku (formül sonuçlarıyla)
    from openpyxl import load_workbook
    try:
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 — bozuk dosya kullanıcıya anlaşılır mesajla döner
        raise ImportFileError("Excel dosyası okunamadı.") from exc
    try:
        sheet = workbook.worksheets[0]
        return [list(row) for row in sheet.iter_rows(values_only=True)]
    finally:
        workbook.close()


def _read_csv(content: bytes) -> list:
    # Kodlamayı ve ayırıcıyı tahmin ederek CSV oku
    for encoding in ("utf-8-sig", "cp1254", "latin-1"):
        try:
            text = content.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    sample = text[:5000]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=";,\t|")
        delimiter = dialect.delimiter
    except csv.Error:
        delimiter = ";" if sample.count(";") > sample.count(",") else ","
    return list(csv.reader(io.StringIO(text), delimiter=delimiter))


def guess_mapping(headers: list) -> dict:
    # Başlıklardan alan → sütun indeksi tahmini (eşleşmeyen alan yok)
    mapping = {}
    folded = [_fold_header(header) for header in headers]
    for key, synonyms in _HEADER_SYNONYMS.items():
        for index, header in enumerate(folded):
            if index in mapping.values():
                continue
            if header in synonyms:
                mapping[key] = index
                break
    # Tam eşleşme yoksa başlıkta geçen ilk eş anlamlıyı dene
    for key, synonyms in _HEADER_SYNONYMS.items():
        if key in mapping:
            continue
        for index, header in enumerate(folded):
            if index in mapping.values():
                continue
            if any(re.search(rf"\b{re.escape(word)}\b", header) for word in synonyms if len(word) > 2):
                mapping[key] = index
                break
    return mapping


def clean_mapping(raw: dict, column_count: int) -> dict:
    # Formdan gelen eşlemeyi doğrula: geçerli indeks, her sütun en fazla bir alana
    mapping = {}
    used = set()
    for key, _label, _required in IMPORT_FIELDS:
        value = raw.get(key)
        try:
            index = int(value)
        except (TypeError, ValueError):
            continue
        if 0 <= index < column_count and index not in used:
            mapping[key] = index
            used.add(index)
    return mapping


def get_missing_required(mapping: dict) -> list:
    # Eşlenmemiş zorunlu alanların etiketleri
    return [label for key, label, required in IMPORT_FIELDS if required and key not in mapping]


def validate_rows(db: Session, rows: list, mapping: dict) -> list:
    # Her satırı doğrula: zorunlu alanlar, ülke, site, mükerrer (DB + dosya içi), CRM benzerliği
    crm = CrmIndex(db)
    checks = []
    seen_domains = {}
    seen_names = {}
    for offset, row in enumerate(rows):
        data = {key: (row[index].strip() if index < len(row) and row[index] else "")
                for key, index in mapping.items()}
        check = RowCheck(row_number=offset + 2, data=data)

        if not data.get("name"):
            check.errors.append("Firma adı boş")
        if not data.get("country"):
            check.errors.append("Ülke boş")
        else:
            check.country_code = normalize_country(data["country"])
            if not check.country_code:
                check.errors.append(f"Ülke tanınmadı: {data['country']}")
        if data.get("website"):
            check.domain = extract_domain(data["website"])
            if not check.domain:
                check.errors.append("Web sitesi geçersiz veya firma sitesi değil (sosyal medya vb.)")
        if len(data.get("name", "")) > 300:
            check.errors.append("Firma adı 300 karakterden uzun")

        check.name_normalized = normalize_company_name(data.get("name"))
        if not check.errors:
            check.duplicate_of = find_duplicate(db, check.domain, check.name_normalized, check.country_code)
            if check.duplicate_of is None:
                # Dosya içi tekrar: aynı kural, önceki satırlara karşı
                name_key = (check.name_normalized, check.country_code)
                if check.domain and check.domain in seen_domains:
                    check.duplicate_in_file = seen_domains[check.domain]
                elif name_key in seen_names:
                    earlier_row, earlier_domain = seen_names[name_key]
                    if not check.domain or not earlier_domain:
                        check.duplicate_in_file = earlier_row
                if check.duplicate_in_file is None:
                    if check.domain:
                        seen_domains[check.domain] = check.row_number
                    seen_names.setdefault(name_key, (check.row_number, check.domain))
            check.crm_matches = crm.find(check.domain, check.name_normalized)
        checks.append(check)
    return checks


def create_prospect(db: Session, *, name: str, country: str, website: Optional[str], city: Optional[str],
                    address: Optional[str], note: Optional[str], source: str, user_email: str,
                    origin_text: str, crm_matches: Optional[list] = None) -> Prospect:
    # Yeni aday firma oluştur ve zaman çizelgesine yaz (commit çağırana aittir)
    prospect = Prospect(
        name=name.strip()[:300],
        name_normalized=normalize_company_name(name),
        country=country,
        website=normalize_website(website),
        domain=extract_domain(website),
        city=(city or "").strip() or None,
        address=(address or "").strip() or None,
        note=(note or "").strip() or None,
        status=ProspectStatus.YENI,
        source=source,
        created_by=user_email,
    )
    db.add(prospect)
    db.flush()
    add_event(db, prospect.id, "olusturuldu", f"Firma eklendi ({origin_text})", user_email)
    if crm_matches:
        summary = ", ".join(f"{m['kind']} #{m['id']} {m['name']}" for m in crm_matches[:5])
        add_event(db, prospect.id, "crm_benzer", f"CRM'de benzer kayıt var: {summary}", user_email,
                  {"matches": crm_matches[:5]})
    return prospect


def commit_import(db: Session, batch: ImportBatch, user_email: str) -> dict:
    # Sağlam satırları kaydet; sonuç özetini batch.result'a yaz
    if batch.status == "aktarildi":
        # Çift tıklama / sayfa yenileme: aynı dosya ikinci kez aktarılmaz
        return batch.result
    mapping = batch.mapping or {}
    checks = validate_rows(db, batch.rows, mapping)
    source = "excel" if batch.filename.lower().endswith(".xlsx") else "csv"
    created, duplicates, errors = [], [], []
    for check in checks:
        if check.errors:
            errors.append({"row": check.row_number, "name": check.data.get("name", ""), "reasons": check.errors})
        elif check.duplicate_of is not None:
            duplicates.append({"row": check.row_number, "name": check.data.get("name", ""),
                               "prospect_id": check.duplicate_of.id, "prospect_name": check.duplicate_of.name})
        elif check.duplicate_in_file is not None:
            duplicates.append({"row": check.row_number, "name": check.data.get("name", ""),
                               "same_as_row": check.duplicate_in_file})
        else:
            prospect = create_prospect(
                db, name=check.data["name"], country=check.country_code, website=check.data.get("website"),
                city=check.data.get("city"), address=check.data.get("address"), note=check.data.get("note"),
                source=source, user_email=user_email,
                origin_text=f"{source.upper()}: {batch.filename}, satır {check.row_number}",
                crm_matches=check.crm_matches,
            )
            created.append({"row": check.row_number, "prospect_id": prospect.id, "name": prospect.name})
    batch.status = "aktarildi"
    batch.result = {"created": created, "duplicates": duplicates, "errors": errors}
    db.commit()
    return batch.result
