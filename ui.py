"""Внешний вид бота: тексты уведомлений, экраны меню и клавиатуры.

Здесь только чистые функции без обращений к Telegram и базе.
"""
import difflib
import json
import logging
import re
from html import escape, unescape
from typing import Union

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

logger = logging.getLogger(__name__)

REPO_URL = "https://github.com/Userproot/Free-spy"
DEPLOY_URL = f"https://render.com/deploy?repo={REPO_URL}"

# Лимиты Telegram считаются в единицах UTF-16 уже после разбора разметки.
MESSAGE_LIMIT = 4096
CAPTION_LIMIT = 1024
# Запас на заголовок, имя и источник пересылки.
QUOTE_LIMIT = 3300

# (именительный падеж, "Удалено"/"Удалён"/"Удалена", "Изменено"/...)
MEDIA_NAMES = {
    "text": "сообщение",
    "photo": "фото",
    "video": "видео",
    "voice": "голосовое",
    "video_note": "видеосообщение",
    "document": "документ",
    "audio": "аудио",
    "sticker": "стикер",
    "animation": "GIF",
}
_MASCULINE = {"document", "sticker", "animation"}


def _verb(kind: str, media_type: str) -> str:
    if kind == "delete":
        return "Удалён" if media_type in _MASCULINE else "Удалено"
    return "Изменён" if media_type in _MASCULINE else "Изменено"


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def visible_len(html: str) -> int:
    """Длина сообщения так, как её считает Telegram: без тегов."""
    return utf16_len(unescape(re.sub(r"<[^>]+>", "", html)))


