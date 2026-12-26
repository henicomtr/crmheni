"""Gönderim testleri: engeller, günlük limit, çift gönderim, belirsiz SMTP sonucu, IMAP, kişiyi sil.

SMTP ve IMAP sunucuları sahtedir; hiçbir test ağa çıkmaz.
"""
import email
import imaplib
import smtplib
import socket
from datetime import date, datetime, timedelta

import pytest
from cryptography.fernet import Fernet
from sqlalchemy.orm import sessionmaker

from app.prospecting.models import (
    ConsentRecord, DoNotContact, EmailDraft, OutgoingEmail, Prospect, ProspectContact, ProspectEvent, ProspectPage,
    ProspectStatus, SendStatus, utcnow,
)
from app.prospecting.services import crypto, donotcontact, sending
from app.prospecting.services.drafting import save_draft_version
from app.prospecting.services.settings_service import get_settings, set_country_rule

PASSWORD = "Gizli-Sifre-123"


# ── Sahte sunucular ──────────────────────────────────────────────────────────

class FakeSMTP:
    """smtplib.SMTP_SSL yerine; davranış sınıf değişkeniyle seçilir."""
    mode = "ok"
    sent = []
    connections = 0

    def __init__(self, host, port, timeout=None, context=None):
        FakeSMTP.connections += 1
        if FakeSMTP.mode == "connect_fail":
            raise ConnectionRefusedError("bağlantı reddedildi")
        self.host, self.port = host, port

    def ehlo(self):
        return 250, b"ok"

    def starttls(self, context=None):
        return 220, b"ok"

    def login(self, user, password):
        if FakeSMTP.mode == "auth_fail":
            raise smtplib.SMTPAuthenticationError(535, b"Incorrect authentication data " + password.encode())
        assert password == PASSWORD

    def sendmail(self, from_addr, to_addrs, data):
        if FakeSMTP.mode == "timeout_in_data":
            raise socket.timeout("timed out")
        if FakeSMTP.mode == "disconnect_in_data":
            raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")
        if FakeSMTP.mode == "data_rejected":
            raise smtplib.SMTPDataError(550, b"Message rejected as spam")
        if FakeSMTP.mode == "recipient_refused":
            raise smtplib.SMTPRecipientsRefused({to_addrs[0]: (550, b"No such user")})
        FakeSMTP.sent.append({"from": from_addr, "to": list(to_addrs), "data": data})
        return {}

    def quit(self):
        return 221, b"bye"

    def close(self):
        pass


class FakeIMAP:
    """imaplib.IMAP4_SSL yerine; Gönderilmiş klasörünü bellekte tutar."""
    folders = [b'(\\HasNoChildren) "." "INBOX"', b'(\\HasNoChildren \\Sent) "." "INBOX.Sent"',
               b'(\\HasNoChildren \\Trash) "." "INBOX.Trash"']
    mode = "ok"
    store = {}
    appends = 0

    def __init__(self, host, port, ssl_context=None, timeout=None):
        if FakeIMAP.mode == "connect_fail":
            raise OSError("ağ yok")
        self.selected = None

    def login(self, user, password):
        if FakeIMAP.mode == "auth_fail":
            raise imaplib.IMAP4.error("AUTHENTICATIONFAILED")
        return "OK", [b"logged in"]

    def list(self):
        return "OK", list(FakeIMAP.folders)

    def select(self, mailbox, readonly=False):
        name = mailbox.strip('"')
        known = [line.split(b'"."')[-1].strip().strip(b'"').decode() for line in FakeIMAP.folders]
        if name not in known:
            return "NO", [b"no such folder"]
        self.selected = name
        return "OK", [b"0"]

    def search(self, charset, *criteria):
        message_id = criteria[-1].strip('"')
        found = [index for index, raw in enumerate(FakeIMAP.store.get(self.selected, []), 1)
                 if email.message_from_bytes(raw)["Message-ID"] == message_id]
        return "OK", [" ".join(str(i) for i in found).encode()]

    def append(self, mailbox, flags, date_time, message):
        if FakeIMAP.mode == "append_fail":
            raise imaplib.IMAP4.error("APPEND failed: quota")
        FakeIMAP.appends += 1
        FakeIMAP.store.setdefault(mailbox.strip('"'), []).append(message)
        return "OK", [b"APPEND completed"]

    def logout(self):
        return "BYE", [b""]


