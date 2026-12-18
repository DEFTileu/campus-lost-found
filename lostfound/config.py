"""Settings from .env (secrets, connections) and community.yaml (everything about the campus)."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .locales import locales


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    telegram_bot_token: str = ""
    telegram_channel_id: str = ""
    telegram_webhook_secret: str = ""
    public_base_url: str = ""

    database_url: str = "postgresql://lostfound:lostfound@localhost:5432/lostfound"
    photo_dir: Path = Path("./photos")
    app_secret: str = ""

    llm_provider: Literal["ollama", "openai_compatible", "anthropic"] = "ollama"
    llm_base_url: str = "http://localhost:11434"
    llm_api_key: str = ""
    # A local Ollama vision model that checks texts and photos for personal data before anything goes
    # to a cloud model; a photo it flags never leaves the server.
    privacy_model: str = ""
    llm_log: bool = False  # print every model request and answer to the app log
    llm_reasoning_effort: str = ""  # sent to cloud APIs when set: "low" for Gemini, Claude's effort level
    text_model: str = "qwen3:4b-instruct"
    embed_model: str = "qwen3-embedding:4b"
    vision_model: str = "qwen3-vl:8b-instruct"

    community_file: Path = Path("./community.yaml")
    admin_tg_ids: str = ""  # comma-separated Telegram ids

    @property
    def admin_ids(self) -> set[int]:
        return {int(x) for x in self.admin_tg_ids.replace(" ", "").split(",") if x}


class Limits(BaseModel):
    open_tickets_per_user: int = 5
    alerts_per_ticket_per_day: int = 5
    search_top_k: int = 5
    receipt_confirm_days: int = Field(default=7, ge=1)
    ttl_days: int = 30
    stale_answer_days: int = 3
    claim_reminder_hours: int = 48
    claim_expire_after_reminder_hours: int = 24
    phone_wait_hours: int = 48
    recreate_cooldown_hours: int = 24
    max_intake_questions: int = 6


class ChannelPrefs(BaseModel):
    publish_by_default: bool = True


class EmojiSet(BaseModel):
    """Telegram custom emoji IDs. Bots can send them only if the bot owner has Telegram Premium."""
    badges: dict[str, dict[str, list[str]]] = Field(default_factory=dict)  # found/lost/returned -> language -> tiles
    icons: dict[str, str] = Field(default_factory=dict)  # place/date -> one emoji


class Community(BaseModel):
    name: str = "Lost & Found"
    timezone: str = "UTC"
    languages: list[str] = Field(default_factory=lambda: ["en"])
    places: dict[str, list[str]] = Field(default_factory=dict)
    categories: list[str] = Field(default_factory=lambda: ["other"])
    brand_synonyms: dict[str, list[str]] = Field(default_factory=dict)
    limits: Limits = Field(default_factory=Limits)
    channel: ChannelPrefs = Field(default_factory=ChannelPrefs)
    emoji: EmojiSet = Field(default_factory=EmojiSet)
    desk: dict[str, str] = Field(default_factory=dict)  # language -> where and when the desk takes items

    @field_validator("languages")
    @classmethod
    def _languages_have_texts(cls, languages: list[str]) -> list[str]:
        if missing := [lang for lang in languages if lang not in locales()]:
            raise ValueError(f"no texts for {', '.join(missing)}: copy locales/en.json to locales/<code>.json")
        return languages

    @property
    def default_language(self) -> str:
        return self.languages[0]

    def desk_text(self, lang: str) -> str | None:
        return self.desk.get(lang) or self.desk.get(self.default_language)

    def place_label(self, place: str | None) -> str | None:
        """Messages show a canonical place by its first alias, so write that one in the channel language."""
        if not place:
            return place
        name = (self.places.get(place) or [place])[0]
        return name[:1].upper() + name[1:]


def load_community(path: Path) -> Community:
    if not path.exists():
        path = Path(__file__).resolve().parents[1] / "community.example.yaml"
    return Community.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")) or {})


@lru_cache
def settings() -> Settings:
    return Settings()


@lru_cache
def community() -> Community:
    return load_community(settings().community_file)
