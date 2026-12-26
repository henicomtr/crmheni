"""Ayarlar, ülke kuralları, ülke adı çözümleme ve şifreleme testleri."""
import pytest
from cryptography.fernet import Fernet

from app.prospecting import defaults
from app.prospecting.countries import normalize_country
from app.prospecting.deps import check_access
from app.prospecting.models import CountryRuleValue, ProspectSettings
from app.prospecting.services import crypto
from app.prospecting.services.settings_service import (
    check_signature_complete, get_country_rule, get_optout_line, get_score_weights, get_settings,
    set_country_rule,
)


# ── Ayarlar ──

def test_get_settings_seeds_defaults_once(db):
    first = get_settings(db)
    second = get_settings(db)
    assert first.id == second.id
    assert db.query(ProspectSettings).count() == 1
    assert first.daily_limit == 20
    assert first.cooldown_days == 30
    assert first.test_mode is True
    assert first.smtp_host == "srvm13.trwww.com" and first.smtp_port == 465
    assert first.imap_port == 993
    assert first.mail_password_encrypted is None


def test_company_card_has_no_forbidden_or_unconfirmed_claims(db):
    card_text = " ".join(item["value"] for item in get_settings(db).company_card).lower()
    for phrase in ("ecolabel", "tablet", "liquid detergent", "70 countries", "iso certified capsule", "13485"):
        assert phrase not in card_text
    reference = next(i for i in get_settings(db).company_card if i["key"] == "reference_countries")
    assert reference["value"] == ""


def test_signature_placeholder_blocks_until_filled():
    assert check_signature_complete(defaults.DEFAULT_SIGNATURE)
    assert not check_signature_complete("[Ad Soyad]\nAden Kimya")
    assert not check_signature_complete("")
    assert check_signature_complete("Ayşe Yılmaz\nExport Manager\n+90 222 000 00 00")


def test_optout_line_falls_back_to_english(db):
    settings = get_settings(db)
    assert get_optout_line(settings, "de").startswith("Wenn Sie")
    assert get_optout_line(settings, "ja") == defaults.DEFAULT_OPTOUT_LINES["en"]


def test_score_weights_ignore_unknown_and_fill_missing(db):
    settings = get_settings(db)
    settings.score_weights = {"sells_capsules": 50, "bilinmeyen": 99}
    weights = get_score_weights(settings)
    assert weights["sells_capsules"] == 50
    assert "bilinmeyen" not in weights
    assert weights["has_private_label"] == defaults.DEFAULT_SCORE_WEIGHTS["has_private_label"]


# ── Ülke kuralları ──

def test_country_rule_defaults_to_warning(db):
    assert get_country_rule(db, "FR") == CountryRuleValue.UYARI
    assert get_country_rule(db, None) == CountryRuleValue.UYARI


def test_set_country_rule_upserts(db):
    set_country_rule(db, "de", "once_izin", "test", "a@b.c")
    db.commit()
    assert get_country_rule(db, "DE") == CountryRuleValue.ONCE_IZIN
    set_country_rule(db, "DE", "serbest", None, "a@b.c")
    db.commit()
    assert get_country_rule(db, "de") == CountryRuleValue.SERBEST


def test_set_country_rule_rejects_unknown_value(db):
    with pytest.raises(ValueError):
        set_country_rule(db, "DE", "yasak", None, "a@b.c")


# ── Ülke adı çözümleme ──

@pytest.mark.parametrize("raw, expected", [
    ("Almanya", "DE"), ("Germany", "DE"), ("deutschland", "DE"), ("de", "DE"),
    ("İspanya", "ES"), ("ITALY", "IT"), ("Polonya", "PL"), ("Österreich", "AT"),
    ("ABD", "US"), ("UK", "GB"), ("Birleşik Arap Emirlikleri", "AE"), ("Irak", "IQ"),
])
def test_normalize_country(raw, expected):
    assert normalize_country(raw) == expected


@pytest.mark.parametrize("raw", ["", None, "Atlantis", "EU"])
def test_normalize_country_unknown(raw):
    assert normalize_country(raw) is None


# ── Şifreleme ──

def test_encrypt_roundtrip(monkeypatch):
    monkeypatch.setenv("MAIL_ENCRYPTION_KEY", Fernet.generate_key().decode())
    token = crypto.encrypt_secret("gizli-şifre")
    assert "gizli" not in token
    assert crypto.decrypt_secret(token) == "gizli-şifre"


def test_missing_key_raises(monkeypatch):
    monkeypatch.delenv("MAIL_ENCRYPTION_KEY", raising=False)
    assert crypto.check_encryption_key() is False
    with pytest.raises(crypto.EncryptionKeyMissing):
        crypto.encrypt_secret("x")


def test_wrong_key_gives_clear_error(monkeypatch):
    monkeypatch.setenv("MAIL_ENCRYPTION_KEY", Fernet.generate_key().decode())
    token = crypto.encrypt_secret("x")
    monkeypatch.setenv("MAIL_ENCRYPTION_KEY", Fernet.generate_key().decode())
    with pytest.raises(crypto.EncryptionKeyMissing):
        crypto.decrypt_secret(token)


# ── Yetki ──

class _FakeUser:
    def __init__(self, permissions, superadmin=False):
        self.permissions = permissions
        self.is_superadmin = superadmin
        self.email = "x@y.z"

    def has_permission(self, perm):
        return self.is_superadmin or perm in self.permissions


def test_check_access():
    assert check_access(None).headers["location"] == "/esk/login"
    assert check_access(_FakeUser(["musteriler"])).headers["location"] == "/esk/dashboard"
    assert check_access(_FakeUser(["musteri_bulma"])) is None
    assert check_access(_FakeUser([], superadmin=True)) is None
