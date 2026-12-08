import json
from pathlib import Path
from typing import Any

from fastapi import Request

_I18N_DIR = Path(__file__).resolve().parent
_TRANSLATIONS: dict[str, dict[str, str]] = {}

for _lang in ("de", "en"):
    _file = _I18N_DIR / f"{_lang}.json"
    if _file.exists():
        _TRANSLATIONS[_lang] = json.loads(_file.read_text(encoding="utf-8"))
    else:
        _TRANSLATIONS[_lang] = {}

SUPPORTED_LANGS = ("de", "en")


def t(key: str, lang: str = "de", **kwargs: Any) -> str:
    chosen = lang if lang in SUPPORTED_LANGS else "de"
    text = _TRANSLATIONS.get(chosen, {}).get(key) or _TRANSLATIONS.get("de", {}).get(key) or key
    if kwargs:
        try:
            return text.format(**kwargs)
        except Exception:
            return text
    return text


def get_request_lang(request: Request, user_lang: str | None = None) -> str:
    if user_lang in SUPPORTED_LANGS:
        return user_lang  # type: ignore[return-value]
    cookie_lang = request.cookies.get("ui_lang", "").lower()
    if cookie_lang in SUPPORTED_LANGS:
        return cookie_lang
    accept = request.headers.get("accept-language", "").lower()
    if accept.startswith("en") or ",en" in accept:
        return "en"
    return "de"
