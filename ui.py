"""Внешний вид бота: тексты уведомлений, экраны меню и клавиатуры.

Здесь только чистые функции без обращений к Telegram и базе.
"""
import difflib
import json
import logging
import re
from collections.abc import Sequence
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


def _custom_emoji(emoji_id: str, fallback: str) -> str:
    """fallback видно там, где Telegram не показывает кастомные эмодзи, например в уведомлениях."""
    return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>'


TRASH = _custom_emoji("6039522349517115015", "🗑")
PERSON = _custom_emoji("6035084557378654059", "👤")
TIME = _custom_emoji("5983150113483134607", "🕒")
FORWARDED = _custom_emoji("6037622221625626773", "↪️")
REPLY = _custom_emoji("5895507195524550741", "↩️")
EDITED = _custom_emoji("6039779802741739617", "✏️")
VOICE_EMOJI = "6030722571412967168"
VOICE = _custom_emoji(VOICE_EMOJI, "🔤")
VIDEO_EMOJI = "5937999673510858217"
VIDEO = _custom_emoji(VIDEO_EMOJI, "🎬")
SAVED = _custom_emoji("6035128606563241721", "💾")
PROTECTED_EMOJI = "5776078972659962594"
PROTECTED = _custom_emoji(PROTECTED_EMOJI, "🔒")
NOTE = _custom_emoji("6030563507299160824", "⚠️")
FILES = _custom_emoji("6039451237743595514", "📎")
OFFLINE = _custom_emoji("6028115612163641653", "📋")
DISCONNECTED = _custom_emoji("6042029429301973188", "⚪️")
QUESTION = _custom_emoji("6039573425268201570", "❓")
CONNECTED = _custom_emoji("6039496266180726678", "🟢")
NO_RIGHTS = _custom_emoji("6030848053177486888", "⚠️")
SOURCES = _custom_emoji("5888620056551625531", "🔎")
MIRROR = _custom_emoji("6037475557082403885", "🪞")
BROADCAST = _custom_emoji("6039422865189638057", "📢")
BROADCAST_DONE = _custom_emoji("6039381989985882045", "📢")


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


def _too_big(html: str, limit: int) -> bool:
    # Telegram оформляет в сообщении только первые 100 элементов: цитат, эмодзи, жирных слов.
    # Берём 90, чтобы осталось место на ссылки и упоминания, которые он находит в тексте сам.
    return visible_len(html) > limit or len(re.findall(r"<[a-z]", html)) > 90


def pack(blocks: list[str], limit: int = MESSAGE_LIMIT) -> list[str]:
    """Собирает готовые HTML-блоки в минимум сообщений, не разрывая блоки."""
    messages, current = [], ""
    for block in blocks:
        joined = f"{current}\n\n{block}" if current else block
        if current and _too_big(joined, limit):
            messages.append(current)
            current = block
        else:
            current = joined
    if current:
        messages.append(current)
    return messages


def _quote_html(inner: str, length: int) -> str:
    tag = "blockquote expandable" if length > 400 else "blockquote"
    return f"<{tag}><b>{inner}</b></blockquote>"


def quote(text: Union[str, None]) -> str:
    if not text:
        return "<blockquote><b><i>без текста</i></b></blockquote>"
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
    text = escape(name or "Без имени")
    if username:
        text += f" · @{escape(username)}"
    # Номер стоит отдельно: моноширинный текст Telegram жирным не делает.
    return f"<b>{text}</b>" + (f" · <code>{user_id}</code>" if user_id else "")


def forward_line(forward_info: Union[str, None]) -> str:
    if not forward_info:
        return ""
    try:
        data = json.loads(forward_info)
        return f"\n{FORWARDED} <b>Переслано от:</b> {person(data['sender_name'], data.get('username'), data.get('sender_id'))}"
    except Exception as e:
        logger.warning(f"Failed to parse forward_info JSON: {e}")
        return ""


