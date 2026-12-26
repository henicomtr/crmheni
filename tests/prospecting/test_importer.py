"""Excel/CSV içe aktarma: ayrıştırma, sütun tahmini, doğrulama ve kabul ölçütü (20 firmalık Excel)."""
import io

import pytest
from openpyxl import Workbook

from app.prospecting.models import ImportBatch, Prospect, ProspectEvent
from app.prospecting.services.dedupe import normalize_company_name
from app.prospecting.services.importer import (
    ImportFileError, clean_mapping, commit_import, get_missing_required, guess_mapping, parse_upload,
    validate_rows,
)


def _xlsx(rows) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    for row in rows:
        sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


# 20 firmalık örnek dosya: 14 sağlam, 2 dosya içi tekrar, 1 DB mükerrer, 3 hatalı
TWENTY_ROWS = [
    ["Firma Adı", "Ülke", "Web Sitesi", "Şehir", "Not"],
    ["Alpha Market GmbH", "Almanya", "alpha-market.de", "Berlin", ""],
    ["Beta Retail Ltd", "Germany", "https://www.beta-retail.co.uk", "London", "fuar"],
    ["Gamma Distribution", "Fransa", "", "Lyon", ""],
    ["Delta Wholesale", "France", "delta-wholesale.fr", "", ""],
    ["Epsilon Sp. z o.o.", "Polonya", "epsilon.pl", "Warszawa", ""],
    ["Zeta S.p.A.", "İtalya", "zeta.it", "Milano", ""],
    ["Eta S.L.", "ES", "eta.es", "Madrid", ""],
    ["Theta BV", "Hollanda", "theta.nl", "", ""],
    ["Iota AB", "İsveç", "iota.se", "", ""],
    ["Kappa Oy", "Finlandiya", "kappa.fi", "", ""],
    ["Lambda LLC", "ABD", "lambda.com", "", ""],
    ["Mu Trading FZE", "Birleşik Arap Emirlikleri", "mu-trading.ae", "Dubai", ""],
    ["Nu Market", "Irak", "", "Erbil", ""],
    ["Xi Stores", "Romanya", "xi.ro", "", ""],
    ["ALPHA MARKET", "Almanya", "www.alpha-market.de", "", "dosya içi tekrar (alan adı)"],
    ["Gamma Distribution SAS", "Fransa", "", "", "dosya içi tekrar (ad + ülke)"],
    ["Omikron Handel", "Avusturya", "omikron.at", "", "DB'de zaten var"],
    ["", "Almanya", "bos-ad.de", "", "hatalı: ad boş"],
    ["Pi Market", "Atlantis", "pi.example", "", "hatalı: ülke"],
    ["Rho Shop", "Almanya", "facebook.com/rhoshop", "", "hatalı: site"],
]


def test_parse_xlsx_and_guess_mapping():
    headers, rows = parse_upload("liste.xlsx", _xlsx(TWENTY_ROWS))
    assert len(rows) == 20
    mapping = guess_mapping(headers)
    assert mapping == {"name": 0, "country": 1, "website": 2, "city": 3, "note": 4}
    assert get_missing_required(mapping) == []


def test_parse_csv_semicolon_and_cp1254():
    content = "Şirket;Ülke;Web\nÇağdaş Ltd;Türkiye;cagdas.com.tr\n".encode("cp1254")
    headers, rows = parse_upload("liste.csv", content)
    assert headers == ["Şirket", "Ülke", "Web"]
    assert rows == [["Çağdaş Ltd", "Türkiye", "cagdas.com.tr"]]
    assert guess_mapping(headers) == {"name": 0, "country": 1, "website": 2}


def test_parse_rejects_unsupported_and_empty():
    with pytest.raises(ImportFileError):
        parse_upload("liste.xls", b"x")
    with pytest.raises(ImportFileError):
        parse_upload("liste.csv", b"Firma;Ulke\n")
    with pytest.raises(ImportFileError):
        parse_upload("liste.xlsx", b"bozuk dosya")


def test_clean_mapping_rejects_bad_and_reused_columns():
    assert clean_mapping({"name": "0", "country": "0", "website": "9", "city": "x"}, 3) == {"name": 0}
    assert get_missing_required({"name": 0}) == ["Ülke"]


def test_twenty_row_excel_end_to_end(db):
    # DB'de önceden kayıtlı firma (mükerrer yakalanmalı)
    db.add(Prospect(name="Omikron Handel GmbH", name_normalized=normalize_company_name("Omikron Handel GmbH"),
                    country="AT", domain="omikron.at", status="yeni", source="elle"))
    db.commit()

    headers, rows = parse_upload("liste.xlsx", _xlsx(TWENTY_ROWS))
    mapping = guess_mapping(headers)
    checks = validate_rows(db, rows, mapping)

    importable = [c for c in checks if c.is_importable]
    errors = {c.row_number: c.errors for c in checks if c.errors}
    in_file = {c.row_number: c.duplicate_in_file for c in checks if c.duplicate_in_file}
    in_db = [c.row_number for c in checks if c.duplicate_of is not None]

    assert len(importable) == 14
    assert in_file == {16: 2, 17: 4}
    assert in_db == [18]
    assert set(errors) == {19, 20, 21}
    assert any("Ülke tanınmadı" in reason for reason in errors[20])

    batch = ImportBatch(filename="liste.xlsx", headers=headers, rows=rows, mapping=mapping, created_by="t@t")
    db.add(batch)
    db.commit()
    result = commit_import(db, batch, "t@t")
    assert len(result["created"]) == 14
    assert len(result["duplicates"]) == 3
    assert len(result["errors"]) == 3
    assert db.query(Prospect).count() == 15

    alpha = db.query(Prospect).filter(Prospect.domain == "alpha-market.de").one()
    assert alpha.country == "DE" and alpha.source == "excel" and alpha.website == "https://alpha-market.de"
    assert db.query(ProspectEvent).filter(ProspectEvent.prospect_id == alpha.id).count() == 1

    # Aynı batch ikinci kez aktarılırsa (çift tıklama) yeni kayıt açılmaz
    again = commit_import(db, batch, "t@t")
    assert again == result
    assert db.query(Prospect).count() == 15


def test_crm_match_is_warning_not_block(db):
    # Ana uygulamanın müşteri/talep tabloları (yalnızca bu test için)
    from app.database import Base
    from app.models import Customer, QuoteRequest
    Base.metadata.create_all(db.get_bind(), tables=[Customer.__table__, QuoteRequest.__table__])
    db.add(Customer(name="Sigma Foods GmbH", country="Almanya", email="buyer@sigma-foods.de"))
    db.add(QuoteRequest(company_name="Tau Clean", contact_person="X", email="x@gmail.com",
                        total_price=0, cart_data="[]"))
    db.commit()

    rows = [["Sigma Lebensmittel", "Almanya", "sigma-foods.de"], ["Tau Clean Ltd", "İngiltere", ""],
            ["Upsilon", "Almanya", "gmail.com"]]
    checks = validate_rows(db, rows, {"name": 0, "country": 1, "website": 2})
    assert [m["kind"] for m in checks[0].crm_matches] == ["Müşteri"]      # alan adı eşleşmesi
    assert [m["kind"] for m in checks[1].crm_matches] == ["Talep"]        # ad eşleşmesi
    assert checks[0].is_importable and checks[1].is_importable          # uyarı kaydı engellemez
    assert checks[2].errors                                               # gmail.com firma sitesi değil
