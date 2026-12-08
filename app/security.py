import hashlib
import hmac
import logging
import secrets
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.config import get_settings
from app.database import get_config_raw, set_config_value

logger = logging.getLogger(__name__)

_RUNTIME_BOOTSTRAP_TOKEN: str | None = None


@lru_cache
def get_multi_fernet() -> MultiFernet:
    settings = get_settings()
    raw_keys = [k.strip() for k in settings.fernet_master_key.split(",") if k.strip()]
    if not raw_keys:
        logger.warning(
            "FERNET_MASTER_KEY ist nicht gesetzt! Generiere temporären Laufzeit-Key "
            "(nur für lokale Entwicklung; Secrets gehen nach Neustart verloren)."
        )
        raw_keys = [Fernet.generate_key().decode("ascii")]
    fernets = [Fernet(k.encode("ascii")) for k in raw_keys]
    return MultiFernet(fernets)


def encrypt_secret(plaintext: str) -> str:
    if not plaintext:
        return ""
    return get_multi_fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_secret(ciphertext: str) -> str:
    if not ciphertext:
        return ""
    try:
        return get_multi_fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError("Secret konnte mit aktuellem FERNET_MASTER_KEY nicht entschlüsselt werden.") from exc


async def set_secret_config(key: str, plaintext: str) -> None:
    encrypted = encrypt_secret(plaintext)
    await set_config_value(key, encrypted, is_encrypted=True)


async def get_secret_config(key: str) -> str:
    res = await get_config_raw(key)
    if not res:
        return ""
    value, is_encrypted = res
    return decrypt_secret(value) if is_encrypted else value


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def constant_time_compare(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def get_or_create_bootstrap_token() -> str:
    global _RUNTIME_BOOTSTRAP_TOKEN
    settings = get_settings()
    if settings.setup_bootstrap_token.strip():
        return settings.setup_bootstrap_token.strip()
    if _RUNTIME_BOOTSTRAP_TOKEN is None:
        _RUNTIME_BOOTSTRAP_TOKEN = secrets.token_urlsafe(24)
        print(
            "\n"
            "========================================================================\n"
            f"  FIRST-RUN SETUP BOOTSTRAP TOKEN: {_RUNTIME_BOOTSTRAP_TOKEN}\n"
            "  Öffne /setup im Browser und gib diesen Token ein.\n"
            "========================================================================\n",
            flush=True,
        )
    return _RUNTIME_BOOTSTRAP_TOKEN


def verify_bootstrap_token(candidate: str) -> bool:
    expected = get_or_create_bootstrap_token()
    return constant_time_compare(candidate.strip(), expected)


def _get_serializer() -> URLSafeTimedSerializer:
    settings = get_settings()
    return URLSafeTimedSerializer(settings.session_secret, salt="autopilot-session")


def sign_session_cookie(payload: dict) -> str:
    return _get_serializer().dumps(payload)


def verify_session_cookie(token: str, max_age_seconds: int = 28800) -> dict | None:
    if not token:
        return None
    try:
        data = _get_serializer().loads(token, max_age=max_age_seconds)
        return data if isinstance(data, dict) else None
    except (BadSignature, SignatureExpired):
        return None