def split_text(text: str, limit: int = QUOTE_LIMIT) -> list[str]:
    """Режет текст на куски не длиннее limit, по возможности по переносам и пробелам."""
    chunks = []
    while utf16_len(text) > limit:
        cut, used = 0, 0
        for char in text:
            used += 2 if ord(char) > 0xFFFF else 1
            if used > limit:
                break
            cut += 1
        for sep in ("\n", " "):
            pos = text.rfind(sep, cut // 2, cut)
            if pos > 0:
                cut = pos + 1
                break
        chunks.append(text[:cut])
        text = text[cut:]
    if text or not chunks:
        chunks.append(text)
    return chunks


def pack(blocks: list[str], limit: int = MESSAGE_LIMIT) -> list[str]:
    """Собирает готовые HTML-блоки в минимум сообщений, не разрывая блоки."""
    messages, current = [], ""
    for block in blocks:
        joined = f"{current}\n\n{block}" if current else block
        if current and visible_len(joined) > limit:
            messages.append(current)
            current = block
        else:
            current = joined
    if current:
        messages.append(current)
    return messages


def _quote_html(inner: str, length: int) -> str:
    tag = "blockquote expandable" if length > 400 else "blockquote"
    return f"<{tag}>{inner}</blockquote>"


def quote(text: Union[str, None]) -> str:
    if not text:
        return "<blockquote><i>без текста</i></blockquote>"
    return _quote_html(escape(text), len(text))


def quote_blocks(text: Union[str, None], title: str = "") -> list[str]:
    """Цитата любой длины; заголовок ставится над первым куском."""
    blocks = [quote(chunk) for chunk in split_text(text or "")]
    if title:
        blocks[0] = f"{title}\n{blocks[0]}"
    return blocks


def diff_html(old: str, new: str) -> tuple[str, str]:
    """Подсвечивает правки: зачёркивает убранное, подчёркивает добавленное."""
    old_words = re.findall(r"\s+|\S+", old)
    new_words = re.findall(r"\s+|\S+", new)
    matcher = difflib.SequenceMatcher(None, old_words, new_words, autojunk=False)
    if matcher.ratio() < 0.4:
        return escape(old), escape(new)
    left, right = [], []
    for op, a1, a2, b1, b2 in matcher.get_opcodes():
        removed, added = escape("".join(old_words[a1:a2])), escape("".join(new_words[b1:b2]))
        if op == "equal":
            left.append(removed)
            right.append(added)
        else:
            if removed:
                left.append(f"<s>{removed}</s>")
            if added:
                right.append(f"<u>{added}</u>")
    return "".join(left), "".join(right)


def person(name: str, username: Union[str, None], user_id: Union[int, None]) -> str:
    parts = [f"<b>{escape(name or 'Без имени')}</b>"]
    if username:
        parts.append(f"@{escape(username)}")
    if user_id:
        parts.append(f"<code>{user_id}</code>")
    return " · ".join(parts)


def forward_line(forward_info: Union[str, None]) -> str:
    if not forward_info:
        return ""
    try:
        data = json.loads(forward_info)
        return f"\n↪️ Переслано от: {person(data['sender_name'], data.get('username'), data.get('sender_id'))}"
    except Exception as e:
        logger.warning(f"Failed to parse forward_info JSON: {e}")
        return ""


def render_event(item: dict, with_person: bool = True) -> list[str]:
    """HTML-блоки уведомления об удалении или правке.

    item: type, user_fullname, username, user_id, timestamp, media_type,
    old_text, new_text (для правки), forward_info, transcript.
    """
    kind, media_type = item["type"], item["media_type"]
    icon = "🗑" if kind == "delete" else "✏️"
    head = f"{icon} <b>{_verb(kind, media_type)} {MEDIA_NAMES.get(media_type, 'сообщение')}</b>"
    if with_person:
        head += f"\n👤 {person(item['user_fullname'], item.get('username'), item['user_id'])}"
    head += f"\n🕒 {item['timestamp']}{forward_line(item.get('forward_info'))}"

    old, new = item.get("old_text") or "", item.get("new_text") or ""
    blocks = []
    if kind == "edit":
        if utf16_len(old) + utf16_len(new) <= QUOTE_LIMIT and old and new:
            old_html, new_html = diff_html(old, new)
            blocks = [
                f"<b>Было</b>\n{_quote_html(old_html, len(old))}\n"
                f"<b>Стало</b>\n{_quote_html(new_html, len(new))}"
            ]
        else:
            blocks = quote_blocks(old, "<b>Было</b>") + quote_blocks(new, "<b>Стало</b>")
    elif old or media_type == "text":
        blocks = quote_blocks(old)
    if item.get("transcript"):
        blocks += quote_blocks(item["transcript"], "🔤 <b>Расшифровка</b>")

    if not blocks:
        return [head]
    return [f"{head}\n\n{blocks[0]}"] + blocks[1:]


def render_deleted_group(items: list[dict]) -> list[str]:
    """Одно уведомление на пачку текстов, удалённых разом."""
    first = items[0]
    blocks = [
        f"🗑 <b>Удалено сообщений: {len(items)}</b>\n"
        f"👤 {person(first['user_fullname'], first.get('username'), first['user_id'])}"
    ]
    for item in items:
        title = f"🕒 {item['timestamp']}{forward_line(item.get('forward_info'))}"
        blocks += quote_blocks(item.get("old_text"), title)
    return pack(blocks)


def render_transcript(text: str, title: str = "🔤 <b>Расшифровка</b>") -> list[str]:
    return pack(quote_blocks(text, title))


# --- Меню ---------------------------------------------------------------

def _button(text: str, data: str, style: Union[str, None] = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data, style=style)


BACK = [_button("← Назад", "menu_home")]


def home_screen(connected: bool) -> tuple[str, InlineKeyboardMarkup]:
    status = (
        "🟢 <b>Подключён к вашему аккаунту</b>" if connected
        else "⚪️ <b>Ещё не подключён к аккаунту</b> — нажмите «Как подключить»"
    )
    text = (
        "👁 <b>Free Spy</b>\n"
        f"{status}\n\n"
        "🗑 <b>Удалённое и изменённое</b> — пришлю копию, если собеседник сотрёт или исправит сообщение.\n"
        "💾 <b>Одноразовые фото и видео</b> — ответьте на них в чате точкой.\n"
        "🎬 <b>Видео по ссылке</b> — отправьте мне ссылку, верну файл.\n"
        "🔤 <b>Голосовые в текст</b> — перешлите мне голосовое, кружок или аудио.\n"
        "🤖 <b>Доступ для ИИ</b> — Claude сможет читать ваши переписки через бота."
    )
    connect = _button("🔌 Как подключить", "menu_connect", None if connected else "primary")
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [connect],
        [_button("🤖 Доступ для ИИ", "menu_ai"), _button("⚙️ Настройки", "menu_settings")],
        [_button("🛡 Безопасность", "menu_security"), _button("🪞 Своя копия", "menu_mirror")],
    ])
    return text, keyboard


def connect_screen(bot_username: str) -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "🔌 <b>Как подключить</b>\n\n"
        "1. Откройте в Telegram <b>Изменить профиль → Автоматизация чатов</b>.\n"
        f"2. Добавьте бота <code>@{escape(bot_username)}</code>.\n"
        "3. Выберите чаты и разрешите читать сообщения. Чтобы бот убирал за вами точку "
        "после сохранения медиа, разрешите и удаление.\n\n"
        "Когда всё получится, я пришлю сообщение сюда."
    )
    return text, InlineKeyboardMarkup(inline_keyboard=[BACK])


SETTINGS = [
    # ключ, подпись, значение по умолчанию
    ("delete_reply", "Убирать точку после сохранения", 1),
    ("auto_transcribe", "Расшифровывать входящие голосовые", 0),
    ("notify_startup", "Сообщать о перезапусках", 1),
    ("notify_updates", "Новости бота", 1),
]


def settings_screen(settings: dict, transcription_ready: bool) -> tuple[str, InlineKeyboardMarkup]:
    rows = []
    for key, label, default in SETTINGS:
        if key == "auto_transcribe" and not transcription_ready:
            continue
        enabled = settings.get(key, default) == 1
        rows.append([_button(f"{'✅' if enabled else '▫️'} {label}", f"toggle_{key}")])
    text = "⚙️ <b>Настройки</b>\n\nНажмите на пункт, чтобы включить или выключить."
    return text, InlineKeyboardMarkup(inline_keyboard=rows + [BACK])


