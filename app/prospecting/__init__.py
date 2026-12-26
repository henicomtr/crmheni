"""Müşteri Bulma ve Mail modülü.

Firma listesi → mail adresi bulma → uygunluk puanı → firmaya özel taslak →
insan onayıyla gönderim → kayıt ve takip.

Modülün tabloları kendi metadata'sında durur (bkz. db.py); main.py'deki
create_all bu tablolara dokunmaz, tek sahibi Alembic'tir.
"""