@pytest.fixture(autouse=True)
def fake_servers(monkeypatch):
    # Her test temiz sahte sunucuyla ve geçerli bir şifreleme anahtarıyla başlar
    monkeypatch.setenv("MAIL_ENCRYPTION_KEY", Fernet.generate_key().decode())
    FakeSMTP.mode, FakeSMTP.sent, FakeSMTP.connections = "ok", [], 0
    FakeIMAP.mode, FakeIMAP.store, FakeIMAP.appends = "ok", {}, 0
    original = dict(sending._dependencies)
    sending.set_dependencies(smtp_ssl_factory=FakeSMTP, smtp_factory=FakeSMTP, imap_factory=FakeIMAP)
    yield
    sending._dependencies.clear()
    sending._dependencies.update(original)


def _setup(db, country="NL", test_mode=False, email_address="inkoop@firma.nl", name="Firma BV"):
    # Gönderime hazır firma: birincil adres, taslak, tam ayarlar
    settings = get_settings(db)
    settings.mail_password_encrypted = crypto.encrypt_secret(PASSWORD)
    settings.test_mode = test_mode
    settings.test_address = "test@adenkimya.com.tr"
    prospect = Prospect(name=name, name_normalized=name.lower(), country=country, website="https://firma.nl",
                        domain="firma.nl", status=ProspectStatus.TASLAK_HAZIR)
    db.add(prospect)
    db.flush()
    contact = ProspectContact(prospect_id=prospect.id, email=email_address, category="satin_alma_departman",
                              priority=2, person_name="Jan de Vries", source_url="https://firma.nl/contact",
                              is_primary=True, mx_ok=True)
    db.add(contact)
    prospect.contacts.append(contact)
    draft = save_draft_version(db, prospect.id, language="nl", offer_type="ikisi", subject="Private label capsules",
                               body="Beste Jan de Vries,\n\nWe produce detergent capsules.\n\nMet vriendelijke groet,",
                               origin="ai")
    db.commit()
    return settings, prospect, contact, draft


def _send(db, prospect, draft, contact, reason=""):
    return sending.send_draft(db, prospect, draft, get_settings(db), "satis@adenkimya.com.tr", contact.id, reason)


def _session_factory(db):
    return sessionmaker(bind=db.get_bind(), autoflush=False)


# ── Başarılı gönderim ────────────────────────────────────────────────────────

def test_send_real_mail_records_everything(db):
    settings, prospect, contact, draft = _setup(db)
    outcome = _send(db, prospect, draft, contact)
    assert outcome.code == "gonderildi" and outcome.queue_imap
    row = outcome.email
    assert row.status == SendStatus.GONDERILDI and row.sent_at and row.imap_status == "bekliyor"
    assert row.to_email == row.delivered_to == "inkoop@firma.nl" and not row.is_test
    assert row.lock_key == f"draft:{draft.id}"
    assert len(FakeSMTP.sent) == 1 and FakeSMTP.sent[0]["to"] == ["inkoop@firma.nl"]
    parsed = email.message_from_bytes(FakeSMTP.sent[0]["data"])
    assert parsed["Message-ID"] == row.message_id and row.message_id.endswith("@adenkimya.com.tr>")
    assert parsed["To"] == "inkoop@firma.nl" and "sales2@adenkimya.com.tr" in parsed["From"]
    assert parsed.get_content_type() == "text/plain" and not parsed.is_multipart()
    text = parsed.get_payload(decode=True).decode("utf-8")
    assert "Melih Tolu" in text and "<img" not in text.lower()
    assert text.count("Beantwoord dan gewoon") == 1                     # tek çıkış cümlesi (nl)
    db.refresh(prospect)
    assert prospect.status == ProspectStatus.GONDERILDI
    assert prospect.reminder_date is not None
    assert any("Mail gönderildi" in event.summary for event in prospect.events)