def reply_line(reply_info: Union[str, None]) -> str:
    """reply_info — JSON из main.extract_reply()."""
    if not reply_info:
        return ""
    try:
        data = json.loads(reply_info)
    except ValueError:  # ключ шифрования сменили, а уведомление всё равно должно прийти
        return ""
    # У медиа называем тип, а подпись, если есть, ставим следом.
    parts = [MEDIA_NAMES[data["media_type"]]] if data["media_type"] != "text" else []
    if data["text"]:
        parts.append(f"«{escape(data['text'])}»")
    title = f"Ответ на {'ваше' if data['to_owner'] else 'своё'}"
    return f"\n{REPLY} <b>{title}{': ' + ' '.join(parts) if parts else ' сообщение'}</b>"


def render_event(item: dict, with_person: bool = True) -> list[str]:
    """HTML-блоки уведомления об удалении или правке.

    item: type, user_fullname, username, user_id, timestamp, media_type,
    old_text, new_text (для правки), forward_info, transcript, reply_info.
    """
    kind, media_type = item["type"], item["media_type"]
    icon = TRASH if kind == "delete" else EDITED
    head = f"{icon} <b>{_verb(kind, media_type)} {MEDIA_NAMES.get(media_type, 'сообщение')}</b>"
    if with_person:
        head += f"\n{PERSON} {person(item['user_fullname'], item.get('username'), item['user_id'])}"
    head += f"\n{TIME} <b>{item['timestamp']}</b>{forward_line(item.get('forward_info'))}{reply_line(item.get('reply_info'))}"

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
        blocks += quote_blocks(item["transcript"], f"{VOICE} <b>Расшифровка</b>")

    if not blocks:
        return [head]
    return [f"{head}\n\n{blocks[0]}"] + blocks[1:]


def render_deleted_group(items: list[dict]) -> list[str]:
    """Одно уведомление на пачку текстов, удалённых разом."""
    first = items[0]
    blocks = [
        f"{TRASH} <b>Удалено сообщений: {len(items)}</b>\n"
        f"{PERSON} {person(first['user_fullname'], first.get('username'), first['user_id'])}"
    ]
    for item in items:
        title = f"{TIME} <b>{item['timestamp']}</b>{forward_line(item.get('forward_info'))}{reply_line(item.get('reply_info'))}"
        blocks += quote_blocks(item.get("old_text"), title)
    return pack(blocks)


def render_transcript(text: str, title: str = f"{VOICE} <b>Расшифровка</b>") -> list[str]:
    return pack(quote_blocks(text, title))


def render_incoming_transcript(text: str, media_type: str, sender: str, timestamp: str) -> list[str]:
    """Расшифровка нового голосового из чата. sender — готовая строка person()."""
    title = f"{VOICE} <b>Расшифровано {MEDIA_NAMES[media_type]}</b>\n{PERSON} {sender}\n{TIME} <b>{timestamp}</b>"
    return render_transcript(text, f"{title}\n")


def linked_video(title: str, sender: str, timestamp: str) -> str:
    """Подпись к видео, ссылку на которое прислали в чате. sender — готовая строка person()."""
    return f"{VIDEO} <b>Видео по ссылке</b>\n{PERSON} {sender}\n{TIME} <b>{timestamp}</b>\n\n{quote(title[:700])}"


def problem(text: str) -> str:
    return f"{NOTE} {escape(text)}"


# --- Меню ---------------------------------------------------------------

def _button(text: str, data: str, style: Union[str, None] = None, icon: Union[str, None] = None) -> InlineKeyboardButton:
    """icon — ID кастомного эмодзи перед текстом."""
    return InlineKeyboardButton(text=text, callback_data=data, style=style, icon_custom_emoji_id=icon)


BACK = [_button("← Назад", "menu_home")]


