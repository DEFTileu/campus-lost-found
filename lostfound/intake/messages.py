from lostfound.domain import Button, Draft, IntakeReply
from lostfound.locales import texts


def message(language: str, key: str) -> str:
    return texts(language, "intake")[key]


def confirmation(draft: Draft, token: str) -> IntakeReply:
    strings = texts(draft.original_lang, "intake")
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

