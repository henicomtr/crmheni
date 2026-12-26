"""Mail şifresi şifreleme (Fernet). Anahtar yalnızca MAIL_ENCRYPTION_KEY env'inden okunur.

Anahtar üretmek için:
    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
"""
import os

from cryptography.fernet import Fernet, InvalidToken


class EncryptionKeyMissing(RuntimeError):
    """MAIL_ENCRYPTION_KEY tanımlı değil veya geçersiz."""


def _get_fernet() -> Fernet:
    # Anahtarı her çağrıda env'den oku (test ve yeniden yapılandırma kolaylığı)
    key = os.getenv("MAIL_ENCRYPTION_KEY", "").strip()
    if not key:
        raise EncryptionKeyMissing("MAIL_ENCRYPTION_KEY tanımlı değil.")
    try:
        return Fernet(key.encode())
    except (ValueError, TypeError) as exc:
        raise EncryptionKeyMissing("MAIL_ENCRYPTION_KEY geçerli bir Fernet anahtarı değil.") from exc


def check_encryption_key() -> bool:
    # Anahtar kullanılabilir mi? (Ayarlar ekranında uyarı göstermek için)
    try:
        _get_fernet()
        return True
    except EncryptionKeyMissing:
        return False


def encrypt_secret(plain: str) -> str:
    # Düz metni şifrele; dönen değer DB'ye yazılır
    return _get_fernet().encrypt(plain.encode("utf-8")).decode("ascii")


def decrypt_secret(token: str) -> str:
    # DB'deki şifreli değeri çöz; anahtar değiştiyse anlaşılır hata ver
    try:
        return _get_fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise EncryptionKeyMissing(
            "Kayıtlı şifre mevcut anahtarla çözülemedi; şifreyi Ayarlar'dan yeniden girin."
        ) from exc