def test_password_never_in_records_or_errors(db):
    settings, prospect, contact, draft = _setup(db)
    FakeSMTP.mode = "auth_fail"
    outcome = _send(db, prospect, draft, contact)
    assert outcome.code == "hata"
    texts = [outcome.email.error or "", outcome.message] + [event.summary for event in prospect.events]
    assert all(PASSWORD not in text for text in texts)
    assert PASSWORD not in repr(sending.load_account(settings))


# ── Çift gönderim ve belirsiz sonuç ──────────────────────────────────────────

def test_second_send_of_same_version_does_not_send(db):
    settings, prospect, contact, draft = _setup(db)
    assert _send(db, prospect, draft, contact).code == "gonderildi"
    second = _send(db, prospect, draft, contact)
    assert second.code == "zaten"
    assert len(FakeSMTP.sent) == 1 and FakeSMTP.connections == 1
    assert db.query(OutgoingEmail).count() == 1


def test_lock_holds_even_if_precheck_is_bypassed(db, monkeypatch):
    # İki istek ön kontrolü birlikte geçse bile tekil kilit ikinci satırı reddeder
    settings, prospect, contact, draft = _setup(db)
    db.add(OutgoingEmail(prospect_id=prospect.id, draft_id=draft.id, lock_key=f"draft:{draft.id}",
                         to_email=contact.email, delivered_to=contact.email, subject="x", body="x",
                         message_id="<eski@adenkimya.com.tr>", status=SendStatus.GONDERILIYOR, created_at=utcnow()))
    db.commit()
    monkeypatch.setattr(sending, "get_draft_send", lambda *args, **kwargs: None)
    monkeypatch.setattr(sending, "check_send", lambda *args, **kwargs: _passing_check(contact))
    outcome = _send(db, prospect, draft, contact)
    assert outcome.code == "zaten"
    assert FakeSMTP.sent == []


def _passing_check(contact):
    return sending.SendCheck(contact=contact, delivered_to=contact.email, final_subject="s", final_body="b",
                             daily_limit=20)


@pytest.mark.parametrize("mode", ["timeout_in_data", "disconnect_in_data"])
def test_uncertain_smtp_result_is_never_resent(db, mode):
    settings, prospect, contact, draft = _setup(db)
    FakeSMTP.mode = mode
    outcome = _send(db, prospect, draft, contact)
    assert outcome.code == "belirsiz" and not outcome.queue_imap
    row = outcome.email
    assert row.status == SendStatus.BELIRSIZ and row.lock_key == f"draft:{draft.id}"
    assert row.imap_status is None
    # Tekrar denemek ikinci maili göndermez
    FakeSMTP.mode = "ok"
    assert _send(db, prospect, draft, contact).code == "zaten"
    assert FakeSMTP.connections == 1 and FakeSMTP.sent == []
    # Belirsiz gönderim 30 gün kuralına ve günlük limite sayılır
    assert sending.get_recent_send(db, prospect.id, 30) is not None
    assert sending.count_sent_today(db) == 1


def test_uncertain_marked_not_sent_releases_lock(db):
    settings, prospect, contact, draft = _setup(db)
    FakeSMTP.mode = "timeout_in_data"
    row = _send(db, prospect, draft, contact).email
    assert sending.resolve_uncertain(db, row, went=False, user_email="u")
    assert row.status == SendStatus.HATA and row.lock_key is None
    FakeSMTP.mode = "ok"
    assert _send(db, prospect, draft, contact).code == "gonderildi"
    assert len(FakeSMTP.sent) == 1


def test_uncertain_marked_sent_updates_status_and_queues_imap(db):
    settings, prospect, contact, draft = _setup(db)
    FakeSMTP.mode = "timeout_in_data"
    row = _send(db, prospect, draft, contact).email
    assert sending.resolve_uncertain(db, row, went=True, user_email="u")
    assert row.status == SendStatus.GONDERILDI and row.imap_status == "bekliyor"
    assert prospect.status == ProspectStatus.GONDERILDI
    assert not sending.resolve_uncertain(db, row, went=False, user_email="u")   # artık belirsiz değil