# Версия на стартовом экране и в уведомлении о перезапуске
BOT_VERSION = "v.2.1"
AI_TRIAL_LIMIT = 10  # пробных запросов на человека за всё время, дальше свой ключ
AI_TRIAL_WARN = 3  # с этого остатка бот предупреждает после каждого запроса
# Анимированный шпион слева от заголовка: 9 эмодзи складываются в картинку 3×3, по три в строке.
# Набор t.me/addemoji/freespy_by_fjdsjfjsdjfj_bot, исходники в assets/spy.
START_EMOJI = (
    ("5303499713876635426", "5303496389571949380", "5305706820260639498"),
    ("5305489589404740761", "5305286119624062357", "5305768294127543571"),
    ("5305803104837481157", "5305720873393630453", "5305269111553570702"),
)
# Логотип GitHub из набора t.me/addemoji/Proxy_PJ1
GITHUB_EMOJI = "5456274316230439803"
# Галочка, крестик и значки разделов для кнопок из набора t.me/addemoji/tgiosicons
CHECK_EMOJI = "5774022692642492953"
CROSS_EMOJI = "5774077015388852135"
SETTINGS_EMOJI = "6032742198179532882"
PRIVACY_EMOJI = "6032636795387121097"
# Значок в уведомлении о перезапуске из набора t.me/addemoji/ToastEmoji
ONLINE_EMOJI = "5256182535917940722"
TRIAL_EMOJI = "5220197908342648622"
# Из набора Telegram для ИИ: https://t.me/addemoji/AIActions. Движутся в нём только последние два.
THINKING_EMOJI = "5573473356579078196"
AI_EMOJI = "5870531058755178453"
# Отступ между шпионом и текстом шириной в два эмодзи: два широких пробела и один в половину широкого.
START_GAP = "\u2003\u2003\u2002"


def without_custom_emoji(html: str) -> str:
    # Строки из одних эмодзи убираем целиком, чтобы вместо них не осталось пустых.
    html = re.sub(r"(?m)^(<blockquote[^>]*>)?(?:<tg-emoji[^>]*>[^<]*</tg-emoji>)+\n", r"\1", html)
    return re.sub(rf"[ {START_GAP}]*<tg-emoji[^>]*>[^<]*</tg-emoji>[ {START_GAP}]*", "", html)


def without_button_icons(keyboard: InlineKeyboardMarkup) -> InlineKeyboardMarkup:
    """Та же клавиатура без кастомных иконок. Галочку и крестик заменяют обычные: по ним видно, что включено."""
    signs = {CHECK_EMOJI: "✓ ", CROSS_EMOJI: "✕ "}

    def plain(button: InlineKeyboardButton) -> InlineKeyboardButton:
        text = signs.get(button.icon_custom_emoji_id, "") + button.text
        return button.model_copy(update={"icon_custom_emoji_id": None, "text": text})
    return InlineKeyboardMarkup(inline_keyboard=[[plain(b) for b in row] for row in keyboard.inline_keyboard])


def with_plain_emoji(html: str) -> str:
    """Тот же текст с обычными эмодзи вместо кастомных: без Premium они боту недоступны."""
    return re.sub(r"<tg-emoji[^>]*>([^<]*)</tg-emoji>", r"\1", html)


def online_notice(text: str) -> str:
    return f'{_custom_emoji(ONLINE_EMOJI, "🟢")} <b>{escape(text)}</b>'


def ai_thinking() -> str:
    """Кроме эмодзи в сообщении ничего быть не должно: тогда Telegram анимирует и обычный 🤔."""
    return _custom_emoji(THINKING_EMOJI, "🤔")


def trial_notice(left: int) -> str:
    """left от 1 до 4: под другие числа нужны другие окончания."""
    text = "Остался 1 пробный запрос" if left == 1 else f"Осталось {left} пробных запроса"
    return f'{_custom_emoji(TRIAL_EMOJI, "❗")} <b>{text}</b>'


def _start_line(row: int, text: str = "") -> str:
    emoji = "".join(_custom_emoji(emoji_id, "▫️") for emoji_id in START_EMOJI[row])
    return f"{emoji}{START_GAP}{text}" if text else emoji


def _spy_title(title: str, second_line: str = "") -> str:
    """Шпион слева, заголовок справа посередине. Больше 13 знаков в строку на телефоне не влезает:
    хвост переносится и разрывает шпиона, поэтому длинный заголовок делим на две."""
    second_line = second_line and f"<b>{second_line}</b>"
    return f"{_start_line(0)}\n{_start_line(1, f'<b>{title}</b>')}\n{_start_line(2, second_line)}\n\n"