def ai_screen(enabled: bool, last_used: Union[str, None] = None) -> tuple[str, InlineKeyboardMarkup]:
    if not enabled:
        text = (
            "🤖 <b>Доступ для ИИ</b>\n\n"
            "Бот даст личную ссылку (MCP). Вставьте её в Claude или другого помощника, и он сможет "
            "искать и читать ваши переписки. Писать от вашего имени он не сможет.\n\n"
            "<b>Что изменится после включения</b>\n"
            "• Бот начнёт сохранять и ваши исходящие сообщения, чтобы ИИ видел диалог целиком.\n"
            "• Удалённые сообщения останутся в архиве с пометкой.\n"
            "• Всё, что ИИ прочитает, получит его разработчик.\n\n"
            "История копится с момента подключения бота: более ранние сообщения Telegram не отдаёт."
        )
        rows = [[_button("Включить доступ", "ai_enable", "primary")], BACK]
    else:
        text = (
            "🤖 <b>Доступ для ИИ включён</b>\n\n"
            f"Последнее обращение: {last_used or 'ещё не было'}\n\n"
            "Ссылку я храню только в виде отпечатка и повторно показать не могу. "
            "Потеряли её — выпустите новую, старая сразу перестанет работать.\n\n"
            "При отключении из архива удалятся ваши исходящие и сообщения, удалённые собеседниками."
        )
        rows = [
            [_button("Выпустить новую ссылку", "ai_enable")],
            [_button("Отключить доступ", "ai_disable", "danger")],
            BACK,
        ]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def ai_link_screen(url: str) -> tuple[str, InlineKeyboardMarkup]:
    safe = escape(url)
    text = (
        "🤖 <b>Ссылка для ИИ готова</b>\n\n"
        f"<code>{safe}</code>\n\n"
        "<b>Claude</b>\nНастройки → Коннекторы → Добавить свой коннектор → вставьте ссылку.\n\n"
        f"<b>Claude Code</b>\n<code>claude mcp add --transport http free-spy {safe}</code>\n\n"
        "⚠️ Ссылка работает как пароль: кто её знает, тот читает ваши переписки. "
        "Сохраните её и удалите это сообщение."
    )
    if not url.startswith("https://"):
        text += (
            "\n\nℹ️ У бота нет публичного адреса, поэтому ссылка сработает только на этом компьютере. "
            "Для Claude в браузере и телефоне задайте <code>PUBLIC_URL</code> с адресом https."
        )
    return text, InlineKeyboardMarkup(inline_keyboard=[BACK])


def security_screen(cleanup_days: int, transcription: str) -> tuple[str, InlineKeyboardMarkup]:
    voice = {
        "api": "Для расшифровки аудио отправляется во внешний сервис распознавания речи.",
        "local": "Голосовые расшифровываются на сервере бота и никуда не отправляются.",
    }.get(transcription, "Расшифровка голосовых на этом сервере выключена.")
    text = (
        "🛡 <b>Безопасность</b>\n\n"
        "🔐 <b>Шифрование.</b> Тексты и имена лежат в базе зашифрованными (AES-128, Fernet). "
        "Тот, кто получит только базу, их не прочтёт. Ключ хранится на сервере бота, поэтому "
        "<b>владелец сервера технически может расшифровать данные</b>.\n\n"
        "📎 <b>Файлы.</b> Фото, видео и голосовые хранятся на диске сервера без шифрования.\n\n"
        f"🧹 <b>Срок хранения.</b> Сообщения и файлы удаляются через {cleanup_days} дн.\n\n"
        "👤 <b>Изоляция.</b> Уведомления и доступ для ИИ привязаны к вашему аккаунту.\n\n"
        f"🔤 <b>Голосовые.</b> {voice}\n\n"
        "Не хотите доверять чужому серверу — запустите свою копию, код открыт."
    )
    return text, InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Исходный код", url=REPO_URL), _button("🪞 Своя копия", "menu_mirror")],
        BACK,
    ])


def mirror_screen(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "🪞 <b>Своя копия бота</b>\n\n"
        "Переписка будет храниться только в вашей базе, а бот будет отвечать только вам.\n\n"
        "1. Создайте бота в @BotFather командой <code>/newbot</code> и скопируйте токен.\n"
        "2. Там же включите для него <b>Business Mode</b> (Bot Settings).\n"
        "3. Нажмите кнопку ниже и войдите в Render.\n"
        "4. Вставьте токен в <code>BOT_TOKEN</code>.\n"
        f"5. В <code>USER_ID</code> впишите <code>{user_id}</code>.\n\n"
        "База и ключ шифрования создадутся сами."
    )
    return text, InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Развернуть на Render", url=DEPLOY_URL, style="primary")],
        BACK,
    ])
