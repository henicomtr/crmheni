"""Modülün kendi declarative base'i.

Ana uygulamanın Base'inden ayrıdır: main.py'deki Base.metadata.create_all()
bu tabloları oluşturmaz. Tablolar yalnızca Alembic migration'ı ile oluşur;
böylece Alembic ile create_all aynı tabloyu iki kez oluşturmaya çalışmaz.
"""
from sqlalchemy.orm import declarative_base

ProspectBase = declarative_base()
