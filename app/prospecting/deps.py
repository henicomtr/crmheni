"""Yetki ve istek güvenliği yardımcıları.

Mevcut giriş sistemi (routes_admin.admin_required) aynen kullanılır; modül
'musteri_bulma' iznine bağlıdır (superadmin her zaman erişir).
"""
from typing import Optional
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import RedirectResponse

PERMISSION_KEY = "musteri_bulma"


def check_access(admin) -> Optional[RedirectResponse]:
    # Giriş yoksa login'e, izin yoksa dashboard'a yönlendir; erişim varsa None
    if not admin:
        return RedirectResponse("/esk/login", status_code=302)
    if not admin.has_permission(PERMISSION_KEY):
        return RedirectResponse("/esk/dashboard", status_code=302)
    return None


def check_same_origin(request: Request) -> bool:
    # POST isteğinin başka bir siteden gelmediğini Origin/Referer ile doğrula
    source = request.headers.get("origin") or request.headers.get("referer")
    if not source:
        # Tarayıcılar form POST'larında Origin gönderir; yoksa cookie SameSite=Lax korur
        return True
    return urlsplit(source).netloc == request.headers.get("host", "")


def get_user_email(admin) -> str:
    # Zaman çizelgesinde "kim yaptı" bilgisi (users tablosunda ad alanı yok)
    return getattr(admin, "email", None) or "bilinmiyor"
