"""Ortak test düzeni.

Testler gerçek veritabanına (DATABASE_URL) bağlanmaz: app.main içe aktarılmaz,
modül tabloları bellek içi SQLite'ta ProspectBase.metadata'dan oluşturulur.
"""
import os
import sys

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.append(ROOT)

# app.database içe aktarıldığında .env'deki gerçek veritabanına engine kurulmasın
os.environ["DATABASE_URL"] = "sqlite://"

from app.prospecting.db import ProspectBase  # noqa: E402
from app.prospecting import models  # noqa: E402,F401


@pytest.fixture()
def db():
    # Her test için temiz bellek içi veritabanı
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection, _record):
        # SQLite'ta ON DELETE CASCADE için yabancı anahtarları aç
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    ProspectBase.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()
