"""Anahtar kelime + ülke ile firma arama — SerpAPI, siteler, MX ve Claude sahte."""
import io

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.prospecting.db import ProspectBase
from app.prospecting.models import JobStatus, Prospect, ProspectJob
from app.prospecting.services import ai_client, discovery, donotcontact, jobs, search
from app.prospecting.services.phones import extract_phones, merge_phones
from tests.prospecting.test_crawler import FakeFetcher

ALPHA, BETA = "https://alpha-handel.de/", "https://beta.de/"
PAGES = {
    ALPHA: (200, "<p>Alpha</p><a href='/kontakt'>Kontakt</a>" + "x" * 300),
    ALPHA + "kontakt": (200, "<p>info@alpha-handel.de jobs@alpha-handel.de Tel.: +49 40 123456 Fax: 040 999999</p>"),
    BETA: (200, "<p>Beta einkauf@beta.de</p><a href='tel:+49301234567'>Anruf</a>" + "x" * 300),
}
WEB = {"organic_results": [
    {"link": ALPHA + "ueber-uns", "title": "Großhandel | Alpha", "source": "Alpha Handel", "snippet": "Reinigung"},
    {"link": "https://www.facebook.com/x", "title": "FB"}, {"link": "https://www.europages.de/x", "title": "EP"}]}
MAPS = {"local_results": [
    {"title": "Alpha Handel GmbH", "website": "https://www.alpha-handel.de/?utm=1", "phone": "+49 40 123456",
     "address": "Hafenstr. 1, Hamburg", "type": "Wholesaler"},
    {"title": "Beta KG", "website": BETA}, {"title": "=Gamma", "phone": "+49 89 7654321", "address": "München"}]}
PARAMS = {"keyword": "toptancı", "country": "DE", "city": "", "breadth": "dar", "sources": ["web", "harita"],
          "local_language": False}


@pytest.fixture(autouse=True)
def fakes():
    saved = dict(discovery._dependencies)
    calls = []

    def query(text, country, engine, start):
        calls.append((text, country, engine, start))
        return {} if start else (WEB if engine == "google" else MAPS)

    discovery.set_dependencies(query_fn=query, fetcher_factory=lambda: FakeFetcher(PAGES), mx_checker=lambda d: True)
    yield calls
    discovery._dependencies.clear()
    discovery._dependencies.update(saved)
    ai_client.set_caller(None)


def _run(db, **overrides):
    job, _ = jobs.create_job(db, None, discovery.JOB_KIND, "a@test.local", {**PARAMS, **overrides})
    jobs.run_job(job.id, sessionmaker(bind=db.get_bind(), autoflush=False))
    db.expire_all()
    return db.get(ProspectJob, job.id)


def test_lists_companies_with_contacts(db, fakes):
    job = _run(db)
    assert job.status == JobStatus.TAMAM
    alpha, beta, gamma = job.result["companies"]
    # Web ve Haritalar'daki aynı firma birleşir; Haritalar'daki ad kullanılır
    assert alpha["name"] == "Alpha Handel GmbH" and alpha["sources"] == ["web", "harita"]
    assert [item["email"] for item in alpha["emails"]] == ["info@alpha-handel.de"]
    assert alpha["phones"] == ["+49 40 123456"] and alpha["address"] == "Hafenstr. 1, Hamburg"
    assert beta["emails"][0]["email"] == "einkauf@beta.de" and beta["phones"] == ["+49301234567"]
    assert gamma["scan"] == "site_yok" and gamma["phones"]
    assert job.result["skipped"] == 2
    assert len(fakes) == 3 == job.result["calls"]
    assert db.query(Prospect).count() == 0       # seçilmeden hiçbir firma kaydedilmez


def test_add_selected_only_once(db):
    job = _run(db)
    assert discovery.add_selected(db, job, {1: "Alpha Yeni Ad", 3: ""}, "a@test.local") == {"created": 2, "skipped": 0}
    alpha = db.query(Prospect).filter_by(domain="alpha-handel.de").one()
    assert (alpha.name, alpha.source, alpha.phone, alpha.score) == ("Alpha Yeni Ad", "arama", "+49 40 123456", None)
    assert alpha.contacts[0].is_primary and alpha.contacts[0].source_url == ALPHA + "kontakt"
    assert discovery.add_selected(db, job, {1: None, 3: None}, "a@test.local") == {"created": 0, "skipped": 2}
    # Yeni aramada kayıtlı firma işaretlenir ve taranmaz
    assert _run(db).result["companies"][0]["scan"] == "kayitli"


def test_blocked_address_never_listed_or_saved(db):
    old = _run(db)
    discovery.add_selected(db, old, {2: None}, "a@test.local")
    contact = db.query(Prospect).one().contacts[0]
    donotcontact.delete_person(db, contact, "a@test.local")
    db.commit()
    db.expire_all()
    assert "einkauf@beta.de" not in str(db.get(ProspectJob, old.id).result)
    db.query(Prospect).delete()
    db.commit()
    assert _run(db).result["companies"][1]["emails"] == []


def test_translation_is_optional(db, fakes):
    ai_client.set_caller(lambda system, user, model: '{"phrases": ["Reinigungsmittel Großhandel"]}')
    job = _run(db, local_language=True, breadth="normal")
    assert job.result["queries"] == ["toptancı", "Reinigungsmittel Großhandel"]
    assert ("Reinigungsmittel Großhandel in Germany", "DE", "google_maps", 0) in fakes

    def fail(*_args):
        raise ai_client.AIError("anahtar yok")
    ai_client.set_caller(fail)
    job = _run(db, local_language=True)
    assert job.status == JobStatus.TAMAM and "anahtar yok" in job.result["notes"][0]