def home_screen(connected: bool) -> tuple[str, InlineKeyboardMarkup]:
    """Подпись под картинкой или GIF стартового сообщения, поэтому не длиннее CAPTION_LIMIT."""
    text = (
        # Свёрнутая цитата показывает три строки, ровно шпиона с заголовком и именем бота. Остальное по нажатию.
        "<blockquote expandable>"
        f"{_start_line(0)}\n"
        f"{_start_line(1, '<b>ЧТО УМЕЕТ</b>')}\n"
        f"{_start_line(2, '<b>@logispy_bot</b>')}\n\n"
        f"<b>{BOT_VERSION}</b> <i>(текущая версия)</i>\n\n"
        "❶ Сохраняет удалённые и изменённые сообщения\n"
        "❷ Отвечает через ИИ прямо в чате\n"
        "❸ Скачивает видео по ссылке\n"
        "❹ Переводит голосовые и кружки в текст\n\n"
        "Нужно быстрее и приватнее?\n"
        "Можно создать свою версию\n\n"
        # Эмодзи стоит после ссылки: внутри неё Telegram его не показывает.
        f'<a href="{REPO_URL}">github</a> {_custom_emoji(GITHUB_EMOJI, "🐙")}'
        "</blockquote>"
    )
    rows = [
        [_button("ИИ", "menu_ai", icon=AI_EMOJI), _button("Настройки", "menu_settings", icon=SETTINGS_EMOJI)],
        [_button("Видео и голосовые", "menu_media", icon=VIDEO_EMOJI)],
        [_button("Защищённые сообщения", "menu_protect", icon=PROTECTED_EMOJI)],
        [_button("Приватность", "menu_security", icon=PRIVACY_EMOJI)],
    ]
    if connected:
        rows.insert(0, [_button("Подключён", "status", "success", CHECK_EMOJI)])
    else:
        rows.insert(0, [_button("Подключить", "menu_connect", "primary")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def welcome_screen() -> tuple[str, InlineKeyboardMarkup]:
    """Первое, что видит человек, пока не подключил бота. Подпись под роликом, поэтому не длиннее CAPTION_LIMIT."""
    text = (
        "<blockquote><b>ПРИВЕТ, ЭТО LOGISPY</b>\n\n"
        "Покажу, что удалили и изменили в ваших чатах, отвечу через ИИ, "
        "переведу голосовые в текст и скачаю видео по ссылке\n\n"
        "Осталось меня подключить</blockquote>"
    )
    return text, InlineKeyboardMarkup(inline_keyboard=[
        [_button("Подключить", "menu_connect", "primary")],
        [_button("Меню", "menu_home")],
    ])


def connect_screen(bot_username: str) -> tuple[str, InlineKeyboardMarkup]:
    """Подпись под картинкой, поэтому не длиннее CAPTION_LIMIT."""
    text = (
        "<blockquote><b>КАК ПОДКЛЮЧИТЬ</b>\n\n"
        "❶ нажать «Открыть настройки»\n"
        "❷ найти <b>Автоматизация чатов</b>\n"
        f"❸ <b>вставить туда бота</b> <code>@{escape(bot_username)}</code>\n"
        "❹ выбрать чаты, разрешить ответы и удаление</blockquote>"
    )
    return text, InlineKeyboardMarkup(inline_keyboard=[
        [rights_button()],
        [_button("← Назад", "menu_welcome")],
    ])


# Право бота: как оно называется в русском Telegram и что без него не работает.
# «Удаление входящих» разрешает удалять любые сообщения, «Удаление исходящих» только те, что отправил сам бот.
RIGHTS = {
    "can_reply": ("Ответы на сообщения", "без них ИИ не ответит в чате, и не отправить сообщение с запретом пересылки"),
    "can_delete_all_messages": ("Удаление входящих", "без него в чате останутся ваши точки и команды <code>.ai мне</code>"),
}
RIGHTS_PATH = "Изменить профиль → Автоматизация чатов"


def how_to_allow(right: str) -> str:
    return f"Включите «{RIGHTS[right][0]}» в Telegram: {RIGHTS_PATH}."


def rights_button() -> InlineKeyboardButton:
    # Открывает «Изменить профиль»: прямой ссылки на «Автоматизацию чатов» у Telegram нет.
    return InlineKeyboardButton(text="Открыть настройки", url="tg://settings/edit", style="primary")


def connected_screen(missing: Sequence[str] = ()) -> tuple[str, InlineKeyboardMarkup]:
    """missing — каких прав из RIGHTS владелец боту не дал."""
    if not missing:
        return f"{CONNECTED} <b>Бот подключён</b>", InlineKeyboardMarkup(
            inline_keyboard=[[_button("Главное меню", "menu_home", "primary")]])
    lines = "\n".join(f"{number} <b>{RIGHTS[right][0]}</b>, {RIGHTS[right][1]}" for number, right in zip("❶❷", missing))
    return (
        f"{NO_RIGHTS} <b>Бот подключён, но не хватает разрешений</b>\n\n{lines}\n\nВключить: <b>{RIGHTS_PATH}</b>",
        InlineKeyboardMarkup(inline_keyboard=[[rights_button()], [_button("Главное меню", "menu_home")]]),
    )


def disconnected_screen(cleanup_days: int) -> tuple[str, InlineKeyboardMarkup]:
    return (
        f"{DISCONNECTED} <b>Бот отключён от вашего аккаунта</b>\n\n"
        f"Новых уведомлений не будет. Сохранённая переписка сотрётся сама через {_days(cleanup_days)}.",
        InlineKeyboardMarkup(inline_keyboard=[[_button("Стереть сейчас", "forget_ask")]]),
    )


def forget_screen() -> tuple[str, InlineKeyboardMarkup]:
    return (
        f"{TRASH} <b>Стереть сохранённую переписку?</b>\n\n"
        "Бот удалит у себя все сообщения, файлы и имена собеседников. Вернуть их не получится, в самих чатах ничего не изменится.",
        InlineKeyboardMarkup(inline_keyboard=[[_button("Стереть", "forget_yes", "danger"), _button("Оставить", "forget_no")]]),
    )


SETTINGS = [
    # ключ, подпись, значение по умолчанию
    ("delete_reply", "Убирать точку после сохранения", 1),
    ("notify_startup", "Сообщать о перезапусках", 1),
    ("notify_updates", "Новости бота", 1),
]


# Переключатели вкладки «Видео и голосовые»
MEDIA_SETTINGS = [
    ("auto_video", "Видео по ссылкам из чатов", 0),
    ("auto_transcribe", "Голосовые из чатов", 0),
]


def _toggles(items: list[tuple[str, str, int]], settings: dict) -> list[list[InlineKeyboardButton]]:
    return [
        [_button(label, f"toggle_{key}", icon=CHECK_EMOJI if settings.get(key, default) == 1 else CROSS_EMOJI)]
        for key, label, default in items
    ]


def settings_screen(settings: dict) -> tuple[str, InlineKeyboardMarkup]:
    # По шестерёнке в тексте main.show_with_emoji узнаёт, что Telegram убрал кастомные эмодзи, а с ними и галочки.
    text = f'{_custom_emoji(SETTINGS_EMOJI, "⚙️")} <b>Настройки</b>\n\nНажмите на пункт, чтобы включить или выключить.'
    return text, InlineKeyboardMarkup(inline_keyboard=_toggles(SETTINGS, settings) + [BACK])


def media_screen(settings: dict, transcription_ready: bool) -> tuple[str, InlineKeyboardMarkup]:
    """Без transcription_ready про голосовые не пишем: расшифровать их нечем."""
    lines = [
        "Пришлите ссылку, бот вернёт видео",
        *(["Голосовое или кружок вернёт текстом"] if transcription_ready else []),
        "Из чатов придёт само, если включить",
    ]
    text = _spy_title("ВИДЕО", "И ГОЛОСОВЫЕ") + "\n".join(f"{number} {line}" for number, line in zip("❶❷❸", lines))
    items = [item for item in MEDIA_SETTINGS if transcription_ready or item[0] != "auto_transcribe"]
    return text, InlineKeyboardMarkup(inline_keyboard=_toggles(items, settings) + [BACK])


def protect_screen() -> tuple[str, InlineKeyboardMarkup]:
    text = (
        f"{_spy_title('ЗАЩИЩЁННЫЕ', 'СООБЩЕНИЯ')}"
        "Их нельзя переслать или сохранить\n\n"
        "Боты, которые ловят удалённые сообщения, их не увидят, если отправить защищённое сообщение через бота\n\n"
        "Нажмите «Отправить», дальше бот подскажет\n"
        "Только тем, кто писал вам за 24 часа"
    )
    return text, InlineKeyboardMarkup(inline_keyboard=[[_button("Отправить", "menu_protectto", "primary")], BACK])


def protect_target_screen() -> tuple[str, InlineKeyboardMarkup]:
    text = (
        f"{_spy_title('КОМУ', 'ОТПРАВИТЬ')}"
        "Пришлите тег или айди человека\n"
        "Например, <code>@username</code> или <code>123456789</code>\n\n"
        "Он должен был писать вам за последние 24 часа, иначе Telegram не даст отправить"
    )
    return text, InlineKeyboardMarkup(inline_keyboard=[[_button("← Назад", "menu_protect")]])


def protect_content_request(name: str) -> tuple[str, InlineKeyboardMarkup]:
    """name — готовая строка person()."""
    text = (
        f"{PROTECTED} <b>Что отправить?</b>\n{PERSON} {name}\n\n"
        "Пришлите одним сообщением текст, фото, видео, голосовое, кружок, стикер или файл"
    )
    return text, InlineKeyboardMarkup(inline_keyboard=[[_button("Отмена", "menu_protect")]])


def ai_chat_screen(
    enabled: bool, reads_chat: bool, left: Union[int, None], service: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    """left — сколько осталось пробных запросов, None — без лимита. service — чей ключ добавил пользователь."""
    text = (
        f"{_spy_title('ИИ В ЧАТЕ')}"
        "Команды пишутся прямо в переписке:\n\n"
        "❶ <code>.ai вопрос</code> ответит в чате\n"
        "❷ <code>.ai</code> ответом на сообщение разберёт его\n"
        "❸ <code>.ai мне вопрос</code> ответит в лс с ботом\n"
    )
    if reads_chat:
        text += "❹ <code>.ai</code> скажет, что заметил за 24 часа в переписке\n"
    else:
        text += "\nБез разрешения ИИ переписку не видит\n"
    if enabled:
        if service:
            text += f"\nОтвечает <b>{service}</b> по личному ключу"
        elif left is None:
            text += "\nОтвечает <b>Gemini</b>, для владельца без лимита"
        elif left:
            text += f"\nПробных запросов: <b>{left} из {AI_TRIAL_LIMIT}</b>"
        else:
            text += "\nНужен <b>свой ключ</b>, без него ИИ не ответит"
    switch = _button("Выключить", "aichat_off", "danger") if enabled else _button("Включить", "aichat_on", "success")
    return text.rstrip(), InlineKeyboardMarkup(
        inline_keyboard=[[switch], [_button("Переписка и ключ", "menu_aikey", "primary")], BACK])


def ai_key_screen(
    reads_chat: bool, service: str = "", key_end: str = "", unlimited: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    """service — чей ключ добавил пользователь, key_end — последние знаки ключа, чтобы его узнать."""
    # Текст про Google верен для бесплатного тарифа Gemini: https://ai.google.dev/gemini-api/terms
    if not service:
        warning = (
            "Он бесплатный, поэтому Google может показать переписку людям и учить на ней ИИ. "
            "Чтобы этого не было, нужен свой платный ключ."
        )
    elif service == "Gemini":
        warning = "Он работает по личному ключу. Если ключ бесплатный, Google может показать переписку людям и учить на ней ИИ."
    else:
        warning = f"Переписка уйдёт в {service}."
    text = (
        f"{_spy_title('ПЕРЕПИСКА', 'И КЛЮЧ')}"
        f"❶ <b>Чтение переписки: {'включено' if reads_chat else 'выключено'}</b>\n"
        f"По команде <code>.ai</code> ИИ прочитает чат за последние 24 часа. {warning}\n\n"
    )
    if service:
        text += (
            f"❷ <b>Свой ключ: {service}, …{escape(key_end)}</b>\n"
            "Лимита нет, оплата идёт с ключа. Новый ключ заменит этот. "
        )
    elif unlimited:
        text += (
            "❷ <b>Свой ключ: не нужен</b>\n"
            "У владельца бота лимита нет. Чтобы отвечал другой ИИ, можно прислать сюда "
            "ключ Gemini, OpenAI, Claude или OpenRouter."
        )
    else:
        text += (
            "❷ <b>Свой ключ: не добавлен</b>\n"
            f"Первые {AI_TRIAL_LIMIT} запросов бесплатно, дальше нужен свой ключ "
            "Gemini, OpenAI, Claude или OpenRouter. Его можно прислать сюда. "
        )
    if service or not unlimited:
        text += "Владелец бота может его достать."
    rows = [[_button("Запретить чтение", "airead_off", "danger") if reads_chat else
             _button("Разрешить чтение", "airead_on", "success")]]
    if service:
        rows.append([_button("Удалить ключ", "aikey_delete")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows + [[_button("← Назад", "menu_ai")]])


def ai_menu_button() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[_button("ИИ", "menu_ai", "primary")]])


def ai_sources(sources: list[tuple[str, str]]) -> str:
    """Строка со ссылками. sources — название и адрес, их даёт поиск, а не ИИ."""
    return f"{SOURCES} " + ", ".join(f'<a href="{escape(url)}">{escape(name)}</a>' for name, url in sources)


def ai_chat_answer(answer: str, sources: Union[list[tuple[str, str]], None] = None) -> str:
    """Ответ ИИ для чата. Он экранируется: разметка из ответа модели сработать не должна."""
    head, links = f'{_custom_emoji(AI_EMOJI, "🤖")} ', f"\n\n{ai_sources(sources)}" if sources else ""
    room = MESSAGE_LIMIT - visible_len(head + links)
    return f"{head}<b>{escape(split_text(answer, room)[0])}</b>{links}"


def ai_answer(
    chat: str, question: str, answer: str, note: str = "", sources: Union[list[tuple[str, str]], None] = None,
) -> list[str]:
    """Ответ ИИ, который видит только владелец. chat — готовая строка person()."""
    head = ai_title(chat, question)
    if note:
        head += f"\n\n{problem(note)}"
    return pack([head] + quote_blocks(answer) + ([ai_sources(sources)] if sources else []))


def ai_problem(chat: str, question: str, reason: str, screen: str) -> tuple[str, Union[InlineKeyboardMarkup, None]]:
    names = {"ai": "ИИ", "aikey": "Переписка и ключ"}
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[_button(names[screen], f"menu_{screen}", "primary")]]) if screen else None
    # Вопрос почти целиком: команду «.ai мне» бот из чата уже убрал, а её, возможно, захотят повторить.
    return f"{ai_title(chat, question, 3000)}\n\n{problem(reason)}", keyboard


def ai_title(chat: str, question: str, limit: int = 300) -> str:
    title = f'{_custom_emoji(AI_EMOJI, "🤖")} <b>ИИ в чате</b>\n{PERSON} {chat}'
    return f"{title}\n{QUESTION} {escape(split_text(question, limit)[0])}" if question else title


def key_accepted(text: str) -> str:
    return f'{_custom_emoji(CHECK_EMOJI, "✅")} {escape(text)}'


def _days(count: int) -> str:
    if count % 10 == 1 and count % 100 != 11:
        return f"{count} день"
    if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        return f"{count} дня"
    return f"{count} дней"


def security_screen(cleanup_days: int, transcription: str) -> tuple[str, InlineKeyboardMarkup]:
    voice = "❻ Голосовые расшифровывает внешний сервис\n" if transcription == "api" else ""
    text = (
        f"{_spy_title('ПРИВАТНОСТЬ')}"
        "❶ Тексты и имена зашифрованы\n"
        "❷ Фото, видео и голосовые без шифра\n"
        f"❸ Переписка и имена стираются через {_days(cleanup_days)}\n"
        "❹ Ключ у владельца бота, он может всё прочитать\n"
        "❺ Ваши сообщения хранит, если их читает ИИ или на них ответили\n"
        f"{voice}\n"
        "Нет доверия к чужому серверу?\n"
        "Можно создать свою версию"
    )
    return text, InlineKeyboardMarkup(inline_keyboard=[
        # Фиолетовых кнопок у Telegram нет: только primary (синяя), success (зелёная) и danger (красная).
        [InlineKeyboardButton(text="GitHub", url=REPO_URL, style="success"), _button("Render", "menu_mirror", "primary")],
        BACK,
    ])


def mirror_screen(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    text = (
        f"{MIRROR} <b>Своя копия бота</b>\n\n"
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
        [_button("← Назад", "menu_security")],
    ])
