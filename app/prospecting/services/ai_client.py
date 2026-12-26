"""Claude API çağrıları (puanlama, ileride taslak).

- Model adı ANTHROPIC_MODEL env'inden okunur (boşsa DEFAULT_MODEL).
- Yanıt yapılandırılmış çıktıdır (JSON şeması = Pydantic modeli) ve Pydantic ile
  doğrulanır; geçersizse BİR kez daha denenir.
- Promptlar app/prospecting/prompts/ altındaki ayrı dosyalardadır.
- Modele araç (tool) verilmez: mail gönderemez, veri değiştiremez; çıktısı
  yalnızca kodun doğruladığı bir öneridir.
- Anahtar ve hata ayrıntıları kullanıcıya/loga yazılmaz.
"""
import logging
import os
from pathlib import Path
from typing import Callable, Optional, Type, TypeVar

from pydantic import BaseModel, ValidationError

logger = logging.getLogger(__name__)

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"
DEFAULT_MODEL = "claude-opus-5-5"
MAX_TOKENS = 16000
# Sunucu tarafı yedek model (reddetme durumunda) desteklenen modeller
_FALLBACK_MODELS = {"claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}
_FALLBACK_BETA = "server-side-fallback-2026-07-01"

T = TypeVar("T", bound=BaseModel)


class AIError(Exception):
    """Model çağrısı yapılamadı; mesaj kullanıcıya gösterilebilir."""


class InvalidOutput(Exception):
    """Model yanıtı şemaya uymadı (bir kez tekrar denenir)."""


def load_prompt(name: str) -> str:
    # prompts/<name>.md dosyasını oku
    return (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")


def render_prompt(template: str, values: dict) -> str:
    # {{anahtar}} yer tutucularını doldur (site metnindeki { } karakterleri bozulmasın diye format() yok)
    for key, value in values.items():
        template = template.replace("{{" + key + "}}", str(value))
    return template


def get_model_name() -> str:
    # Kullanılacak model; env boşsa varsayılan
    return (os.getenv("ANTHROPIC_MODEL") or "").strip() or DEFAULT_MODEL


def check_api_key() -> bool:
    # ANTHROPIC_API_KEY tanımlı mı?
    return bool((os.getenv("ANTHROPIC_API_KEY") or "").strip())


def _call_claude(system: str, user: str, output_model: Type[T]):
    # Gerçek API çağrısı; doğrulanmış Pydantic nesnesi döndür
    import anthropic

    if not check_api_key():
        raise AIError("ANTHROPIC_API_KEY tanımlı değil.")
    model = get_model_name()
    client = anthropic.Anthropic(max_retries=2, timeout=180.0)
    kwargs = {
        "model": model,
        "max_tokens": MAX_TOKENS,
        "system": system,
        "messages": [{"role": "user", "content": user}],
        "output_format": output_model,
    }
    try:
        if model in _FALLBACK_MODELS:
            # Güvenlik sınıflandırıcısı reddederse istek aynı çağrıda uygun modelle sürer
            response = client.beta.messages.parse(betas=[_FALLBACK_BETA], fallbacks="default", **kwargs)
        else:
            response = client.messages.parse(**kwargs)
    except (ValidationError, ValueError) as exc:
        raise InvalidOutput("Yanıt şemaya uymadı.") from exc
    except anthropic.AuthenticationError:
        raise AIError("ANTHROPIC_API_KEY geçersiz.") from None
    except anthropic.PermissionDeniedError:
        raise AIError("API anahtarının bu modele yetkisi yok.") from None
    except anthropic.NotFoundError:
        raise AIError(f"Model bulunamadı: {model} (ANTHROPIC_MODEL'i kontrol edin).") from None
    except anthropic.RateLimitError:
        raise AIError("Claude API kullanım sınırına ulaşıldı; biraz sonra tekrar deneyin.") from None
    except anthropic.BadRequestError as exc:
        logger.warning("Claude isteği reddedildi: %s", getattr(exc, "message", ""))
        raise AIError("Claude isteği reddetti (ayrıntı sunucu logunda).") from None
    except anthropic.APIStatusError as exc:
        raise AIError(f"Claude API hatası (HTTP {exc.status_code}).") from None
    except anthropic.APIConnectionError:
        raise AIError("Claude API'ye ulaşılamadı.") from None

    if response.stop_reason == "refusal":
        raise AIError("Model bu içeriği değerlendirmeyi reddetti.")
    if response.stop_reason == "max_tokens":
        raise InvalidOutput("Yanıt yarıda kesildi.")
    parsed = getattr(response, "parsed_output", None)
    if parsed is None:
        raise InvalidOutput("Yanıtta yapılandırılmış çıktı yok.")
    return parsed


# Testlerde sahte çağrıcıyla değiştirilir: (system, user, output_model) → model nesnesi veya JSON metni
_caller: Callable = _call_claude


def set_caller(caller: Optional[Callable]):
    # Model çağrıcısını değiştir (None → gerçek API)
    global _caller
    _caller = caller or _call_claude


def request_structured(system: str, user: str, output_model: Type[T]) -> T:
    # Yapılandırılmış yanıt iste; Pydantic doğrulaması başarısızsa bir kez daha dene
    last_error = None
    for _attempt in range(2):
        try:
            result = _caller(system, user, output_model)
            if isinstance(result, str):
                return output_model.model_validate_json(result)
            if isinstance(result, output_model):
                return output_model.model_validate(result.model_dump())
            return output_model.model_validate(result)
        except (InvalidOutput, ValidationError, ValueError) as exc:
            last_error = exc
            logger.warning("Model yanıtı geçersiz, tekrar deneniyor: %s", type(exc).__name__)
    raise AIError("Model iki denemede de geçerli yanıt vermedi.") from last_error