@pytest.mark.parametrize("mode", ["data_rejected", "recipient_refused", "connect_fail", "auth_fail"])
def test_definite_smtp_failure_releases_lock(db, mode):
    settings, prospect, contact, draft = _setup(db)
    FakeSMTP.mode = mode
    outcome = _send(db, prospect, draft, contact)
    assert outcome.code == "hata"
    assert outcome.email.status == SendStatus.HATA and outcome.email.lock_key is None
    assert prospect.status == ProspectStatus.TASLAK_HAZIR
    assert sending.count_sent_today(db) == 0                 # gitmeyen mail limite sayılmaz
    FakeSMTP.mode = "ok"
    assert _send(db, prospect, draft, contact).code == "gonderildi"


def test_interrupted_send_becomes_uncertain_on_startup(db):
    settings, prospect, contact, draft = _setup(db)
    db.add(OutgoingEmail(prospect_id=prospect.id, draft_id=draft.id, lock_key=f"draft:{draft.id}",
                         to_email=contact.email, delivered_to=contact.email, subject="x", body="x",
                         message_id="<yarim@adenkimya.com.tr>", status=SendStatus.GONDERILIYOR, created_at=utcnow()))
    db.commit()
    assert sending.mark_interrupted_sends(_session_factory(db)) == 1
    db.expire_all()
    row = db.query(OutgoingEmail).one()
    assert row.status == SendStatus.BELIRSIZ and row.lock_key is not None


# ── Engeller ─────────────────────────────────────────────────────────────────

def test_daily_limit_blocks(db):
    settings, prospect, contact, draft = _setup(db)
    settings.daily_limit = 1
    db.commit()
    assert _send(db, prospect, draft, contact).code == "gonderildi"
    _, other, other_contact, other_draft = _setup(db, email_address="einkauf@zwei.nl", name="Zwei BV")
    check = sending.check_send(db, other, other_draft, get_settings(db))
    assert any("Günlük gönderim limiti" in item for item in check.blockers)
    outcome = _send(db, other, other_draft, other_contact)
    assert outcome.code == "engel" and "limit" in outcome.message
    assert len(FakeSMTP.sent) == 1


def test_daily_limit_rechecked_after_lock(db, monkeypatch):
    # Ön kontrolü aynı anda geçen ikinci istek kilitten sonra yeniden sayılır ve reddedilir
    settings, prospect, contact, draft = _setup(db)
    settings.daily_limit = 1
    db.add(OutgoingEmail(prospect_id=prospect.id, draft_id=None, lock_key=None, to_email="a@b.nl",
                         delivered_to="a@b.nl", subject="x", body="x", message_id="<onceki@adenkimya.com.tr>",
                         status=SendStatus.GONDERILDI, is_test=True, created_at=utcnow()))
    db.commit()
    monkeypatch.setattr(sending, "check_send", lambda *args, **kwargs: _passing_check(contact))
    outcome = _send(db, prospect, draft, contact)
    assert outcome.code == "engel" and FakeSMTP.sent == []
    assert db.query(OutgoingEmail).count() == 1


def test_daily_count_uses_turkish_day():
    # 21:30 UTC = ertesi gün 00:30 TSİ
    now = datetime(2026, 12, 26, 9, 0)
    start = sending.get_local_day_start_utc(now.replace(tzinfo=__import__("datetime").timezone.utc))
    assert start == datetime(2026, 12, 25, 21, 0)


def test_cooldown_requires_written_reason(db):
    settings, prospect, contact, draft = _setup(db)
    db.add(OutgoingEmail(prospect_id=prospect.id, to_email=contact.email, delivered_to=contact.email, subject="x",
                         body="x", message_id="<eski@adenkimya.com.tr>", status=SendStatus.GONDERILDI,
                         created_at=utcnow() - timedelta(days=10)))
    db.commit()
    check = sending.check_send(db, prospect, draft, settings)
    assert check.needs_reason and check.can_send
    assert _send(db, prospect, draft, contact, reason="kısa").code == "engel"
    outcome = _send(db, prospect, draft, contact, reason="Firma telefonda fiyat listesini tekrar istedi")
    assert outcome.code == "gonderildi"
    assert outcome.email.override_reason.startswith("Firma telefonda")


