"""prospect_phone — aday firmaya telefon alanı

Revision ID: e8b2c4d6f013
Revises: d7a1b3c5e902
Create Date: 2026-12-30
"""
from alembic import op
import sqlalchemy as sa

revision = "e8b2c4d6f013"
down_revision = "d7a1b3c5e902"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("prospects", sa.Column("phone", sa.String(100), nullable=True))


def downgrade():
    op.drop_column("prospects", "phone")
