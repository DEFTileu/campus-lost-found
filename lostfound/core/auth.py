import hmac
import json
from time import time
from urllib.parse import parse_qsl

from ..domain import Actor


def verify_init_data(init_data: str, bot_token: str) -> Actor:
    if not bot_token:
        raise ValueError("Telegram authentication is not configured.")
    entries = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True, errors="strict")
    values = dict(entries)
    if len(values) != len(entries) or any(
        "\n" in key or "=" in key or "\n" in value for key, value in entries
    ):
        raise ValueError("Malformed Telegram init data.")

    received = values.pop("hash", "")
    data = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
    secret = hmac.digest(b"WebAppData", bot_token.encode(), "sha256")
    expected = hmac.digest(secret, data.encode(), "sha256").hex()
    if not hmac.compare_digest(expected.encode(), received.encode()):
        raise ValueError("Invalid Telegram init data signature.")

    try:
        age = time() - int(values["auth_date"])
        if not 0 <= age <= 86_400:
            raise ValueError("Telegram init data is outside its 24-hour validity window.")
        user = json.loads(values["user"])
        tg_id = user["id"]
        if type(tg_id) is not int or not 0 < tg_id < 2**63:
            raise ValueError("Invalid Telegram user id.")
        return Actor(tg_id=tg_id, username=user.get("username"), language_code=user.get("language_code"))
    except (KeyError, TypeError, OverflowError) as exc:
        raise ValueError("Malformed Telegram init data.") from exc