def test_cooldown_ignores_old_and_test_sends(db):
    settings, prospect, contact, draft = _setup(db)
    db.add_all([
        OutgoingEmail(prospect_id=prospect.id, to_email=contact.email, delivered_to=contact.email, subject="x",
                      body="x", message_id="<eski1@a>", status=SendStatus.GONDERILDI,
                      created_at=utcnow() - timedelta(days=31)),
        OutgoingEmail(prospect_id=prospect.id, to_email=contact.email, delivered_to="test@a", subject="x",
                      body="x", message_id="<test1@a>", status=SendStatus.GONDERILDI, is_test=True,
                      created_at=utcnow() - timedelta(days=1)),
        OutgoingEmail(prospect_id=prospect.id, to_email=contact.email, delivered_to=contact.email, subject="x",
                      body="x", message_id="<hata1@a>", status=SendStatus.HATA, created_at=utcnow()),
    ])
    db.commit()
    assert not sending.check_send(db, prospect, draft, settings).needs_reason


def test_do_not_contact_blocks(db):
    settings, prospect, contact, draft = _setup(db)
    donotcontact.add_to_list(db, "INKOOP@firma.nl ", "test", "u")
    db.commit()
    check = sending.check_send(db, prospect, draft, settings)
    assert any("bir daha yazma" in item for item in check.blockers)
    assert _send(db, prospect, draft, contact).code == "engel"
    assert FakeSMTP.sent == []


def test_country_rule_requires_consent_record(db):
    settings, prospect, contact, draft = _setup(db, country="DE")
    set_country_rule(db, "DE", "once_izin", None, "u")
    db.commit()
    check = sending.check_send(db, prospect, draft, settings)
    assert any("önce izin" in item for item in check.blockers)
    assert _send(db, prospect, draft, contact).code == "engel"
    db.add(ConsentRecord(prospect_id=prospect.id, kind="mevcut_iliski", record_date=date(2026, 11, 1),
                         description="Fuarda tanıştık, fiyat listesi istedi"))
    db.commit()
    db.refresh(prospect)
    assert sending.check_send(db, prospect, draft, settings).can_send
    assert _send(db, prospect, draft, contact).code == "gonderildi"


def test_warning_country_allows_sending_with_warning(db):
    settings, prospect, contact, draft = _setup(db, country="NL")
    check = sending.check_send(db, prospect, draft, settings)
    assert check.can_send and any("doğrulanmış gönderim kuralı yok" in item for item in check.warnings)


def test_incomplete_signature_and_account_block(db):
    settings, prospect, contact, draft = _setup(db)
    settings.signature = "[Ad Soyad]\nAden Kimya"
    settings.mail_password_encrypted = None
    db.commit()
    blockers = sending.check_send(db, prospect, draft, settings).blockers
    assert any("İmza" in item for item in blockers)
    assert any("şifre" in item for item in blockers)


def test_missing_primary_contact_and_old_version_block(db):
    settings, prospect, contact, draft = _setup(db)
    newer = save_draft_version(db, prospect.id, language="nl", offer_type="ikisi", subject="v2", body="v2 body",
                               origin="elle")
    contact.is_primary = False
    db.commit()
    blockers = sending.check_send(db, prospect, draft, settings).blockers
    assert any("en son sürüm (v2)" in item for item in blockers)
    assert any("Birincil mail adresi yok" in item for item in blockers)
    assert newer.version == 2


def test_recipient_changed_after_confirmation_is_rejected(db):
    settings, prospect, contact, draft = _setup(db)
    outcome = sending.send_draft(db, prospect, draft, settings, "u", contact_id=contact.id + 999)
    assert outcome.code == "engel" and "Alıcı" in outcome.message
    assert FakeSMTP.sent == []


# ── Test modu ────────────────────────────────────────────────────────────────

