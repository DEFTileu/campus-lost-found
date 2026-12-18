from datetime import UTC, datetime
from uuid import uuid4

from lostfound.core.service import _public_card
from lostfound.domain import Attributes, Ticket
from lostfound.redact import redact


def test_redact_removes_contacts_and_names():
    text = "Потеряла шапку у библиотеки, пишите @aigerim_k или +7 701 123 45 67. Меня зовут Айгерим"
    clean = redact(text)
    assert "@aigerim_k" not in clean and "701" not in clean and "Айгерим" not in clean
    assert "шапку у библиотеки" in clean


def test_redact_keeps_a_lost_phone_but_drops_a_phone_label():
    assert redact("Телефон, Apple, чёрный чехол") == "Телефон, Apple, чёрный чехол"
    assert redact("Lost my phone near E301") == "Lost my phone near E301"
    assert redact("Нашёл ключи. Телефон: восемь семь ноль один") == "Нашёл ключи."


def _ticket(category, text):
    now = datetime.now(UTC)
    return Ticket(
        id=uuid4(), version=1, owner_tg_id=1, source="bot", kind="lost", status="open", item="hat",
        item_category=category, attributes=Attributes(), place_text=None, date_from=None, date_to=None,
        date_status="unknown", original_text=text, original_lang="ru", user_corrections={}, photo_keys=[],
        photo_description=None, normalized_description=None, norm_status="ok", photo_status="none",
        publish_to_channel=False, channel_message_id=None, created_at=now, updated_at=now,
        last_confirmed_at=now, closed_at=None, close_reason=None,
    )


def test_public_card_never_shows_contacts_or_document_text():
    assert "@me_here" not in _public_card(_ticket("clothing", "синяя шапка, пишите @me_here")).original_text
    assert _public_card(_ticket("id_card", "студенческий Иванова Ивана")).original_text == ""


def test_redact_cuts_only_the_name_not_the_rest_of_the_sentence():
    text = ("hello my name is Anthony Livuza, I lost my vaseline bottle 20 minutes ago today at 11:45 "
            "at F block on the second floor stairs. please help me spread awareness")
    clean = redact(text)
    assert "Anthony" not in clean and "Livuza" not in clean
    assert "I lost my vaseline bottle 20 minutes ago today at 11:45 at F block" in clean
    assert "Айгерим" not in redact("меня зовут Айгерим Сапарова потеряла шапку")
    assert "потеряла шапку" in redact("меня зовут Айгерим Сапарова, потеряла шапку")
    assert redact("Пишите в whatsapp, шапка у меня") == "Пишите в , шапка у меня"
