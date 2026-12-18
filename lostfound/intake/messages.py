from lostfound.domain import Button, Draft, IntakeReply

# These strings also cover replies that must work while the model is offline.
_MESSAGES = {
    "ru": {
        "slow": "Сейчас медленно думаю, попробуйте через минуту.",
        "stale": "Эта карточка больше не действительна.",
        "own_post": "Это ваша собственная заявка. Кнопку в канале нажимает тот, кто потерял или нашёл эту вещь.",
        "post_closed": "Эта заявка уже закрыта: вещь вернули владельцу или заявку сняли.",
        "form_invalid": "Проверьте поля формы и даты.",
        "fix": "Что поменять?",
        "kind": "Вы потеряли или нашли вещь?",
        "item": "Какую вещь вы можете описать?",
        "conflicts": "Что точнее описывает вещь: текст или фото?",
        "date": "Когда вы потеряли или нашли вещь? Можно ответить «не помню».",
        "where": "Где примерно это было? Можно ответить «не знаю».",
        "required": "Укажите, потеряли вы вещь или нашли, и опишите её.",
        "counter_lost": "Опишите вещь, которую вы потеряли.",
        "counter_found": "Опишите вещь, которую вы нашли.",
        "confirm": "Вот что я понял",
        "saved": "Тикет сохранён.",
        "save": "Сохранить",
        "change": "Исправить",
        "publish": "Опубликовать в канале",
        "lost": "Потеря",
        "found": "Находка",
        "place": "Место",
        "when": "Дата",
        "unknown": "неизвестна",
        "details": "Приметы",
        "photos": "Фото",
        "review": "Проверьте",
        "photo_private": "⚠️ На фото, похоже, есть личные данные: документ, лицо или подпись. В ИИ я его не "
                         "отправлял. Перед публикацией фото посмотрит администратор.",
        "photo_unchecked": "⚠️ Фото не удалось проверить. Перед публикацией его посмотрит администратор.",
    },
    "kk": {
        "slow": "Қазір баяу жауап беріп тұрмын, бір минуттан кейін қайталап көріңіз.",
        "stale": "Бұл карточка енді жарамсыз.",
        "own_post": "Бұл сіздің өз өтінішіңіз. Арнадағы түймені осы затты жоғалтқан немесе тапқан адам басады.",
        "post_closed": "Бұл өтініш жабылған: зат иесіне қайтарылды немесе өтініш алынып тасталды.",
        "form_invalid": "Пішіндегі өрістер мен күндерді тексеріңіз.",
        "fix": "Нені өзгерту керек?",
        "kind": "Затты жоғалттыңыз ба, әлде тауып алдыңыз ба?",
        "item": "Қандай зат екенін сипаттап бере аласыз ба?",
        "conflicts": "Затты мәтін дәлірек сипаттай ма, әлде сурет пе?",
        "date": "Затты қашан жоғалттыңыз немесе тауып алдыңыз? «Есімде жоқ» деуге болады.",
        "where": "Бұл шамамен қай жерде болды? «Білмеймін» деуге болады.",
        "required": "Затты жоғалтқаныңызды немесе тапқаныңызды көрсетіп, оны сипаттаңыз.",
        "counter_lost": "Жоғалтқан затыңызды сипаттаңыз.",
        "counter_found": "Тауып алған затыңызды сипаттаңыз.",
        "confirm": "Менің түсінгенім",
        "saved": "Өтінім сақталды.",
        "save": "Сақтау",
        "change": "Түзету",
        "publish": "Арнада жариялау",
        "lost": "Жоғалған зат",
        "found": "Табылған зат",
        "place": "Орын",
        "when": "Күні",
        "unknown": "белгісіз",
        "details": "Белгілері",
        "photos": "Сурет",
        "review": "Тексеріңіз",
        "photo_private": "⚠️ Фотода жеке деректер бар сияқты: құжат, бет-әлпет не қолтаңба. Оны ЖИ-ге "
                         "жібермедім. Жарияламас бұрын фотоны әкімші қарайды.",
        "photo_unchecked": "⚠️ Фотоны тексеру мүмкін болмады. Жарияламас бұрын оны әкімші қарайды.",
    },
    "en": {
        "slow": "I'm thinking slowly right now. Please try again in a minute.",
        "stale": "This confirmation card is no longer valid.",
        "own_post": "This is your own request. The channel button is for the person who lost or found this item.",
        "post_closed": "This request is already closed: the item was returned or the request was withdrawn.",
        "form_invalid": "Check the form fields and dates.",
        "fix": "What should I change?",
        "kind": "Did you lose or find the item?",
        "item": "What item can you describe?",
        "conflicts": "Which describes the item more accurately, the text or the photo?",
        "date": "When did you lose or find it? You can say “I don't remember.”",
        "where": "Where was it, roughly? You can say “I don't know.”",
        "required": "Say whether you lost or found the item and describe it.",
        "counter_lost": "Describe the item you lost.",
        "counter_found": "Describe the item you found.",
        "confirm": "Here's what I understood",
        "saved": "Ticket saved.",
        "save": "Save",
        "change": "Fix",
        "publish": "Publish to channel",
        "lost": "Lost",
        "found": "Found",
        "place": "Place",
        "when": "Date",
        "unknown": "unknown",
        "details": "Details",
        "photos": "Photos",
        "review": "Please check",
        "photo_private": "⚠️ The photo seems to show personal data: a document, a face or a signature. I did "
                         "not send it to the AI. An admin will look at it before it is published.",
        "photo_unchecked": "⚠️ The photo could not be checked. An admin will look at it before it is published.",
    },
}


def message(language: str, key: str) -> str:
    return _MESSAGES.get(language, _MESSAGES["en"])[key]


def confirmation(draft: Draft, token: str) -> IntakeReply:
    strings = _MESSAGES.get(draft.original_lang, _MESSAGES["en"])
    fields = draft.fields
    lines = [strings["confirm"], f'{strings[fields.kind]} · {fields.item}']
    if draft.original_text:
        lines.append(draft.original_text)
    attrs = fields.attributes
    details = ", ".join(v for v in [*attrs.colors, attrs.brand, attrs.model, *attrs.marks] if v)
    if details:
        lines.append(f'{strings["details"]} · {details}')
    if fields.place_text:
        lines.append(f'{strings["place"]} · {fields.place_text}')
    dates = strings["unknown"]
    if fields.date_from:
        dates = fields.date_from.isoformat()
        if fields.date_to != fields.date_from:
            dates += f" – {fields.date_to.isoformat()}"
    if fields.time_text:
        dates = fields.time_text if dates == strings["unknown"] else f"{dates}, {fields.time_text}"
    lines.append(f'{strings["when"]} · {dates}')
    if draft.photo_keys:
        lines.append(f'{strings["photos"]} · {len(draft.photo_keys)}')
    lines.extend(f'{strings["review"]} · {conflict}' for conflict in fields.conflicts)
    if draft.photo_keys and draft.review_reason in ("photo_private", "photo_unchecked"):
        lines.append(strings[draft.review_reason])
    suffix = f"{draft.id.hex}:{draft.version}"
    buttons = [
        Button(text=strings["save"], action=f"d:s:{suffix}"),
        Button(text=strings["change"], action=f"d:f:{suffix}"),
    ]
    if draft.channel == "bot":
        checked = draft.publish_to_channel
        buttons.append(Button(
            text=f'{"☑" if checked else "☐"} {strings["publish"]}',
            action=f"p:{int(not checked)}:{suffix}",
        ))
    return IntakeReply(
        kind="confirm", text="\n".join(lines), draft=draft, confirm_token=token, buttons=buttons,
    )

