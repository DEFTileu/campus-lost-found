from datetime import date

from aiogram.utils.formatting import CustomEmoji, Text, as_list

from lostfound.config import Community

# Keep each key's three translations together.
_TEXT = {
    "dispute": ("Не получил", "Алмадым", "Not received"),
    "handed": ("Я передал вещь", "Затты бердім", "I handed it over"),
    "received": ("Я получил вещь", "Затты алдым", "I received it"),
    "waiting": ("Ждём подтверждения владельца", "Иесінің растауын күтеміз", "Waiting for the owner"),
    "confirm_receipt": (
        "Вы получили вещь? Если не ответите, через неделю возврат засчитается.",
        "Затты алдыңыз ба? Жауап бермесеңіз, бір аптадан кейін қайтарылды деп есептеледі.",
        "Did you receive your item? If you don't answer, it counts as returned in a week.",
    ),
    "help": (
        "Напишите, что потеряли или нашли, и пришлите фото, если оно есть. /my покажет ваши тикеты.",
        "Нені жоғалтқаныңызды не тапқаныңызды жазыңыз. Фото болса, жіберіңіз. /my өтінімдеріңізді көрсетеді.",
        "Tell me what you lost or found. Add a photo if you have one. Use /my to see your tickets.",
    ),
    "my": ("Мои тикеты", "Менің өтінімдерім", "My tickets"),
    "empty": ("У вас пока нет тикетов.", "Әзірге өтініміңіз жоқ.", "You don’t have any tickets yet."),
    "app": ("Открыть Mini App", "Mini App ашу", "Open Mini App"),
    "channel": ("Канал с объявлениями", "Хабарландыру арнасы", "Announcements channel"),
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
    "returned_owner": ("Вернулась владельцу", "Иесіне қайтарылды", "Returned to owner on"),
    "masked": ("Личные данные скрыты", "Жеке деректер жасырылды", "Personal details hidden"),
    "document": ("Документ", "Құжат", "Document"),
    "handover_question": ("Передали вещь владельцу?", "Затты иесіне бердіңіз бе?", "Did you hand it over?"),
    "return_question": ("Точно вернулась?", "Зат шынымен қайтарылды ма?", "Did you get it back?"),
    "return_yes": ("Да, точно", "Иә, қайтарылды", "Yes, I did"),
    "close": ("Закрыть", "Жабу", "Close"),
    "done": ("Готово.", "Дайын.", "Done."),
    "mine": ("Это моя", "Бұл менікі", "That’s mine"),
    "i_found": ("Я нашёл", "Мен таптым", "I found it"),
    "open_post": ("Открыть пост", "Жазбаны ашу", "Open post"),
    "accept": ("Поделиться контактом", "Байланыс дерегін бөлісу", "Share contact"),
    "decline": ("Отклонить", "Қабылдамау", "Decline"),
    "working_photo": (
        "Смотрю фото, это займёт до 30 секунд.",
        "Фотоны қарап жатырмын, 30 секундқа дейін созылады.",
        "Looking at the photo, this takes up to 30 seconds.",
    ),
    "claim_sent": (
        "Запрос отправлен тому, кто нашёл вещь. Когда он подтвердит, бот пришлёт вам его контакт.",
        "Сұрау затты тапқан адамға жіберілді. Ол растаған соң бот сізге оның байланысын жібереді.",
        "Your request went to the person who found the item. Once they confirm, the bot will send you their contact.",
    ),
    "match_card": (
        "Похоже, нашли вашу вещь. Сравните фото и описание. Если это она, нажмите «Это моя», и бот спросит нашедшего.",
        ("Сіздің затыңыз табылған сияқты. Фото мен сипаттаманы салыстырыңыз. Бұл сол зат болса, «Бұл менікі» "
        "түймесін басыңыз, бот тапқан адамнан сұрайды."),
        ("Your item may have been found. Compare the photo and description. If it is yours, tap “That’s mine” "
        "and the bot will ask the finder."),
    ),
    "claim_card": (
        ("Человек, который потерял эту вещь, думает, что вы её нашли. Сравните с вашей находкой. Если совпадает, "
        "поделитесь контактом, чтобы договориться о встрече."),
        ("Осы затты жоғалтқан адам оны сіз тапты деп ойлайды. Өз олжаңызбен салыстырыңыз. Сәйкес келсе, "
        "кездесуге келісу үшін байланысыңызбен бөлісіңіз."),
        ("The person who lost this item thinks you found it. Compare it with what you found. If it matches, "
        "share your contact to arrange the handover."),
    ),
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


_MONTHS = {
    "ru": ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября",
           "октября", "ноября", "декабря"),
    "kk": ("қаңтар", "ақпан", "наурыз", "сәуір", "мамыр", "маусым", "шілде", "тамыз", "қыркүйек",
           "қазан", "қараша", "желтоқсан"),
    "en": ("January", "February", "March", "April", "May", "June", "July", "August", "September",
           "October", "November", "December"),
}


def human_dates(lang: str, date_from: date | None, date_to: date | None) -> str:
    """9 декабря · 1–7 декабря · 30 ноября – 6 декабря (campus items: the year is implied)."""
    first, last = date_from or date_to, date_to or date_from
    if first is None or last is None:
        return ""
    months = _MONTHS.get(lang, _MONTHS["en"])
    def day(d: date) -> str:
        return f"{d.day} {months[d.month - 1]}"
    if first == last:
        return day(first)
    if (first.year, first.month) == (last.year, last.month):
        return f"{first.day}–{day(last)}"
    return f"{day(first)} – {day(last)}"


_EMOJI = {"found": "📦", "lost": "🔎", "returned": "✅", "place": "📍", "date": "🗓"}


def badge(community: Community, lang: str, name: str) -> Text | None:
    """A word badge built from custom emoji tiles; the first tile's fallback carries the meaning."""
    tiles = community.emoji.badges.get(name, {}).get(lang)
    if not tiles:
        return None
    return Text(*(CustomEmoji(_EMOJI[name] if i == 0 else "▫️", custom_emoji_id=tile) for i, tile in enumerate(tiles)))


def item_summary(
    lang: str, community: Community, kind: str | None, item: str | None, place: str | None,
    date_from: date | None, date_to: date | None, time: str | None = None,
) -> Text:
    icons = community.emoji.icons

    def fact(name: str, value: str | None) -> Text | str | None:
        if not value:
            return None
        if name in icons:
            return Text(CustomEmoji(_EMOJI[name], custom_emoji_id=icons[name]), " ", value)
        return f"{tr(lang, name)}: {value}"

    head = badge(community, lang, kind) if kind else None
    lines = [head, item] if head else [": ".join(filter(None, (tr(lang, kind) if kind else None, item)))]
    dates = ", ".join(filter(None, (human_dates(lang, date_from, date_to), time)))
    return as_list(*filter(None, (*lines, fact("place", community.place_label(place)), fact("date", dates))))
