"""prospecting_initial — Müşteri Bulma ve Mail modülü tabloları

Revision ID: d7a1b3c5e902
Revises: c4e8f2a91d30
Create Date: 2026-12-26

Elle yazıldı: Alembic geçmişi gerçek şemanın gerisinde olduğu için (proforma,
stok, indexing tabloları main.py'de create_all ile oluşur) autogenerate
kullanılmadı. Bu migration yalnızca modülün kendi tablolarını oluşturur.
"""
from alembic import op
import sqlalchemy as sa

revision = "d7a1b3c5e902"
down_revision = "c4e8f2a91d30"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "prospects",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(300), nullable=False),
        sa.Column("name_normalized", sa.String(300), nullable=False),
        sa.Column("country", sa.String(2), nullable=False),
        sa.Column("address", sa.Text(), nullable=True),
        sa.Column("city", sa.String(200), nullable=True),
        sa.Column("website", sa.String(500), nullable=True),
        sa.Column("domain", sa.String(255), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("status", sa.String(30), nullable=False),
        sa.Column("score", sa.Integer(), nullable=True),
        sa.Column("score_breakdown", sa.JSON(), nullable=True),
        sa.Column("company_type", sa.String(30), nullable=True),
        sa.Column("is_competitor", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("supplier_form_url", sa.String(1000), nullable=True),
        sa.Column("supplier_form_found_on", sa.String(1000), nullable=True),
        sa.Column("reminder_date", sa.Date(), nullable=True),
        # customers tablosu silinirse bağlantı boşalır, aday kaydı kalır
        sa.Column("customer_id", sa.Integer(),
                  sa.ForeignKey("customers.id", ondelete="SET NULL"), nullable=True),
        sa.Column("source", sa.String(30), nullable=False),
        sa.Column("created_by", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("info_found_at", sa.DateTime(), nullable=True),
        sa.Column("scored_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_prospects_name_normalized", "prospects", ["name_normalized"])
    op.create_index("ix_prospects_country", "prospects", ["country"])
    op.create_index("ix_prospects_domain", "prospects", ["domain"])
    op.create_index("ix_prospects_status", "prospects", ["status"])
    op.create_index("ix_prospects_score", "prospects", ["score"])
    op.create_index("ix_prospects_company_type", "prospects", ["company_type"])
    op.create_index("ix_prospects_reminder_date", "prospects", ["reminder_date"])

    op.create_table(
        "prospect_contacts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("prospect_id", sa.Integer(),
                  sa.ForeignKey("prospects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("category", sa.String(30), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("person_name", sa.String(200), nullable=True),
        sa.Column("person_title", sa.String(200), nullable=True),
        sa.Column("source_url", sa.String(1000), nullable=True),
        sa.Column("found_at", sa.DateTime(), nullable=False),
        sa.Column("is_manual", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("mx_ok", sa.Boolean(), nullable=True),
        sa.Column("is_primary", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.UniqueConstraint("prospect_id", "email", name="uq_prospect_contact_email"),
    )
    op.create_index("ix_prospect_contacts_prospect_id", "prospect_contacts", ["prospect_id"])

    op.create_table(
        "prospect_pages",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("prospect_id", sa.Integer(),
                  sa.ForeignKey("prospects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("url", sa.String(1000), nullable=False),
        sa.Column("page_kind", sa.String(30), nullable=True),
        sa.Column("title", sa.String(500), nullable=True),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column("status_code", sa.Integer(), nullable=True),
        sa.Column("fetched_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_prospect_pages_prospect_id", "prospect_pages", ["prospect_id"])

    op.create_table(
        "prospect_findings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("prospect_id", sa.Integer(),
                  sa.ForeignKey("prospects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("key", sa.String(50), nullable=False),
        sa.Column("value", sa.JSON(), nullable=True),
        sa.Column("source_url", sa.String(1000), nullable=True),
        sa.Column("quote", sa.Text(), nullable=True),
        sa.Column("verified", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_prospect_findings_prospect_id", "prospect_findings", ["prospect_id"])

    op.create_table(
        "prospect_email_drafts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("prospect_id", sa.Integer(),
                  sa.ForeignKey("prospects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("language", sa.String(10), nullable=False),
        sa.Column("offer_type", sa.String(20), nullable=False),
        sa.Column("subject", sa.String(500), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("subject_tr", sa.String(500), nullable=True),
        sa.Column("body_tr", sa.Text(), nullable=True),
        sa.Column("ask_type", sa.String(20), nullable=True),
        sa.Column("model", sa.String(100), nullable=True),
        sa.Column("used_findings", sa.JSON(), nullable=True),
        sa.Column("instruction", sa.Text(), nullable=True),
        sa.Column("origin", sa.String(20), nullable=False),
        sa.Column("created_by", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("prospect_id", "version", name="uq_draft_version"),
    )
    op.create_index("ix_prospect_email_drafts_prospect_id", "prospect_email_drafts", ["prospect_id"])

    op.create_table(
        "prospect_outgoing_emails",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("prospect_id", sa.Integer(),
                  sa.ForeignKey("prospects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("draft_id", sa.Integer(),
                  sa.ForeignKey("prospect_email_drafts.id", ondelete="SET NULL"), nullable=True),
        # Tekil kilit ("draft:<id>"): aynı taslak sürümü iki kez gönderilemez (çift tıklama koruması)
        sa.Column("lock_key", sa.String(64), nullable=True, unique=True),
        sa.Column("from_address", sa.String(320), nullable=True),
        sa.Column("to_email", sa.String(320), nullable=False),
        sa.Column("delivered_to", sa.String(320), nullable=False),
        sa.Column("subject", sa.String(500), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("message_id", sa.String(255), nullable=False, unique=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("imap_status", sa.String(20), nullable=True),
        sa.Column("imap_error", sa.Text(), nullable=True),
        sa.Column("imap_folder", sa.String(255), nullable=True),
        sa.Column("imap_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_test", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("override_reason", sa.Text(), nullable=True),
        sa.Column("sent_by", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("sent_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_prospect_outgoing_emails_prospect_id", "prospect_outgoing_emails", ["prospect_id"])
    op.create_index("ix_prospect_outgoing_emails_draft_id", "prospect_outgoing_emails", ["draft_id"])
    op.create_index("ix_prospect_outgoing_emails_status", "prospect_outgoing_emails", ["status"])
    op.create_index("ix_prospect_outgoing_emails_created_at", "prospect_outgoing_emails", ["created_at"])

    op.create_table(
        "prospect_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("prospect_id", sa.Integer(),
                  sa.ForeignKey("prospects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("data", sa.JSON(), nullable=True),
        sa.Column("user_email", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_prospect_events_prospect_id", "prospect_events", ["prospect_id"])

    op.create_table(
        "prospect_do_not_contact",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("email_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("reason", sa.String(200), nullable=True),
        sa.Column("created_by", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )

    country_rules = op.create_table(
        "prospect_country_rules",
        sa.Column("country", sa.String(2), primary_key=True),
        sa.Column("rule", sa.String(20), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("updated_by", sa.String(255), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )

    op.create_table(
        "prospect_consents",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("prospect_id", sa.Integer(),
                  sa.ForeignKey("prospects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("record_date", sa.Date(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("created_by", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_prospect_consents_prospect_id", "prospect_consents", ["prospect_id"])

    op.create_table(
        "prospect_jobs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("prospect_id", sa.Integer(),
                  sa.ForeignKey("prospects.id", ondelete="CASCADE"), nullable=True),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("progress", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column("params", sa.JSON(), nullable=True),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("created_by", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_prospect_jobs_prospect_id", "prospect_jobs", ["prospect_id"])
    op.create_index("ix_prospect_jobs_status", "prospect_jobs", ["status"])

    op.create_table(
        "prospect_import_batches",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("filename", sa.String(300), nullable=False),
        sa.Column("headers", sa.JSON(), nullable=False),
        sa.Column("rows", sa.JSON(), nullable=False),
        sa.Column("mapping", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("created_by", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )

    op.create_table(
        "prospect_settings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_card", sa.JSON(), nullable=False),
        sa.Column("forbidden_claims", sa.Text(), nullable=True),
        sa.Column("signature", sa.Text(), nullable=True),
        sa.Column("optout_lines", sa.JSON(), nullable=True),
        sa.Column("score_weights", sa.JSON(), nullable=False),
        sa.Column("daily_limit", sa.Integer(), nullable=False, server_default="20"),
        sa.Column("cooldown_days", sa.Integer(), nullable=False, server_default="30"),
        sa.Column("test_mode", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("test_address", sa.String(320), nullable=True),
        sa.Column("mail_from_name", sa.String(200), nullable=True),
        sa.Column("mail_address", sa.String(320), nullable=True),
        sa.Column("mail_user", sa.String(320), nullable=True),
        sa.Column("mail_password_encrypted", sa.Text(), nullable=True),
        sa.Column("smtp_host", sa.String(255), nullable=True),
        sa.Column("smtp_port", sa.Integer(), nullable=True),
        sa.Column("imap_host", sa.String(255), nullable=True),
        sa.Column("imap_port", sa.Integer(), nullable=True),
        sa.Column("sent_folder", sa.String(255), nullable=True),
        sa.Column("updated_by", sa.String(255), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )

    # Başlangıç ülke kuralları — hukuki görüş değildir, uzman onayıyla güncellenecek
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    op.bulk_insert(country_rules, [
        {"country": code, "rule": "once_izin", "note": "Başlangıç değeri", "updated_by": "migration",
         "updated_at": now}
        for code in ("DE", "PL", "AT", "IT", "ES")
    ])


def downgrade():
    for table in (
        "prospect_settings", "prospect_import_batches", "prospect_jobs", "prospect_consents",
        "prospect_country_rules", "prospect_do_not_contact", "prospect_events",
        "prospect_outgoing_emails", "prospect_email_drafts", "prospect_findings",
        "prospect_pages", "prospect_contacts", "prospects",
    ):
        op.drop_table(table)