def test_search_errors(db):
    def fail(*_args):
        raise search.SearchError("Arama kotası doldu.")
    discovery.set_dependencies(query_fn=fail)
    job = _run(db)
    assert job.status == JobStatus.HATA and "kotası doldu" in job.message and job.result["calls"] == 2

    # Bir kaynak hata verse de diğerinin sonuçları listelenir
    discovery.set_dependencies(query_fn=lambda t, c, engine, s: WEB if engine == "google" and not s else fail())
    job = _run(db)
    assert job.status == JobStatus.TAMAM and len(job.result["companies"]) == 1 and job.result["notes"]


def test_unexpected_site_error_keeps_other_results(db):
    class Broken(FakeFetcher):
        def fetch(self, url, accept=""):
            if "beta" in url:
                raise RuntimeError("bozuk")
            return super().fetch(url)
    discovery.set_dependencies(fetcher_factory=lambda: Broken(PAGES))
    alpha, beta, _gamma = _run(db).result["companies"]
    assert alpha["emails"] and beta["scan"] == "hata"


def test_phone_extraction():
    assert extract_phones(["tel:+49%2030%201234567"], "Telefon 030 1234567, Telefax: 030 999999, USt 123456789") == [
        "+49 30 1234567"]
    assert extract_phones([], "Tel: +90 (212) 555 44 33 Hotel 12345678") == ["+90 (212) 555 44 33"]
    assert merge_phones(["+49 (0)40 123456", "040/123456", "12"]) == ["+49 (0)40 123456"]


def test_serpapi_parameters(monkeypatch):
    seen = []

    def fake_get(url, params, **_kwargs):
        seen.append(params)
        return httpx.Response(200, json={"error": "x", "local_results": [{"title": "A"}]})
    monkeypatch.setattr(search.httpx, "get", fake_get)
    assert search.query_serpapi("a", "GB", "k", engine="google_maps", start=20)["local_results"]
    assert seen[0]["gl"] == "uk" and seen[0]["start"] == 20 and seen[0]["type"] == "search" and "num" not in seen[0]


@pytest.fixture()
def web(monkeypatch):
    # Gerçek route + şablonlar, bellek içi veritabanı
    from app.auth import create_token
    from app.database import Base, get_db
    from app.models import User
    from app.prospecting import routes

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    ProspectBase.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    session = factory()
    session.add(User(email="a@test.local", password="x", is_superadmin=True))
    session.commit()

    def override_db():
        current = factory()
        try:
            yield current
        finally:
            current.close()

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_db] = override_db
    monkeypatch.setenv("SERPAPI_KEY", "test")
    monkeypatch.setattr(routes, "run_job", lambda job_id: jobs.run_job(job_id, factory))
    client = TestClient(app, follow_redirects=False)
    client.cookies.set("token", create_token({"sub": "a@test.local"}))
    yield client, session
    session.close()
    engine.dispose()


def test_screens_end_to_end(web, monkeypatch):
    client, session = web
    base = "/esk/musteri-bulma"
    assert "Firma ara" in client.get(base).text
    assert client.get(base + "/ara").status_code == 200
    form = {"keyword": "toptancı", "country": "DE", "breadth": "dar", "sources": ["web", "harita"]}
    assert client.post(base + "/ara", data={**form, "keyword": " "}).status_code == 400
    assert client.post(base + "/ara", data={**form, "sources": []}).status_code == 400
    assert client.post(base + "/ara", data=form, headers={"origin": "https://evil.example"}).status_code == 400
    assert session.query(ProspectJob).count() == 0

    location = client.post(base + "/ara", data=form).headers["location"]
    page = client.get(location).text
    assert "info@alpha-handel.de" in page and "Hafenstr. 1" in page and "+49 89 7654321" in page
    sheet = load_workbook(io.BytesIO(client.get(location + "/disa-aktar").content)).active
    assert sheet["D2"].value == "info@alpha-handel.de"
    assert sheet["A4"].value == "=Gamma" and sheet["A4"].data_type != "f"

    response = client.post(location + "/ekle", data={"selected": ["1", "abc", "99"], "name__1": "Alpha"})
    assert response.headers["location"].endswith("?eklendi=1&atlandi=0")
    assert "Kayıtlı:" in client.get(response.headers["location"]).text
    prospect = session.query(Prospect).one()
    assert "+49 40 123456" in client.get(f"{base}/firma/{prospect.id}").text
    assert "info@alpha-handel.de" in client.get(base).text

    # Elle düzenlemede telefon kaydedilir
    client.post(f"{base}/firma/{prospect.id}/duzenle", data={"name": "Alpha", "country": "DE", "phone": "123 45 67"})
    session.expire_all()
    assert session.query(Prospect).one().phone == "123 45 67"

    # Süren arama varken yenisi açılmaz
    running = ProspectJob(kind=discovery.JOB_KIND, status=JobStatus.CALISIYOR, params=PARAMS)
    session.add(running)
    session.commit()
    assert client.post(base + "/ara", data=form).headers["location"].endswith(f"/ara/{running.id}?suruyor=1")
    assert "pb-progress" in client.get(f"{base}/ara/{running.id}").text

    client.cookies.clear()
    assert client.get(base + "/ara").headers["location"] == "/esk/login"
