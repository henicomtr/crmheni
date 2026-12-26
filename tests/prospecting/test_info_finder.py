""""Bilgileri bul" işi uçtan uca (arama, tarama, MX, kayıt) — tüm dış servisler sahte."""
import pytest
from sqlalchemy.orm import sessionmaker

from app.prospecting.models import JobStatus, Prospect, ProspectContact, ProspectJob, ProspectPage
from app.prospecting.services import info_finder
from app.prospecting.services.jobs import create_job, mark_interrupted_jobs, run_job
from app.prospecting.services.search import SearchError, check_strong_match, search_company_website
from tests.prospecting.test_crawler import HOME, FakeFetcher, _site


@pytest.fixture()
def factory(db):
    # run_job kendi oturumunu açar; aynı bellek içi veritabanına bağlanır
    return sessionmaker(bind=db.get_bind(), autoflush=False)


@pytest.fixture(autouse=True)
def restore_dependencies():
    saved = dict(info_finder._dependencies)
    yield
    info_finder._dependencies.clear()
    info_finder._dependencies.update(saved)


def _make_prospect(db, **values):
    data = {"name": "Drogerie Example GmbH", "name_normalized": "drogerie example", "country": "DE"}
    data.update(values)
    prospect = Prospect(**data)
    db.add(prospect)
    db.commit()
    return prospect


def _run(db, factory, prospect):
    job, _ = create_job(db, prospect.id, info_finder.JOB_KIND, "test@heni")
    run_job(job.id, session_factory=factory)
    db.expire_all()
    return db.get(ProspectJob, job.id)


def test_find_info_with_known_website(db, factory):
    info_finder.set_dependencies(fetcher_factory=lambda: FakeFetcher(_site()),
                                 mx_checker=lambda domain: True)
    prospect = _make_prospect(db, website=HOME, domain="drogerie-example.de")
    job = _run(db, factory, prospect)
    assert job.status == JobStatus.TAMAM and job.progress == 100
    prospect = db.get(Prospect, prospect.id)
    emails = {contact.email: contact for contact in prospect.contacts}
    assert set(emails) == {"einkauf@drogerie-example.de", "info@drogerie-example.de", "office@drogerie-example.de"}
    assert emails["einkauf@drogerie-example.de"].is_primary
    assert emails["einkauf@drogerie-example.de"].source_url == HOME + "lieferanten"
    assert all(contact.found_at and not contact.is_manual for contact in prospect.contacts)
    assert prospect.supplier_form_url == HOME + "lieferanten"
    assert prospect.status == "bilgi_bulundu" and prospect.info_found_at
    assert db.query(ProspectPage).filter_by(prospect_id=prospect.id).count() == 5
    assert any(event.kind == "bilgi_bul" and "Bilgiler bulundu" in event.summary for event in prospect.events)


def test_addresses_without_mx_are_not_saved(db, factory):
    site = _site()
    site[HOME + "kontakt"] = (200, "<p>info@drogerie-example.de, export@dead-domain.example</p>")
    info_finder.set_dependencies(fetcher_factory=lambda: FakeFetcher(site),
                                 mx_checker=lambda domain: domain != "dead-domain.example")
    prospect = _make_prospect(db, website=HOME, domain="drogerie-example.de")
    job = _run(db, factory, prospect)
    emails = {contact.email for contact in db.get(Prospect, prospect.id).contacts}
    assert "export@dead-domain.example" not in emails
    assert job.result["rejected_mx"] == ["export@dead-domain.example"]


def test_no_email_found_means_empty_not_guessed(db, factory):
    pages = {HOME: (200, "<p>Drogerie Example — Einkaufsleiter: Max Mustermann</p>")}
    info_finder.set_dependencies(fetcher_factory=lambda: FakeFetcher(pages), mx_checker=lambda domain: True)
    prospect = _make_prospect(db, website=HOME, domain="drogerie-example.de")
    job = _run(db, factory, prospect)
    prospect = db.get(Prospect, prospect.id)
    assert job.status == JobStatus.TAMAM
    assert prospect.contacts == []
    assert "mail adresi bulunamadı" in job.message


def test_rescan_keeps_manual_contacts(db, factory):
    info_finder.set_dependencies(fetcher_factory=lambda: FakeFetcher(_site()), mx_checker=lambda domain: True)
    prospect = _make_prospect(db, website=HOME, domain="drogerie-example.de")
    db.add(ProspectContact(prospect_id=prospect.id, email="info@drogerie-example.de", category="satin_alma_kisi",
                           priority=1, is_manual=True, is_primary=True))
    db.commit()
    _run(db, factory, prospect)
    prospect = db.get(Prospect, prospect.id)
    manual = next(contact for contact in prospect.contacts if contact.email == "info@drogerie-example.de")
    assert manual.is_manual and manual.category == "satin_alma_kisi" and manual.is_primary
    assert sum(1 for contact in prospect.contacts if contact.is_primary) == 1


