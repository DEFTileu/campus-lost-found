from datetime import date

from lostfound.config import Community

# Keep each key's three translations together.
_TEXT = {
    "help": (
        "Напишите, что потеряли или нашли, и пришлите фото, если оно есть. /my покажет ваши тикеты.",
        "Нені жоғалтқаныңызды не тапқаныңызды жазыңыз. Фото болса, жіберіңіз. /my өтінімдеріңізді көрсетеді.",
        "Tell me what you lost or found. Add a photo if you have one. Use /my to see your tickets.",
    ),
    "my": ("Мои тикеты", "Менің өтінімдерім", "My tickets"),
    "empty": ("У вас пока нет тикетов.", "Әзірге өтініміңіз жоқ.", "You don’t have any tickets yet."),
    "app": ("Открыть Mini App", "Mini App ашу", "Open Mini App"),
    "confirm": ("Вот что я понял", "Менің түсінгенім", "Here’s what I understood"),
    "save": ("Сохранить", "Сақтау", "Save"),
    "fix": ("Исправить", "Түзету", "Edit"),
    "publish": ("Опубликовать в канале", "Арнада жариялау", "Post to the channel"),
    "saved": ("Тикет сохранён.", "Өтінім сақталды.", "Ticket saved."),
    "invalid": (
        "Это действие уже недоступно. Откройте актуальную карточку через /my.",
        "Бұл әрекет енді қолжетімсіз. Жаңа карточканы /my арқылы ашыңыз.",
        "This action is no longer available. Open the latest card with /my.",
    ),
    "lost": ("Потеря", "Жоғалған зат", "Lost"),
    "found": ("Находка", "Табылған зат", "Found"),
    "place": ("Место", "Орын", "Place"),
    "date": ("Дата", "Күні", "Date"),
    "details": ("Приметы", "Белгілері", "Details"),
    "closed": ("Закрыт", "Жабылды", "Closed"),
    "returned": ("Вернулась", "Қайтарылды", "Returned"),
    "return_question": ("Точно вернулась?", "Зат шынымен қайтарылды ма?", "Did you get it back?"),
    "return_yes": ("Да, точно", "Иә, қайтарылды", "Yes, I did"),
    "close": ("Закрыть", "Жабу", "Close"),
    "done": ("Готово.", "Дайын.", "Done."),
    "mine": ("Это моя", "Бұл менікі", "That’s mine"),
    "i_found": ("Я нашёл", "Мен таптым", "I found it"),
    "open_post": ("Открыть пост", "Жазбаны ашу", "Open post"),
    "accept": ("Поделиться контактом", "Байланыс дерегін бөлісу", "Share contact"),
    "decline": ("Отклонить", "Қабылдамау", "Decline"),
    "claim_sent": ("Заявка отправлена.", "Сұрау жіберілді.", "Request sent."),
    "match_card": ("Возможно, это ваша вещь.", "Бұл сіздің затыңыз болуы мүмкін.", "This might be yours."),
    "claim_card": ("Кто-то узнал свою вещь.", "Біреу өз затын таныды.", "Someone recognized their item."),
    "claim_reminder": (
        "Ответьте на заявку, если вещь ещё у вас.",
        "Зат әлі сізде болса, сұрауға жауап беріңіз.",
        "Please respond if you still have the item.",
    ),
    "claim_declined": (
        "Нашедший отклонил заявку.", "Затты тапқан адам сұрауды қабылдамады.", "The finder declined your request.",
    ),
    "claim_expired": (
        "Срок ожидания ответа истёк.", "Жауап күту уақыты аяқталды.", "The request expired.",
    ),
    "claim_reset": (
        "Тикет изменился. Проверьте совпадение ещё раз.",
        "Өтінім өзгерді. Сәйкестікті қайта тексеріңіз.",
        "The ticket changed. Please check the match again.",
    ),
    "contacts": ("Вот с кем можно связаться.", "Мына адаммен байланыса аласыз.", "Here’s who to contact."),
    "contact_link": ("Написать в Telegram", "Telegram-да жазу", "Message on Telegram"),
    "ask_phone": (
        "Поделитесь своим номером, чтобы второй участник мог с вами связаться.",
        "Екінші адам сізбен байланыса алуы үшін нөміріңізді жіберіңіз.",
        "Share your phone number so the other person can reach you.",
    ),
    "phone": ("Поделиться номером", "Нөмірді жіберу", "Share my number"),
    "phone_saved": ("Номер сохранён.", "Нөмір сақталды.", "Number saved."),
    "phone_invalid": (
        "Отправьте свой номер кнопкой «Поделиться номером».",
        "Өз нөміріңізді «Нөмірді жіберу» батырмасымен жіберіңіз.",
        "Use the Share my number button to send your own number.",
    ),
    "still_looking": ("Всё ещё ищете?", "Әлі іздеп жүрсіз бе?", "Still looking?"),
    "looking_yes": ("Ещё ищу", "Әлі іздеп жүрмін", "Still looking"),
    "looking_no": ("Больше не ищу", "Енді іздемеймін", "No longer looking"),
}
_LANGUAGE_INDEX = {"ru": 0, "kk": 1, "en": 2}


def language(community: Community, code: str | None) -> str:
    return code if code in community.languages else community.default_language


def tr(lang: str, key: str) -> str:
    return _TEXT[key][_LANGUAGE_INDEX.get(lang, 2)]


def item_summary(
    lang: str, kind: str | None, item: str | None, place: str | None,
    date_from: date | None, date_to: date | None,
) -> str:
    heading = ": ".join(filter(None, (tr(lang, kind) if kind else None, item)))
    dates = " – ".join(dict.fromkeys(str(d) for d in (date_from, date_to) if d))
    return "\n".join(filter(None, (
        heading,
        f"{tr(lang, 'place')}: {place}" if place else "",
        f"{tr(lang, 'date')}: {dates}" if dates else "",
    )))
