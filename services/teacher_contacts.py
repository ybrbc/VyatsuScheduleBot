"""Validate allowed public contact formats, without performing network requests."""

import re
from urllib.parse import urlsplit

LABELS = {"tg": "Telegram", "vk": "ВКонтакте", "email": "Почта"}


def normalize_contact(kind, value):
    value = value.strip()
    if len(value) > 254 or not value or any(c.isspace() for c in value):
        raise ValueError("Некорректный контакт")
    if kind == "email":
        if not re.fullmatch(
            r"[A-Za-z0-9.!#$%&\'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+",
            value,
        ):
            raise ValueError("Укажите адрес электронной почты")
        local, domain = value.rsplit("@", 1)
        return local + "@" + domain.lower()
    if kind not in ("tg", "vk"):
        raise ValueError("Неизвестный тип контакта")
    host = "t.me" if kind == "tg" else "vk.com"
    if value.startswith("@"):
        value = value[1:]
    if value.startswith(host + "/"):
        value = "https://" + value
    if "://" in value:
        parts = urlsplit(value)
        if (
            parts.scheme not in ("http", "https")
            or parts.netloc.lower() != host
            or parts.query
            or parts.fragment
        ):
            raise ValueError(f"Укажите публичный профиль {host}")
        value = parts.path.strip("/")
    pattern = r"[A-Za-z0-9_]{5,32}" if kind == "tg" else r"[A-Za-z0-9_.]{2,64}"
    if not re.fullmatch(pattern, value) or value.lower() in {
        "joinchat",
        "share",
        "login",
        "feed",
        "settings",
    }:
        raise ValueError(f"Укажите публичный профиль {host}")
    return f"https://{host}/{value.lower()}"