def test_unreachable_site_ends_with_error(db, factory):
    info_finder.set_dependencies(fetcher_factory=lambda: FakeFetcher({}), mx_checker=lambda domain: True)
    prospect = _make_prospect(db, website=HOME, domain="drogerie-example.de")
    job = _run(db, factory, prospect)
    assert job.status == JobStatus.HATA
    assert db.get(Prospect, prospect.id).status == "yeni"


def _serp(*links):
    return lambda query, country: {"organic_results": [{"link": link, "title": link} for link in links]}


def test_search_picks_confident_site_and_crawls(db, factory):
    info_finder.set_dependencies(
        search_fn=_serp("https://www.facebook.com/drogerie", HOME + "de/", "https://www.yelp.com/x",
                        "https://news.example.com/drogerie-artikel"),
        fetcher_factory=lambda: FakeFetcher(_site()), mx_checker=lambda domain: True)
    prospect = _make_prospect(db)
    job = _run(db, factory, prospect)
    prospect = db.get(Prospect, prospect.id)
    assert prospect.domain == "drogerie-example.de" and prospect.website == HOME
    assert job.status == JobStatus.TAMAM and prospect.contacts


def test_search_shows_candidates_when_unsure(db, factory):
    info_finder.set_dependencies(search_fn=_serp("https://www.handelsblatt-example.com/a",
                                                 "https://www.branchenbuch-example.de/b",
                                                 "https://www.zeitung-example.de/c", "https://www.vierte-example.de/"))
    prospect = _make_prospect(db)
    job = _run(db, factory, prospect)
    assert job.status == JobStatus.TAMAM and job.result["needs_choice"]
    assert [candidate["domain"] for candidate in job.result["candidates"]] == [
        "handelsblatt-example.com", "branchenbuch-example.de", "zeitung-example.de"]
    assert db.get(Prospect, prospect.id).website is None


def test_search_does_not_auto_pick_duplicate_domain(db, factory):
    _make_prospect(db, name="Drogerie Example Holding", name_normalized="drogerie example holding",
                   website=HOME, domain="drogerie-example.de")
    info_finder.set_dependencies(search_fn=_serp(HOME))
    prospect = _make_prospect(db, name="Drogerie Example Filiale", name_normalized="drogerie example filiale")
    job = _run(db, factory, prospect)
    assert job.result["needs_choice"]
    assert job.result["candidates"][0]["duplicate_of"]["name"] == "Drogerie Example Holding"
    assert db.get(Prospect, prospect.id).website is None


def test_search_without_key_reports_error(db, factory, monkeypatch):
    monkeypatch.delenv("SERPAPI_KEY", raising=False)
    info_finder.set_dependencies(search_fn=None)
    prospect = _make_prospect(db)
    job = _run(db, factory, prospect)
    assert job.status == JobStatus.HATA and "SERPAPI_KEY" in job.message


def test_search_error_message_does_not_leak_key():
    def failing(query, country):
        raise SearchError("Arama servisi hata verdi (HTTP 500).")

    with pytest.raises(SearchError) as error:
        search_company_website("X", "DE", failing)
    assert "api_key" not in str(error.value)


def test_strong_match():
    assert check_strong_match("rossmann.de", "Dirk Rossmann GmbH")
    assert check_strong_match("drogerie-example.de", "Drogerie Example GmbH")
    assert not check_strong_match("handelsblatt.com", "Dirk Rossmann GmbH")


def test_create_job_does_not_duplicate_active_job(db):
    prospect = _make_prospect(db)
    first, is_new = create_job(db, prospect.id, info_finder.JOB_KIND, "a")
    second, is_new_again = create_job(db, prospect.id, info_finder.JOB_KIND, "a")
    assert is_new and not is_new_again and first.id == second.id


def test_interrupted_jobs_are_marked(db, factory):
    prospect = _make_prospect(db)
    job, _ = create_job(db, prospect.id, info_finder.JOB_KIND, "a")
    job.status = JobStatus.CALISIYOR
    db.commit()
    assert mark_interrupted_jobs(factory) == 1
    db.expire_all()
    assert db.get(ProspectJob, job.id).status == JobStatus.YARIDA_KALDI
    # Yarıda kalan iş yeniden çalıştırılmaz
    run_job(job.id, session_factory=factory)
    db.expire_all()
    assert db.get(ProspectJob, job.id).status == JobStatus.YARIDA_KALDI
