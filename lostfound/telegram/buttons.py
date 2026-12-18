import re
from uuid import UUID

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

_VERSIONED = {"d:s", "d:f"}
# m:d shows the decline reasons: m:w another item, m:g already returned, m:k left at the desk, m:b back.
# f:y the photo shows no personal data, f:n send without the photo.
_UNVERSIONED = {
    "b:i", "b:y", "b:n", "b:a", "b:d", "c:h", "c:H", "c:r", "c:R", "c:x",
    "c:y", "c:n", "f:y", "f:n", "m:n", "m:c", "m:a", "m:d", "m:w", "m:g", "m:k", "m:b", "t:r", "t:R", "t:y", "t:n", "t:x",
}
_HEX = re.compile(r"[0-9a-fA-F]{32}")


def parse_callback(data: str) -> tuple[str, UUID, int | None] | None:
    if len(data.encode()) > 64:
        return None
    parts = data.split(":")
    if len(parts) not in (3, 4) or not _HEX.fullmatch(parts[2]):
        return None
    action = ":".join(parts[:2])
    ident = UUID(hex=parts[2])
    if len(parts) == 3 and action in _UNVERSIONED:
        return action, ident, None
    if len(parts) == 4 and action in _VERSIONED and re.fullmatch(r"[1-9][0-9]*", parts[3]):
        return action, ident, int(parts[3])
    return None


def callback_data(action: str, ident: UUID, version: int | None = None) -> str:
    data = f"{action}:{ident.hex}"
    if version is not None:
        data += f":{version}"
    if parse_callback(data) is None:
        raise ValueError("Invalid Telegram callback")
    return data


def parse_deep_link(data: str) -> tuple[str, UUID] | None:
    prefix, _, ident = data.partition("_")
    if prefix in {"c", "f", "m"} and _HEX.fullmatch(ident):
        return prefix, UUID(hex=ident)
    return None


def button(text: str, action: str, ident: UUID, version: int | None = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=callback_data(action, ident, version))


def keyboard(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=list(rows))


def channel_id(value: str) -> int | str:
    return int(value) if value.lstrip("-").isdecimal() else value


def channel_url(channel: str) -> str | None:
    return f"https://t.me/{channel[1:]}" if channel.startswith("@") else None


def channel_post_url(channel: str, message_id: int | None) -> str | None:
    if not message_id:
        return None
    if channel.startswith("@"):
        return f"https://t.me/{channel[1:]}/{message_id}"
    if channel.startswith("-100") and channel[4:].isdigit():
        return f"https://t.me/c/{channel[4:]}/{message_id}"
    return None