def test_test_mode_sends_only_to_test_address(db):
    settings, prospect, contact, draft = _setup(db, test_mode=True)
    outcome = _send(db, prospect, draft, contact)
    assert outcome.code == "test"
    row = outcome.email
    assert row.is_test and row.delivered_to == "test@adenkimya.com.tr" and row.to_email == "inkoop@firma.nl"
    assert FakeSMTP.sent[0]["to"] == ["test@adenkimya.com.tr"]
    assert row.subject.startswith("[TEST] ")
    assert prospect.status == ProspectStatus.TASLAK_HAZIR and prospect.reminder_date is None
    # Aynı sürüm test adresine ikinci kez gitmez, ama test modu kapanınca firmaya bir kez gidebilir
    assert _send(db, prospect, draft, contact).code == "zaten"
    settings.test_mode = False
    db.commit()
    check = sending.check_send(db, prospect, draft, settings)
    assert check.can_send and not check.needs_reason          # test gönderimi 30 gün kuralını tetiklemez
    real = _send(db, prospect, draft, contact)
    assert real.code == "gonderildi" and FakeSMTP.sent[-1]["to"] == ["inkoop@firma.nl"]
    assert len(FakeSMTP.sent) == 2


def test_test_mode_without_address_blocks(db):
    settings, prospect, contact, draft = _setup(db, test_mode=True)
    settings.test_address = None
    db.commit()
    assert any("test adresi yok" in item for item in sending.check_send(db, prospect, draft, settings).blockers)


# ── IMAP ─────────────────────────────────────────────────────────────────────

def test_folder_list_parsing_and_sent_choice():
    lines = [b'(\\HasNoChildren) "." INBOX', b'(\\HasNoChildren \\Sent) "." "INBOX.Sent"',
             (b'(\\HasNoChildren) "/" {18}', b"G&APY-nderilmi&AV8-")]
    folders = parse = sending.parse_folder_list(lines)
    assert [folder["name"] for folder in parse] == ["INBOX", "INBOX.Sent", "G&APY-nderilmi&AV8-"]
    assert sending.choose_sent_folder(folders) == "INBOX.Sent"
    no_flag = sending.parse_folder_list([b'(\\HasNoChildren) "/" "Archive"', b'(\\HasNoChildren) "/" "Sent Items"'])
    assert sending.choose_sent_folder(no_flag) == "Sent Items"
    assert sending.choose_sent_folder(sending.parse_folder_list([b'() "/" "Archive"'])) is None


def test_imap_append_to_discovered_sent_folder(db):
    settings, prospect, contact, draft = _setup(db)
    row = _send(db, prospect, draft, contact).email
    sending.run_imap_append(row.id, _session_factory(db))
    db.expire_all()
    row = db.get(OutgoingEmail, row.id)
    assert row.imap_status == "eklendi" and row.imap_folder == "INBOX.Sent"
    assert get_settings(db).sent_folder == "INBOX.Sent"
    stored = FakeIMAP.store["INBOX.Sent"]
    assert len(stored) == 1 and stored[0] == FakeSMTP.sent[0]["data"]     # gönderilenle aynı baytlar


def test_imap_failure_keeps_mail_sent_and_retry_does_not_resend(db):
    settings, prospect, contact, draft = _setup(db)
    row = _send(db, prospect, draft, contact).email
    FakeIMAP.mode = "append_fail"
    sending.run_imap_append(row.id, _session_factory(db))
    db.expire_all()
    row = db.get(OutgoingEmail, row.id)
    assert row.status == SendStatus.GONDERILDI and row.imap_status == "hata" and "quota" in row.imap_error
    FakeIMAP.mode = "ok"
    sending.run_imap_append(row.id, _session_factory(db))
    db.expire_all()
    row = db.get(OutgoingEmail, row.id)
    assert row.imap_status == "eklendi" and row.imap_attempts == 2
    assert len(FakeSMTP.sent) == 1                                       # mail yeniden gönderilmedi


def test_imap_retry_skips_append_if_message_already_there(db):
    settings, prospect, contact, draft = _setup(db)
    row = _send(db, prospect, draft, contact).email
    FakeIMAP.store["INBOX.Sent"] = [FakeSMTP.sent[0]["data"]]           # önceki deneme aslında eklemişti
    sending.run_imap_append(row.id, _session_factory(db))
    db.expire_all()
    assert db.get(OutgoingEmail, row.id).imap_status == "eklendi"
    assert FakeIMAP.appends == 0 and len(FakeIMAP.store["INBOX.Sent"]) == 1


def test_imap_without_sent_folder_does_not_create_one(db):
    settings, prospect, contact, draft = _setup(db)
    FakeIMAP.folders = [b'(\\HasNoChildren) "." "INBOX"']
    try:
        row = _send(db, prospect, draft, contact).email
        sending.run_imap_append(row.id, _session_factory(db))
        db.expire_all()
        row = db.get(OutgoingEmail, row.id)
        assert row.imap_status == "hata" and "bulunamadı" in row.imap_error and FakeIMAP.appends == 0
    finally:
        FakeIMAP.folders = [b'(\\HasNoChildren) "." "INBOX"', b'(\\HasNoChildren \\Sent) "." "INBOX.Sent"',
                            b'(\\HasNoChildren \\Trash) "." "INBOX.Trash"']


def test_connection_check_reports_without_sending(db):
    settings, *_ = _setup(db)
    results = sending.check_connection(settings)
    assert [kind for kind, _ in results] == ["ok", "ok", "ok"]
    assert settings.sent_folder == "INBOX.Sent" and FakeSMTP.sent == []
    FakeSMTP.mode = "auth_fail"
    assert sending.check_connection(settings)[0][0] == "hata"


def test_message_bytes_are_deterministic(db):
    settings, prospect, contact, draft = _setup(db)
    row = _send(db, prospect, draft, contact).email
    assert sending.build_message(row, "Aden Kimya") == sending.build_message(row, "Aden Kimya")


# ── Kişiyi sil ───────────────────────────────────────────────────────────────

def test_delete_person_removes_personal_data_keeps_only_hash(db):
    settings, prospect, contact, draft = _setup(db)
    _send(db, prospect, draft, contact)
    db.add(ProspectPage(prospect_id=prospect.id, url="https://firma.nl/contact", page_kind="iletisim",
                        text="Inkoop: Jan de Vries, inkoop@firma.nl, tel 010"))
    db.add(ProspectEvent(prospect_id=prospect.id, kind="adres", summary="Adres elle eklendi: inkoop@firma.nl",
                         data={"added": ["inkoop@firma.nl"]}))
    db.commit()

    summary = donotcontact.delete_person(db, contact, "u")
    db.commit()
    db.expire_all()

    assert db.query(ProspectContact).count() == 0
    row = db.query(DoNotContact).one()
    assert row.email_hash == donotcontact.hash_email("inkoop@firma.nl") and "@" not in row.email_hash
    dump = []
    for email_row in db.query(OutgoingEmail).all():
        dump += [email_row.to_email, email_row.delivered_to, email_row.body, email_row.subject]
    for draft_row in db.query(EmailDraft).all():
        dump += [draft_row.subject, draft_row.body]
    for event in db.query(ProspectEvent).all():
        dump += [event.summary, str(event.data)]
    dump += [page.text for page in db.query(ProspectPage).all()]
    joined = " ".join(item or "" for item in dump).lower()
    assert "inkoop@firma.nl" not in joined and "jan de vries" not in joined
    assert summary["contacts"] == 1 and summary["drafts"] >= 1
    # Sayım için gönderim satırı kalır
    assert db.query(OutgoingEmail).count() == 1 and sending.count_sent_today(db) == 1


def test_deleted_person_not_saved_again_on_rescan(db):
    from app.prospecting.services import info_finder
    from app.prospecting.services.crawler import CrawlResult
    from app.prospecting.services.emails import MxCache

    settings, prospect, contact, draft = _setup(db)
    donotcontact.delete_person(db, contact, "u")
    db.commit()
    db.refresh(prospect)

    class Item:
        email, category, priority, person_name, source_url = "inkoop@firma.nl", "satin_alma_departman", 2, "Jan", "u"

    crawl = CrawlResult()
    crawl.emails = [Item()]
    summary = info_finder._save_contacts(db, prospect, crawl, MxCache(lambda domain: True),
                                         donotcontact.load_hashes(db))
    assert summary["skipped_blocked"] == 1 and summary["added"] == []
    assert prospect.contacts == []
    assert donotcontact.scrub_blocked_emails("Mail: INKOOP@firma.nl, info@firma.nl",
                                             donotcontact.load_hashes(db)) == "Mail: [silindi], info@firma.nl"
