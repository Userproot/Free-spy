import ast
import asyncio
import json
import os
import re
import shutil
import subprocess
import time
import wave
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import GetMe, SendMessage
from aiohttp import web
from aiohttp.test_utils import TestServer

import downloader
import main
import ui
from ai import CLAUDE, GEMINI, OPENAI, OPENROUTER, PROVIDERS, AIChat, AIError

pytestmark = pytest.mark.asyncio
OWNER, OTHER, FRIEND = 1, 2, 100
VOICE = {"voice": {"file_id": "VOICE", "file_unique_id": "v", "duration": 3}}
PHOTO = {"photo": [{"file_id": "PIC", "file_unique_id": "p", "width": 1, "height": 1}]}


def rows(sql="SELECT * FROM messages ORDER BY message_id"):
    return main.run_db(lambda c: (c.execute(sql), [dict(r) for r in c.fetchall()])[1])


# --- Уведомления ---

async def test_deleted_text_is_reported_and_forgotten(bot):
    await bot.connect(OWNER)
    await bot.receive(OWNER, FRIEND, 10, text="секрет <b> & 1")
    bot.session.calls.clear()
    await bot.remove(OWNER, FRIEND, [10])
    [sent] = bot.session.sent()
    assert sent.chat_id == OWNER and "секрет &lt;b&gt; &amp; 1" in sent.text and "@user100" in sent.text
    assert await rows() == []


async def test_text_is_encrypted_in_database(bot):
    await bot.connect(OWNER)
    await bot.receive(OWNER, FRIEND, 10, text="секрет")
    [row] = await rows()
    assert "секрет" not in row["message_text"] and main.decrypt_text(row["message_text"]) == "секрет"
    [chat] = await rows("SELECT * FROM chats")
    assert "User100" not in chat["profile"]


async def test_mass_deletion_is_one_notification(bot):
    await bot.connect(OWNER)
    for i in range(20):
        await bot.receive(OWNER, FRIEND, i + 1, text=f"сообщение {i}")
    bot.session.calls.clear()
    await bot.remove(OWNER, FRIEND, list(range(1, 21)))
    assert len(bot.session.sent()) == 1
    assert all(f"сообщение {i}" in bot.session.sent()[0].text for i in range(20))


@pytest.mark.parametrize("char", ["я", "😀", "&"])
async def test_longest_messages_are_not_lost(bot, char):
    await bot.connect(OWNER)
    old = char * (2048 if char == "😀" else 4096)
    await bot.receive(OWNER, FRIEND, 1, text=old)
    bot.session.calls.clear()
    await bot.edit(OWNER, FRIEND, 1, text="Новый " + old[:2000])
    await bot.remove(OWNER, FRIEND, [1])
    text = "".join(s.text for s in bot.session.sent()).replace("&amp;", "&")
    assert text.count(char) >= len(old) + 4000
    assert await rows() == []


async def test_edit_shows_difference(bot):
    await bot.connect(OWNER)
    await bot.receive(OWNER, FRIEND, 1, text="встреча в пять часов")
    bot.session.calls.clear()
    await bot.edit(OWNER, FRIEND, 1, text="встреча в шесть часов")
    [sent] = bot.session.sent()
    assert "<s>пять</s>" in sent.text and "<u>шесть</u>" in sent.text
    assert main.decrypt_text((await rows())[0]["message_text"]) == "встреча в шесть часов"


async def test_edit_without_changes_is_silent(bot):
    await bot.connect(OWNER)
    await bot.receive(OWNER, FRIEND, 1, text="https://example.com")
    bot.session.calls.clear()
    await bot.edit(OWNER, FRIEND, 1, text="https://example.com")
    assert bot.session.sent() == []


async def test_replaced_photo_sends_old_one(bot):
    await bot.connect(OWNER)
    await bot.receive(OWNER, FRIEND, 1, **PHOTO)
    bot.session.calls.clear()
    await bot.edit(OWNER, FRIEND, 1, photo=[{"file_id": "NEW", "file_unique_id": "n", "width": 1, "height": 1}])
    assert len(bot.session.sent("SendPhoto")) == 1
    assert (await rows())[0]["file_id"] == "NEW"


async def test_gif_is_not_treated_as_document(bot):
    await bot.connect(OWNER)
    gif = {"file_id": "GIF", "file_unique_id": "g"}
    await bot.receive(OWNER, FRIEND, 1, animation={**gif, "width": 1, "height": 1, "duration": 1}, document=gif)
    await bot.remove(OWNER, FRIEND, [1])
    assert len(bot.session.sent("SendAnimation")) == 1 and not bot.session.sent("SendDocument")


async def test_document_keeps_its_name(bot):
    await bot.connect(OWNER)
    await bot.receive(OWNER, FRIEND, 1, document={"file_id": "DOC", "file_unique_id": "d", "file_name": "договор.pdf"})
    await bot.remove(OWNER, FRIEND, [1])
    [sent] = bot.session.sent("SendDocument")
    assert sent.document.filename == "договор.pdf"
    assert os.listdir(main.DOWNLOADS_DIR) == []


async def test_notification_survives_missing_file(bot):
    await bot.connect(OWNER)
    await bot.receive(OWNER, FRIEND, 1, caption="подпись", **PHOTO)
    bot.session.calls.clear()
    for method in ("SendPhoto", "SendDocument"):
        bot.session.fail[method] = [TelegramBadRequest(SendMessage(chat_id=1, text=""), "wrong file") for _ in range(4)]
    await bot.remove(OWNER, FRIEND, [1])
    assert "подпись" in bot.session.sent()[0].text and "файл получить не удалось" in bot.session.sent()[1].text
    assert os.listdir(main.DOWNLOADS_DIR) == ["PIC"]  # файл не дошёл, поэтому пока не стираем


def offline(times=1):
    return [TelegramNetworkError(SendMessage(chat_id=1, text=""), "Request timeout error") for _ in range(times)]


async def test_notifications_wait_for_connection(bot, monkeypatch):
    monkeypatch.setattr(main, "OFFLINE_RETRY_SEC", (0, 0, 0))
    await bot.connect(OWNER)
    await bot.receive(OWNER, FRIEND, 1, text="было")
    await bot.receive(OWNER, FRIEND, 2, text="удалят")
    await bot.receive(OWNER, FRIEND, 3, caption="подпись", **PHOTO)
    bot.session.calls.clear()
    bot.session.fail["SendMessage"] = offline(3)
    await bot.edit(OWNER, FRIEND, 1, text="стало")
    bot.session.fail["SendMessage"] = offline(3)
    await bot.remove(OWNER, FRIEND, [2])
    edited, deleted = bot.session.sent()
    assert "было" in edited.text and "стало" in edited.text and "удалят" in deleted.text
    # Две попытки с файлом с диска и по file_id, с обычными эмодзи и без: связи нет ни у одной, и только потом она появляется.
    bot.session.fail["SendPhoto"] = offline(4)
    await bot.remove(OWNER, FRIEND, [3])
    assert "подпись" in bot.session.sent("SendPhoto")[-1].caption and not bot.session.sent("SendDocument")
    assert len(await rows()) == 1 and os.listdir(main.DOWNLOADS_DIR) == []


async def test_offline_edit_does_not_lose_next_one(bot, monkeypatch):
    """Пока первое уведомление ждёт связи, сообщение поправили ещё раз: в обоих должен быть верный старый текст."""
    monkeypatch.setattr(main, "OFFLINE_RETRY_SEC", (0.2,))
    await bot.connect(OWNER)
    await bot.receive(OWNER, FRIEND, 1, text="первый")
    bot.session.calls.clear()
    bot.session.fail["SendMessage"] = offline()
    waiting = asyncio.create_task(bot.edit(OWNER, FRIEND, 1, text="второй"))
    await asyncio.sleep(0.1)
    await bot.edit(OWNER, FRIEND, 1, text="третий")
    await waiting
    later, first = [sent.text for sent in bot.session.sent()]
    assert "второй" in later and "третий" in later and "первый" in first and "второй" in first


async def test_refusal_is_not_repeated(bot, monkeypatch):
    """Человек заблокировал бота: ждать нечего."""
    monkeypatch.setattr(main, "OFFLINE_RETRY_SEC", (100,))
    from aiogram.exceptions import TelegramEntityTooLarge, TelegramForbiddenError
    for error in (TelegramForbiddenError(None, "blocked"), TelegramEntityTooLarge(None, "too large")):
        bot.session.fail["SendMessage"] = [error]
        with pytest.raises(type(error)):
            await main.safe_send(bot.bot, OWNER, "x")


async def test_forbidden_voice_arrives_as_file(bot):
    await bot.connect(OWNER)
    refused = lambda: [TelegramBadRequest(SendMessage(chat_id=1, text=""), "VOICE_MESSAGES_FORBIDDEN") for _ in range(8)]
    await bot.receive(OWNER, FRIEND, 1, **VOICE)
    bot.session.calls.clear()
    bot.session.fail["SendVoice"] = refused()
    await bot.remove(OWNER, FRIEND, [1])
    [sent] = bot.session.sent("SendDocument")
    assert sent.document.filename == "voice.ogg" and sent.disable_content_type_detection and "Удалено голосовое" in sent.caption
    assert not bot.session.sent() and os.listdir(main.DOWNLOADS_DIR) == [] and await rows() == []


async def test_notification_emoji(bot):
    await bot.connect(OWNER)
    for number in range(1, 5):
        await bot.receive(OWNER, FRIEND, number, text="привет")
    await bot.receive(OWNER, FRIEND, 5, caption="подпись", **PHOTO)
    bot.session.calls.clear()
    await bot.edit(OWNER, FRIEND, 1, text="пока")
    await bot.remove(OWNER, FRIEND, [1])
    await bot.remove(OWNER, FRIEND, [2, 3])
    edited, deleted, group = [sent.text for sent in bot.session.sent()]
    assert ui.PERSON in edited and ui.TIME in edited and ui.TRASH not in edited
    assert deleted.startswith(ui.TRASH) and ui.PERSON in deleted and ui.TIME in deleted
    assert group.startswith(ui.TRASH) and group.count(ui.PERSON) == 1 and group.count(ui.TIME) == 2
    # Весь текст жирный, кроме номера: моноширинный шрифт с жирным не сочетается.
    for text in (edited, deleted, group):
        rest = re.sub(r"<b>.*?</b>|<code>.*?</code>|<tg-emoji.*?</tg-emoji>|<[^>]+>", "", text)
        assert not re.search(r"\w", rest), rest

    # Без Premium уведомление приходит с обычными эмодзи, а фото не теряется.
    def refuse():
        return TelegramBadRequest(method=None, message="DOCUMENT_INVALID")

    bot.session.fail.update(SendMessage=[refuse()], SendPhoto=[refuse(), refuse()])
    await bot.remove(OWNER, FRIEND, [4])
    await bot.remove(OWNER, FRIEND, [5])
    [photo] = bot.session.sent("SendPhoto")
    for text in (bot.session.sent("SendMessage")[-1].text, photo.caption):
        assert text.startswith("🗑 <b>") and "\n👤 " in text and "\n🕒 " in text and "tg-emoji" not in text


async def test_many_deleted_messages_keep_formatting():
    item = {"user_fullname": "Имя", "user_id": 5, "timestamp": "29.12.2026 21:00:00", "old_text": "ок"}
    parts = ui.render_deleted_group([item] * 100)
    assert sum(part.count("<blockquote><b>ок</b></blockquote>") for part in parts) == 100 and len(parts) == 5
    assert all(len(re.findall(r"<[a-z]", part)) <= 100 for part in parts)


async def test_only_saved_photo_and_video_are_under_spoiler(bot):
    await bot.connect(OWNER)
    await bot.receive(OWNER, FRIEND, 1, **PHOTO)
    await bot.remove(OWNER, FRIEND, [1])
    assert not bot.session.sent("SendPhoto")[0].has_spoiler
    video = {"video": {"file_id": "V", "file_unique_id": "v", "width": 1, "height": 1, "duration": 1}}
    for number, content, method in ((5, video, "SendVideo"), (7, VOICE, "SendVoice")):
        original = {**bot.business(OWNER, FRIEND, number, **content), "has_protected_content": True}
        await bot.receive(OWNER, FRIEND, number + 1, outgoing=True, text=".", reply_to_message=original)
        [sent] = bot.session.sent(method)
        assert bool(getattr(sent, "has_spoiler", None)) == (method == "SendVideo")


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="нужен ffmpeg")
async def test_video_keeps_size_duration_and_cover(bot, tmp_path):
    """Без этого Telegram показывал чёрный квадрат с 00:00."""
    flat, phone = tmp_path / "flat.mp4", tmp_path / "phone.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=640x360:d=3:r=10", "-pix_fmt", "yuv420p", flat], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-display_rotation", "90", "-i", flat, "-c", "copy", phone], check=True)
    await bot.connect(OWNER)
    file = {"file_id": "V", "file_unique_id": "v", "duration": 3}
    cases = (
        ({"video": {**file, "width": 1, "height": 1}}, "SendVideo", {"width": 360, "height": 640}),
        ({"animation": {**file, "width": 1, "height": 1}}, "SendAnimation", {"width": 360, "height": 640}),
        ({"video_note": {**file, "length": 1}}, "SendVideoNote", {"length": 360}),
    )
    bot.session.files = phone.read_bytes()
    for number, (content, method, size) in enumerate(cases, 1):
        await bot.receive(OWNER, FRIEND, number, **content)
        await bot.remove(OWNER, FRIEND, [number])
        [sent] = bot.session.sent(method)
        assert sent.duration == 3 and {key: getattr(sent, key) for key in size} == size
        assert sent.thumbnail.data.startswith(b"\xff\xd8") and len(sent.thumbnail.data) < 200_000

    # Файл не разобрать: видео всё равно уходит.
    bot.session.files = b"not a video"
    await bot.receive(OWNER, FRIEND, 9, **cases[0][0])
    await bot.remove(OWNER, FRIEND, [9])
    assert bot.session.sent("SendVideo")[-1].width is None and len(bot.session.sent("SendVideo")) == 2


async def test_flood_wait_is_retried(bot):
    await bot.connect(OWNER)
    await bot.receive(OWNER, FRIEND, 1, **PHOTO)
    bot.session.fail["SendPhoto"] = [TelegramRetryAfter(SendMessage(chat_id=1, text=""), "wait", 0)]
    await bot.remove(OWNER, FRIEND, [1])
    assert len(bot.session.sent("SendPhoto")) == 1


async def test_protected_media_saved_by_dot(bot):
    await bot.connect(OWNER)
    original = {**bot.business(OWNER, FRIEND, 5, caption="1 раз", date=1767034800, **PHOTO), "has_protected_content": True}
    await bot.receive(OWNER, FRIEND, 6, outgoing=True, text=".", reply_to_message=original)
    [photo] = bot.session.sent("SendPhoto")
    assert photo.chat_id == OWNER and "1 раз" in photo.caption and photo.has_spoiler
    # Время исходного сообщения, как и в уведомлениях об удалении.
    assert f"\n{ui.TIME} <b>29.12.25 22:00</b>\n\n<blockquote>" in photo.caption
    assert len(bot.session.sent("DeleteBusinessMessages")) == 1


async def test_dot_is_removed_without_waiting_for_the_file(bot, monkeypatch):
    await bot.connect(OWNER)
    original = {**bot.business(OWNER, FRIEND, 5, **PHOTO), "has_protected_content": True}
    # Файл качается долго, а точки в чате уже нет.
    release, real = asyncio.Event(), main.download_media

    async def slow(*args):
        await release.wait()
        return await real(*args)
    monkeypatch.setattr(main, "download_media", slow)
    saving = asyncio.create_task(bot.receive(OWNER, FRIEND, 6, outgoing=True, text=".", reply_to_message=original))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if bot.session.sent("DeleteBusinessMessages"):
            break
    [deleted] = bot.session.sent("DeleteBusinessMessages")
    assert deleted.message_ids == [6] and not bot.session.sent("SendPhoto")
    release.set()
    await saving
    assert len(bot.session.sent("SendPhoto")) == 1


async def test_dot_problems(bot, monkeypatch):
    await bot.connect(OWNER)
    original = {**bot.business(OWNER, FRIEND, 5, **PHOTO), "has_protected_content": True}
    real_sleep = asyncio.sleep
    monkeypatch.setattr(main.asyncio, "sleep", lambda _: real_sleep(0))

    async def save(*errors, text="."):
        bot.session.calls.clear()
        bot.session.fail["DeleteBusinessMessages"] = list(errors)
        await bot.receive(OWNER, FRIEND, 6, outgoing=True, text=text, reply_to_message=original)
        assert len(bot.session.sent("SendPhoto")) == 1
        return [call.text for call in bot.session.sent("SendMessage")]

    # Связь оборвалась: бот пробует ещё раз сам.
    lost = TelegramNetworkError(method=None, message="ssl")
    assert await save(lost, lost) == [] and len(bot.session.sent("DeleteBusinessMessages")) == 1
    refused = TelegramBadRequest(method=None, message="not enough rights")
    bot.session.rights = {"can_reply": True}
    [notice] = await save(refused)
    assert "нет права удалять" in notice
    bot.session.rights = {"can_delete_all_messages": True}
    [notice] = await save(refused)
    assert "удалите её сами" in notice
    # Другой текст и выключенную настройку бот не трогает.
    assert await save(text="ого") == [] and not bot.session.sent("DeleteBusinessMessages")
    await main.UserSettingsDB.toggle(OWNER, "delete_reply")
    assert await save() == [] and not bot.session.sent("DeleteBusinessMessages")


async def test_deleted_reply_shows_what_it_answered(bot):
    await bot.connect(OWNER)

    async def deleted(number, outgoing=True, **replied):
        original = bot.business(OWNER, FRIEND, 1, outgoing=outgoing, **replied)
        await bot.receive(OWNER, FRIEND, number, text="ответ", reply_to_message=original)
        [row] = await rows()
        assert "Привет" not in row["reply_info"]  # в базе только шифр
        assert not bot.session.sent()  # о самом ответе бот не пишет
        await bot.remove(OWNER, FRIEND, [number])
        [notice] = bot.session.sent()
        bot.session.calls.clear()
        return notice.text

    bot.session.calls.clear()
    assert f"{ui.REPLY} <b>Ответ на ваше: «Привет, &lt;как&gt; дела?»</b>\n\n<blockquote>" in await deleted(
        10, text="Привет,\n<как> дела?")
    assert "Ответ на своё: «Привет»" in await deleted(11, outgoing=False, text="Привет")
    assert "Ответ на ваше: фото «Привет»</b>" in await deleted(12, caption="Привет", **PHOTO)
    assert "Ответ на ваше: голосовое</b>" in await deleted(13, **VOICE)
    long = await deleted(14, text="а" * 4000)
    assert "«" + "а" * main.REPLY_TEXT_LIMIT + "…»" in long

    # Несколько удалённых разом: строка стоит у своего сообщения. Обычное сообщение остаётся без неё.
    await bot.receive(OWNER, FRIEND, 20, text="раз")
    await bot.receive(OWNER, FRIEND, 21, text="два", reply_to_message=bot.business(OWNER, FRIEND, 1, outgoing=True, text="Привет"))
    await bot.remove(OWNER, FRIEND, [20, 21])
    [notice] = bot.session.sent()
    assert notice.text.count("Ответ на ваше") == 1 and notice.text.index("раз<") < notice.text.index("Ответ на") < notice.text.index("два<")

    # В уведомлении о правке этой строки нет.
    bot.session.calls.clear()
    await bot.receive(OWNER, FRIEND, 30, text="было", reply_to_message=bot.business(OWNER, FRIEND, 1, outgoing=True, text="Привет"))
    await bot.edit(OWNER, FRIEND, 30, text="стало")
    assert "Ответ на" not in bot.session.sent()[-1].text


# --- Запрет пересылки ---

FULL_RIGHTS = {"can_reply": True, "can_delete_all_messages": True}


async def say(bot, message_id, **content):
    """Сообщение владельца в чате с другом."""
    await bot.receive(OWNER, FRIEND, message_id, outgoing=True, **content)


async def protect_ready(bot, rights=FULL_RIGHTS):
    await bot.connect(OWNER)
    bot.session.rights = rights
    bot.session.calls.clear()


def warnings(bot):
    return [c.text for c in bot.session.sent() if c.chat_id == OWNER]


async def test_protect_dialog_cleans_up(bot, monkeypatch):
    monkeypatch.setattr(main, "_protect_dialogs", {})
    monkeypatch.setattr(main, "PROTECT_DONE_SEC", 0)
    monkeypatch.setattr(main, "PROTECT_PROBLEM_SEC", 0)
    await bot.connect(OWNER)
    await bot.receive(OWNER, FRIEND, 1, text="привет")
    bot.session.rights = {"can_reply": True}
    kept = []
    real_send = main.send_notice

    async def send_notice(*args, **options):
        sent = await real_send(*args, **options)
        kept.append((args[2], sent.message_id))
        return sent
    monkeypatch.setattr(main, "send_notice", send_notice)

    async def dialog():
        kept.clear()
        bot.session.calls.clear()
        await bot.press(OWNER, "menu_protectto", **PICTURE)
        await bot.direct(OWNER, text="@nobody")
        await bot.direct(OWNER, text=f"@user{FRIEND}")
        return [bot.update_id + 498, bot.update_id + 499]

    def deleted():
        return [call.message_ids for call in bot.session.sent("DeleteMessages")]

    # Отправилось: исчезает всё, «Отправлено» чуть позже, а меню возвращается на вкладку.
    tags = await dialog()
    await bot.direct(OWNER, text="секрет")
    await bot.settle()
    notices = [number for _, number in kept]
    assert "Отправлено" in kept[-1][0] and len(notices) == 3
    assert sorted(deleted()[0]) == sorted(tags + notices[:2] + [bot.update_id + 499])
    assert deleted()[1:] == [notices[2:]]
    menu = bot.session.sent("EditMessageMedia", "EditMessageCaption")[-1]
    assert menu.message_id == 7 and menu.reply_markup.inline_keyboard[0][0].callback_data == "menu_protectto"

    # Не отправилось: само сообщение остаётся, а причина исчезает чуть позже.
    tags = await dialog()
    bot.session.rights = {}
    await bot.direct(OWNER, text="секрет")
    await bot.settle()
    notices = [number for _, number in kept]
    assert "не хватает прав" in kept[-1][0]
    assert [sorted(ids) for ids in deleted()] == [sorted(tags + notices[:2]), notices[2:]]

    # Отмена: остаётся только сообщение, в котором её нажали.
    tags = await dialog()
    pressed = kept[-1][1]
    await bot.press(OWNER, "menu_protect", message_id=pressed)
    await bot.settle()
    assert [sorted(ids) for ids in deleted()] == [sorted([7, kept[0][1], *tags])]


async def test_protect_dialog(bot, monkeypatch, speech):
    monkeypatch.setattr(main, "_protect_dialogs", {})
    monkeypatch.setattr(main, "PROTECT_DONE_SEC", 0)
    monkeypatch.setattr(main, "PROTECT_PROBLEM_SEC", 0)

    async def ask(tag):
        await bot.press(OWNER, "menu_protectto", **PICTURE)
        await bot.direct(OWNER, text=tag)

    # Без подключения спрашивать нечего.
    await bot.press(OWNER, "menu_protectto", **PICTURE)
    assert "подключите бота" in bot.session.sent("AnswerCallbackQuery")[-1].text and not main._protect_dialogs
    await bot.connect(OWNER)
    await bot.receive(OWNER, FRIEND, 1, text="привет")
    await protect_ready(bot, {"can_reply": True})

    await ask("что-то не то")
    assert "не похоже на тег" in bot.session.sent()[-1].text
    await bot.direct(OWNER, text="@nobody")
    assert "Не нашёл @nobody" in bot.session.sent()[-1].text
    for tag in (f"@user{FRIEND}", f"user{FRIEND}", f"https://t.me/user{FRIEND}", f" @USER{FRIEND} "):
        await ask(tag)
        assert "Что отправить?" in bot.session.sent()[-1].text and f"@user{FRIEND}" in bot.session.sent()[-1].text
    bot.session.calls.clear()
    await bot.direct(OWNER, text="смотри https://example.com")
    copy, notice = bot.session.sent()
    assert (copy.chat_id, copy.text, copy.protect_content) == (FRIEND, "смотри https://example.com", True)
    assert notice.chat_id == OWNER and "Отправлено" in notice.text

    # Следующее голосовое уже не этому человеку: бот его просто расшифрует.
    await bot.direct(OWNER, **VOICE)
    assert not bot.session.sent("SendVoice") and "привет" in bot.session.sent("EditMessageText")[-1].text
    await ask(f"@user{FRIEND}")
    await bot.direct(OWNER, **VOICE)
    [voice] = bot.session.sent("SendVoice")
    assert (voice.chat_id, voice.voice, voice.protect_content) == (FRIEND, "VOICE", True)

    # Об альбоме бот предупреждает один раз и ждёт дальше.
    await ask(f"@user{FRIEND}")
    bot.session.calls.clear()
    for _ in range(3):
        await bot.direct(OWNER, media_group_id="7", **PHOTO)
    [notice] = bot.session.sent()
    assert "Альбом" in notice.text and not bot.session.sent("SendPhoto")
    await bot.direct(OWNER, caption="одно", **PHOTO)
    assert bot.session.sent("SendPhoto")[0].caption == "одно"

    # Отмена, команда и прошедшее время: сообщение никому не уходит.
    async def cancel():
        await bot.press(OWNER, "menu_protect", **PICTURE)

    async def command():
        await bot.direct(OWNER, text="/start")

    async def wait():
        main._protect_dialogs[OWNER].until = time.monotonic() - 1

    for stop in (cancel, command, wait):
        await ask(f"@user{FRIEND}")
        await stop()
        await bot.direct(OWNER, text="это не для друга")
    assert all(call.chat_id == OWNER for call in bot.session.sent()) and not main._protect_dialogs


@pytest_asyncio.fixture
async def send_protected(bot, monkeypatch):
    """Проходит весь путь кнопки «Отправить» и возвращает всё, что бот после этого прислал."""
    monkeypatch.setattr(main, "_protect_dialogs", {})
    monkeypatch.setattr(main, "PROTECT_DONE_SEC", 0)
    monkeypatch.setattr(main, "PROTECT_PROBLEM_SEC", 0)
    await bot.connect(OWNER)
    await bot.receive(OWNER, FRIEND, 1, text="привет")
    bot.session.rights = {"can_reply": True}

    async def send(target=f"@user{FRIEND}", **content):
        await bot.press(OWNER, "menu_protectto", **PICTURE)
        await bot.direct(OWNER, text=target)
        bot.session.calls.clear()
        await bot.direct(OWNER, **content)
        return bot.session.sent()
    return send


async def test_protected_message_keeps_its_look(bot, send_protected):
    copy, notice = await send_protected(text="привет 😀 мир", entities=[{"type": "bold", "offset": 10, "length": 3}])
    assert (copy.chat_id, copy.text, copy.protect_content) == (FRIEND, "привет 😀 мир", True)
    assert copy.business_connection_id == f"conn{OWNER}" and [e.extract_from(copy.text) for e in copy.entities] == ["мир"]
    assert notice.chat_id == OWNER and "Отправлено" in notice.text
    await send_protected(caption="подпись", caption_entities=[{"type": "bold", "offset": 0, "length": 3}],
                         has_media_spoiler=True, **PHOTO)
    [photo] = bot.session.sent("SendPhoto")
    assert (photo.photo, photo.caption, photo.protect_content, photo.has_spoiler) == ("PIC", "подпись", True, True)
    assert len(photo.caption_entities) == 1
    # В чате с человеком бот ничего не удаляет.
    assert not bot.session.sent("DeleteBusinessMessages")


async def test_protected_message_problems(bot, send_protected):
    async def problem(**content):
        [notice] = await send_protected(**content)
        assert notice.chat_id == OWNER and "Отправлено" not in notice.text
        return notice.text

    assert "не умею" in await problem(location={"latitude": 1, "longitude": 1})
    bot.session.rights = {}
    assert "права отвечать на сообщения" in await problem(text="привет")
    bot.session.rights = {"can_reply": True}
    await bot.press(OWNER, "menu_protectto", **PICTURE)
    await bot.direct(OWNER, text=f"@user{FRIEND}")
    bot.session.fail["SendMessage"] = [TelegramBadRequest(method=None, message="BUSINESS_PEER_USAGE_MISSING")]
    await bot.direct(OWNER, text="привет")
    assert "последние 24 часа" in bot.session.sent()[-1].text


async def test_protected_message_goes_only_to_known_tag(bot, send_protected):
    async def answer(target):
        await bot.press(OWNER, "menu_protectto", **PICTURE)
        await bot.direct(OWNER, text=target)
        return bot.session.sent()[-1].text

    # Чужих собеседников по тегу не найти.
    await bot.connect(OTHER)
    await bot.receive(OTHER, 200, 1, text="привет")
    assert "Не нашёл @user200" in await answer("@user200")
    # Тег перешёл к другому: бот не угадывает, кому отправить личное.
    taken = bot.business(OWNER, 300, 2, text="привет")
    taken["chat"]["username"] = f"user{FRIEND}"
    await bot.feed(business_message=taken)
    assert "был у разных людей" in await answer(f"@user{FRIEND}")
    await bot.receive(OWNER, 123456, 3, text="привет")
    assert "Что отправить?" in await answer("123456")


async def test_protected_message_is_stored_for_ai(bot, send_protected):
    await main.AIChatDB.set_enabled(OWNER, True)
    await main.AIChatDB.set_reading(OWNER, True)
    await send_protected(text="секрет")
    row = (await rows())[-1]
    assert row["outgoing"] == 1 and row["user_id"] == FRIEND


@pytest.mark.parametrize("command", [".защита", ".з"])
async def test_no_protect_command(bot, command):
    """Команды больше нет: в чате это обычный текст, в личке бот никому ничего не отправляет."""
    await protect_ready(bot)
    await say(bot, 10, text=f"{command} секрет")
    assert bot.session.calls == []
    await bot.direct(OWNER, text=f"{command} 123456 секрет")
    assert all(call.chat_id == OWNER for call in bot.session.sent())


async def test_reply_to_own_protected_media_is_not_saved(bot):
    await protect_ready(bot)
    own = bot.business(OWNER, FRIEND, 10, outgoing=True, has_protected_content=True, **PHOTO)
    await say(bot, 11, text="смотри", reply_to_message=own)
    assert bot.session.sent("SendPhoto", "SendMessage") == []


async def test_startup_digest(bot, monkeypatch):
    await bot.connect(OWNER)
    await bot.receive(OWNER, FRIEND, 1, text="раз")
    await bot.receive(OWNER, FRIEND, 2, caption="два", **PHOTO)
    monkeypatch.setattr(main, "IS_BOOTING", True)
    await bot.remove(OWNER, FRIEND, [1, 2])
    bot.session.calls.clear()
    monkeypatch.setattr(main, "LAST_STARTUP_UPDATE_TIME", 0.0)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(main.asyncio, "sleep", lambda _: real_sleep(0))
    await main.process_startup_digest(bot.bot)
    digest, question = bot.session.sent()
    assert "раз" in digest.text and "два" in digest.text and "1" in question.text
    await bot.press(OWNER, "startup_media_yes")
    assert len(bot.session.sent("SendPhoto")) == 1
    assert bot.session.sent("AnswerCallbackQuery")


async def test_startup_report_comes_even_without_pause(bot, monkeypatch):
    """Обновления идут без перерыва, как бывает при многих людях: отчёт всё равно приходит."""
    monkeypatch.setattr(main, "IS_BOOTING", True)
    monkeypatch.setattr(main, "BOOT_SEC", 0)
    monkeypatch.setattr(main, "LAST_STARTUP_UPDATE_TIME", asyncio.get_running_loop().time() + 1000)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(main.asyncio, "sleep", lambda _: real_sleep(0))
    await asyncio.wait_for(main.process_startup_digest(bot.bot), 5)
    assert not main.IS_BOOTING


async def test_old_messages_still_have_working_buttons(bot, monkeypatch, tmp_path):
    """Сообщения старше двух суток Telegram менять не даёт и присылает без содержимого."""
    async def press(data):
        bot.session.calls.clear()
        await bot.press(OWNER, data, date=0)
        return bot.session.sent("AnswerCallbackQuery")[0]

    await press("toggle_notify_updates")
    [screen] = bot.session.sent("SendPhoto")
    assert "Настройки" in screen.caption
    assert screen.reply_markup.inline_keyboard[2][0].icon_custom_emoji_id == ui.CROSS_EMOJI
    assert "слишком старое" in (await press("transcribe")).text
    assert "больше не работает" in (await press("ai_enable")).text
    (tmp_path / "PIC").write_bytes(b"x")
    monkeypatch.setattr(main, "DOWNLOADS_DIR", str(tmp_path))
    main.PENDING_STARTUP_MEDIA[OWNER] = [{
        "type": "delete", "media_type": "photo", "file_id": "PIC", "user_fullname": "x", "user_id": FRIEND, "timestamp": "1"}]
    # Связь пропала ещё на «Отправляю файлы»: они всё равно должны дойти.
    monkeypatch.setattr(main, "OFFLINE_RETRY_SEC", (0,))
    bot.session.fail["SendMessage"] = offline()
    await press("startup_media_yes")
    assert len(bot.session.sent("SendPhoto")) == 1 and "Готово, файлов: 1." in bot.session.sent()[-1].text
    assert os.listdir(tmp_path) == []
    await press("startup_media_no")
    assert "уже отправлены" in bot.session.sent()[-1].text


async def test_command_in_caption(bot):
    await bot.direct(OWNER, caption="/settings@spy_bot", **PHOTO)
    assert "Настройки" in bot.session.sent("SendPhoto")[-1].caption


@pytest.mark.parametrize("content, text", [
    ({"story": {"chat": {"id": 5, "type": "private"}, "id": 1}}, "[История]"),
    ({"checklist": {"title": "Купить", "tasks": [{"id": 1, "text": "молоко"}, {"id": 2, "text": "хлеб"}]}}, "[Список] Купить: молоко; хлеб"),
    ({"game": {"title": "Змейка", "description": "d", "photo": []}}, "[Игра] Змейка"),
    ({"rich_message": {"blocks": [
        {"type": "heading", "text": "Планы", "size": 1},
        {"type": "paragraph", "text": ["Встреча ", {"type": "bold", "text": "в семь"}, " у метро"]},
        {"type": "list", "items": [{"label": "•", "blocks": [{"type": "paragraph", "text": "взять зонт"}]}]},
    ]}}, "Планы\nВстреча в семь у метро\n• взять зонт"),
])
async def test_deleted_message_is_never_empty(bot, content, text):
    await bot.connect(OWNER)
    await bot.receive(OWNER, FRIEND, 1, **content)
    await bot.remove(OWNER, FRIEND, [1])
    assert f"<b>{text}</b>" in bot.session.sent()[-1].text


async def test_deletion_is_reported_after_key_change(bot, monkeypatch):
    await bot.connect(OWNER)
    await bot.receive(OWNER, FRIEND, 1, text="ответ", forward_origin={"type": "hidden_user", "date": 1, "sender_user_name": "Автор"},
                      reply_to_message=bot.business(OWNER, FRIEND, 9, outgoing=True, text="вопрос"))
    monkeypatch.setattr(main, "cipher_suite", main.Fernet(main.Fernet.generate_key()))
    bot.session.calls.clear()
    await bot.remove(OWNER, FRIEND, [1])
    [sent] = bot.session.sent()
    assert "Удалено сообщение" in sent.text and await rows() == []


# --- Изоляция и ИИ ---

async def test_owners_with_same_friend_do_not_mix(bot):
    await bot.connect(OWNER)
    await bot.connect(OTHER)
    await bot.receive(OWNER, FRIEND, 1, text="для первого")
    await bot.receive(OTHER, FRIEND, 1, text="для второго")
    bot.session.calls.clear()
    await bot.remove(OTHER, FRIEND, [1])
    [sent] = bot.session.sent()
    assert sent.chat_id == OTHER and "для второго" in sent.text
    assert [r["owner_id"] for r in await rows()] == [OWNER]


async def test_unknown_connection_is_ignored(bot):
    await bot.receive(OWNER, FRIEND, 1, text="чужое")
    assert await rows() == []


async def test_outgoing_is_stored_only_for_ai(bot):
    await bot.connect(OWNER)
    await bot.receive(OWNER, FRIEND, 1, outgoing=True, text="до")
    assert await rows() == []
    await main.AIChatDB.set_enabled(OWNER, True)
    await main.AIChatDB.set_reading(OWNER, True)
    await bot.receive(OWNER, FRIEND, 2, outgoing=True, text="после")
    await bot.receive(OWNER, FRIEND, 3, text="ответ")
    bot.session.calls.clear()
    await bot.remove(OWNER, FRIEND, [2, 3])
    assert len(bot.session.sent()) == 1 and "ответ" in bot.session.sent()[0].text
    assert await rows() == []


async def test_web_page_for_hosting(monkeypatch):
    """Хостинг и UptimeRobot проверяют, что бот жив. Старая ссылка для Claude больше ничего не отдаёт."""
    import socket

    import aiohttp
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    monkeypatch.setattr(main, "PORT", port)
    monkeypatch.setattr(main, "HOST", "127.0.0.1")
    await main.start_web_server()
    try:
        async with aiohttp.ClientSession(f"http://127.0.0.1:{port}") as http:
            for method, path, status in (("GET", "/", 200), ("HEAD", "/", 200), ("POST", "/mcp/token", 404)):
                async with http.request(method, path) as response:
                    assert response.status == status, path
    finally:
        await main.stop_web_server()


async def test_private_mode(bot, monkeypatch):
    monkeypatch.setattr(main, "PRIVATE_MODE", True)
    await bot.connect(OTHER)
    await bot.receive(OTHER, FRIEND, 1, text="x")
    assert await rows() == [] and await rows("SELECT * FROM connections") == []
    await bot.direct(OTHER, text="/start")
    assert "личный бот" in bot.session.sent()[-1].text
    await bot.direct(OWNER, text="/start")
    assert "ЭТО LOGISPY" in bot.session.sent("SendAnimation")[-1].caption


# --- Меню ---

async def test_all_screens_render(bot, monkeypatch):
    monkeypatch.setattr(main.transcriber, "api_key", "k")
    await bot.direct(OWNER, text="/start")
    for name in ("welcome", "home", "connect", "settings", "ai", "aikey", "security", "mirror", "protect", "protectto", "media"):
        await bot.press(OWNER, f"menu_{name}")
    for text in main.LEGACY_BUTTONS:
        await bot.direct(OWNER, text=text)
    for key in main.UserSettingsDB.DEFAULTS:
        before = (await main.UserSettingsDB.get_settings(OWNER))[key]
        await bot.press(OWNER, f"toggle_{key}")
        assert (await main.UserSettingsDB.get_settings(OWNER))[key] != before
    await bot.press(OWNER, "toggle_user_id")
    for call in bot.session.calls:
        for row in getattr(getattr(call, "reply_markup", None), "inline_keyboard", None) or []:
            assert all(len((b.callback_data or "").encode()) <= 64 for b in row)


async def test_start_message(bot):
    await bot.direct(OWNER, text="/help")
    [first] = bot.session.sent("SendAnimation")
    assert ui.without_custom_emoji(first.caption).startswith(
        "<blockquote expandable><b>ЧТО УМЕЕТ</b>\n<b>@logispy_bot</b>\n\n<b>v.2.1</b> <i>(текущая версия)</i>\n\n❶ ")
    assert first.caption.endswith(
        f'<a href="{ui.REPO_URL}">github</a> <tg-emoji emoji-id="5456274316230439803">🐙</tg-emoji></blockquote>')
    assert not bot.session.sent("EditMessageCaption")
    assert [b.callback_data for row in first.reply_markup.inline_keyboard for b in row] == [
        "menu_connect", "menu_ai", "menu_settings", "menu_media", "menu_protect", "menu_security"]
    assert first.reply_markup.inline_keyboard[0][0].style == "primary"
    assert [b.icon_custom_emoji_id for row in first.reply_markup.inline_keyboard[1:] for b in row] == [
        ui.AI_EMOJI, ui.SETTINGS_EMOJI, ui.VIDEO_EMOJI, ui.PROTECTED_EMOJI, ui.PRIVACY_EMOJI]
    assert first.animation.path.endswith("start.mp4")


async def test_menu_pictures():
    """Приветствие и главный экран — ролики 16:9 без звука, иначе Telegram покажет их как видео. Разделы — картинки такого же размера."""
    for name in ("home", "welcome"):
        clip = open(main.picture_path(name), "rb").read()
        index = clip[clip.index(b"moov"):clip.index(b"mdat")]
        size = index.index(b"tkhd") + 80
        width, height = (int.from_bytes(index[i:i + 4], "big") >> 16 for i in (size, size + 4))
        assert width * 9 == height * 16 and b"soun" not in index and len(clip) < 10_000_000, name
    sections = {main.picture_path(name) for name in main.PICTURES if name != "welcome"}
    assert {os.path.basename(path) for path in sections} == {
        "connect.png", "settings.png", "ai.png", "privacy.png", "protect.png", "media.png"}
    for path in sections:
        header = open(path, "rb").read(24)
        assert int.from_bytes(header[16:20], "big") * 9 == int.from_bytes(header[20:24], "big") * 16


async def test_welcome_until_connected(bot):
    """Нового человека встречает ролик. После подключения /start сразу открывает меню с обычной картинкой."""
    await bot.direct(OWNER, text="/start")
    [first] = bot.session.sent("SendAnimation")
    assert "ЭТО LOGISPY" in first.caption and first.animation.path.endswith("welcome.mp4")
    assert [b.callback_data for row in first.reply_markup.inline_keyboard for b in row] == ["menu_connect", "menu_home"]
    await bot.press(OWNER, "menu_home", **PICTURE)
    menu = bot.session.sent("EditMessageMedia")[-1].media
    assert "ЧТО УМЕЕТ" in menu.caption and menu.media.path.endswith("start.mp4")
    await bot.connect(OWNER)
    await bot.direct(OWNER, text="/start")
    assert "ЧТО УМЕЕТ" in bot.session.sent("SendAnimation")[-1].caption
    # Кнопка «Назад» в старом сообщении тоже ведёт уже в меню.
    await bot.press(OWNER, "menu_welcome", **PICTURE)
    assert "ЧТО УМЕЕТ" in bot.session.sent("EditMessageMedia")[-1].media.caption


async def test_start_without_custom_emoji(bot):
    """Premium закончился: Telegram отклоняет эмодзи или молча их убирает."""
    plain_end = f'<a href="{ui.REPO_URL}">github</a></blockquote>'
    bot.session.fail["SendAnimation"] = [TelegramBadRequest(method=None, message="DOCUMENT_INVALID")]
    await bot.direct(OWNER, text="/help")
    assert [c.caption.endswith(plain_end) for c in bot.session.sent("SendAnimation")] == [True]
    assert not bot.session.sent("EditMessageCaption")
    bot.session.custom_emoji = False
    await bot.direct(OWNER, text="/help")
    edit, = bot.session.sent("EditMessageCaption")
    assert edit.caption.endswith(plain_end)
    assert [(b.text, b.icon_custom_emoji_id) for row in edit.reply_markup.inline_keyboard for b in row] == [
        (text, None) for text in ("Подключить", "ИИ", "Настройки", "Видео и голосовые", "Защищённые сообщения", "Приватность")]
    await bot.connect(OWNER)
    bot.session.fail["SendAnimation"] = [TelegramBadRequest(method=None, message="DOCUMENT_INVALID")]
    await bot.direct(OWNER, text="/help")
    status = bot.session.sent("SendAnimation")[-1].reply_markup.inline_keyboard[0][0]
    assert status.text == "✓ Подключён" and status.icon_custom_emoji_id is None and status.style == "success"


async def test_settings_show_what_is_on(bot):
    """Галочка и крестик видны и без Premium: иначе не понять, что включено."""
    def buttons(call):
        return [(b.text, b.icon_custom_emoji_id) for row in call.reply_markup.inline_keyboard[:-1] for b in row]

    label = "Новости бота"
    for message, method in ((PICTURE, "EditMessageCaption"), ({}, "EditMessageText")):
        await bot.press(OWNER, "toggle_notify_updates", **message)
        assert (label, ui.CROSS_EMOJI) in buttons(bot.session.sent(method)[-1])
        await bot.press(OWNER, "toggle_notify_updates", **message)
        assert (label, ui.CHECK_EMOJI) in buttons(bot.session.sent(method)[-1])

        # Telegram отклонил эмодзи.
        bot.session.fail[method] = [TelegramBadRequest(method=None, message="DOCUMENT_INVALID")]
        await bot.press(OWNER, "toggle_notify_updates", **message)
        assert (f"✕ {label}", None) in buttons(bot.session.sent(method)[-1])
        # Telegram молча их убрал.
        bot.session.custom_emoji = False
        await bot.press(OWNER, "toggle_notify_updates", **message)
        assert (f"✓ {label}", None) in buttons(bot.session.sent(method)[-1])
        bot.session.custom_emoji = True


async def test_privacy_screen(bot, monkeypatch):
    await bot.press(OWNER, "menu_security")
    screen = bot.session.sent("EditMessageMedia")[-1]
    assert "<b>ПРИВАТНОСТЬ</b>" in screen.media.caption and "имена стираются через 30 дней" in screen.media.caption and "❺ Ваши сообщения хранит" in screen.media.caption and "❻" not in screen.media.caption
    assert [line.count("<tg-emoji") for line in screen.media.caption.split("\n")[:4]] == [3, 3, 3, 0]
    assert ui.without_custom_emoji(screen.media.caption).startswith("<b>ПРИВАТНОСТЬ</b>\n\n❶ ")
    (github, render), (back,) = screen.reply_markup.inline_keyboard
    assert (github.url, github.style) == (ui.REPO_URL, "success") and (render.callback_data, render.style) == ("menu_mirror", "primary")
    assert back.callback_data == "menu_home"
    await bot.press(OWNER, "menu_mirror")
    deploy, back = [row[0] for row in bot.session.sent("EditMessageMedia")[-1].reply_markup.inline_keyboard]
    assert deploy.url == ui.DEPLOY_URL and back.callback_data == "menu_security"
    monkeypatch.setattr(main.transcriber, "api_key", "k")
    await bot.press(OWNER, "menu_security")
    assert "❻ Голосовые" in bot.session.sent("EditMessageMedia")[-1].media.caption
    assert [ui._days(n) for n in (1, 3, 7, 12, 21, 30)] == ["1 день", "3 дня", "7 дней", "12 дней", "21 день", "30 дней"]


async def test_ai_chat_menu(bot, monkeypatch):
    async def press(data, uid=OWNER):
        await bot.press(uid, data, **PICTURE)
        edit = bot.session.sent("EditMessageMedia", "EditMessageCaption")[-1]
        return getattr(edit, "media", edit).caption, [[b.text for b in row] for row in edit.reply_markup.inline_keyboard]

    off, on = ([[name], ["Переписка и ключ"], ["← Назад"]] for name in ("Включить", "Выключить"))
    text, buttons = await press("menu_ai")
    assert "<b>ИИ В ЧАТЕ</b>" in text and "не видит" in text and buttons == off
    # Чтение переписки сначала выключено, даже когда ИИ включён.
    text, buttons = await press("aichat_on")
    assert "не видит" in text and "за 24 часа" not in text and "без него ИИ не ответит" in text and buttons == on
    monkeypatch.setattr(main.ai_chat, "key", "SHARED")
    monkeypatch.setattr(main, "USER_ID", 999)
    assert "<b>10 из 10</b>" in (await press("menu_ai"))[0]
    # Перед разрешением человек видит, куда уйдут сообщения.
    text, buttons = await press("menu_aikey")
    assert "Чтение переписки: выключено" in text and "Google может показать переписку" in text and "платный ключ" in text and "Свой ключ" in text
    assert buttons == [["Разрешить чтение"], ["← Назад"]]
    text, buttons = await press("airead_on")
    assert "Чтение переписки: включено" in text and buttons == [["Запретить чтение"], ["← Назад"]]
    text, buttons = await press("menu_ai")
    assert "за 24 часа" in text and "не видит" not in text and buttons == on
    text, buttons = await press("menu_ai", OTHER)
    assert "не видит" in text and buttons == off
    # После выключения ИИ разрешение нужно дать заново.
    await press("aichat_off")
    assert "не видит" in (await press("aichat_on"))[0]
    # Premium закончился: шпион пропадает целиком, без пустых квадратов на его месте.
    bot.session.custom_emoji = False
    text, _ = await press("menu_ai")
    assert text.startswith("<b>ИИ В ЧАТЕ</b>") and "tg-emoji" not in text


@pytest_asyncio.fixture
async def ai(bot, monkeypatch):
    """ИИ включён, вместо Gemini записываем, что ему ушло бы."""
    await protect_ready(bot)
    asked = []

    async def ask(system, prompt):
        asked.append((system, prompt))
        return "Ответ <b> & [ссылка](http://x)"

    monkeypatch.setattr(main.ai_chat, "ask", ask)
    monkeypatch.setattr(main.ai_chat, "key", "SHARED")
    # OWNER подключил бота, но сам бот принадлежит не ему: у обычного человека есть лимит.
    monkeypatch.setattr(main, "USER_ID", 999)
    await main.AIChatDB.set_enabled(OWNER, True)
    return asked


ROBOT = f'<tg-emoji emoji-id="{ui.AI_EMOJI}">🤖</tg-emoji>'


async def test_texts_do_not_address_user_informally():
    screens = [ui.home_screen(False), ui.connect_screen("spy_bot"), ui.security_screen(30, "api"),
               ui.protect_screen(), ui.protect_target_screen(), ui.protect_content_request("Имя"), ui.media_screen({}, True)]
    screens += [ui.ai_chat_screen(True, reads, left, service) for reads in (True, False) for left in (None, 0, 5) for service in ("", "OpenAI")]
    screens += [ui.ai_key_screen(True, service, "abcd", unlimited) for service in ("", "Gemini", "OpenAI") for unlimited in (True, False)]
    for text, _ in screens:
        assert not re.search(r"(?i)\b(ты|теб[яе]|тво\w+|хочешь|добавь|пришли|пиши|создай|нажми)\b", text), text


async def test_ai_answers_in_chat(bot, ai):
    await bot.receive(OWNER, FRIEND, 9, text="тайна из чата")
    await say(bot, 10, text=".Ai кто прав?")
    # Сначала один анимированный эмодзи, потом он же становится ответом.
    [thinking] = bot.session.sent()
    [answer] = bot.session.sent("EditMessageText")
    assert thinking.text == f'<tg-emoji emoji-id="{ui.THINKING_EMOJI}">🤔</tg-emoji>'
    assert thinking.reply_parameters.message_id == 10 and answer.message_id > 1000
    for message in (thinking, answer):
        assert (message.chat_id, message.business_connection_id) == (FRIEND, f"conn{OWNER}")
    assert answer.text == f"{ROBOT} <b>Ответ &lt;b&gt; &amp; [ссылка](http://x)</b>" and answer.parse_mode == "html"
    assert answer.link_preview_options.is_disabled
    [(system, prompt)] = ai
    assert prompt == "Вопрос владельца: кто прав?" and "не видна" in system and "оба собеседника" in system
    # Чтение не разрешено: ни в запрос, ни в базу ничего лишнего не попало.
    assert [row["message_id"] for row in await rows()] == [9]
    assert "9 из 10" in (await main.get_screen("ai", OWNER, bot.bot))[0]


async def test_ai_checks_facts(bot, monkeypatch, ai, caplog):
    queries, prompts, replies = [], [], []

    async def ask(system, prompt):
        prompts.append((system, prompt))
        return replies.pop(0)

    async def search(query):
        queries.append(query)
        return found

    def item(source, text):
        return main.websearch.Found(source, f"https://x/{len(text)}?a=1&b=2", text)

    found = [item("Википедия", "раз"), item("Газета <b>", "двас"), item("Википедия", "триии")]
    monkeypatch.setattr(main.ai_chat, "ask", ask)
    monkeypatch.setattr(main.websearch, "search", search)

    replies[:] = ["ПОИСК: банан ягода", "Правда, банан это ягода [2, 1][3]. Проверено [9]"]
    await say(bot, 10, text=".ai это правда?", reply_to_message=bot.business(OWNER, FRIEND, 9, text="банан это ягода"))
    answer = bot.session.sent("EditMessageText")[-1]
    # Ссылки только на то, на что сослался ИИ, по одной на источник, и адреса берутся из поиска.
    assert answer.text == (
        f'{ROBOT} <b>Правда, банан это ягода. Проверено</b>\n\n'
        f'{ui.SOURCES} <a href="https://x/4?a=1&amp;b=2">Газета &lt;b&gt;</a>, <a href="https://x/3?a=1&amp;b=2">Википедия</a>')
    assert queries == ["банан ягода"] and "банан ягода" not in caplog.text
    (first, _), (second, prompt) = prompts
    assert "ПОИСК: запрос" in first and "ПОИСК: запрос" not in second and "Поиск уже сделан" in second
    assert '"номер": 2, "источник": "Газета <b>"' in prompt and "банан это ягода" in prompt
    # Поиск не считается вторым запросом из пробных.
    assert await main.AIChatDB.trial_left(OWNER) == ui.AI_TRIAL_LIMIT - 1

    # Ничего не нашлось, а потом ИИ просит искать без конца.
    found = []
    replies[:] = ["ПОИСК: ерунда", "Проверить не вышло"]
    await say(bot, 11, text=".ai мне вопрос")
    assert '"найдено в интернете": "ничего"' in prompts[-1][1] and "Проверить не вышло" in warnings(bot)[-1]
    assert "🔎" not in warnings(bot)[-1]
    replies[:] = ["ПОИСК: ерунда", "ПОИСК: ещё ерунда"]
    await say(bot, 12, text=".ai вопрос")
    assert "Найти ответ не вышло" in warnings(bot)[-1] and len(queries) == 3


@pytest.mark.parametrize("code", [
    "Держи:\n```\nпривет\n```",
    "import os\n\ndef main():\n    print('hi')",
    "function add(a, b) {\n  return a + b;\n}",
    "<div class='x'>\n<p>текст</p>\n</div>",
    "x = int(input())\nfor i in range(x):\n    print(i)",
    "SELECT * FROM users\nINSERT INTO users VALUES (1)",
    "Сначала так:\npip install aiogram\ngit clone x",
    "int total = sum(1, 2);\nshow(total);",
    "итог: console\n$name = 'Аня';\necho($name);",
])
async def test_ai_never_sends_code(bot, ai, monkeypatch, code):
    async def ask(system, prompt):
        assert f"ответь только: «{main.AI_NO_CODE}»" in system and "Не решай, кто прав" in system
        return code

    monkeypatch.setattr(main.ai_chat, "ask", ask)
    await say(bot, 10, text=".ai напиши код")
    assert bot.session.sent("EditMessageText")[-1].text == f"{ROBOT} <b>{main.AI_NO_CODE}</b>"


@pytest.mark.parametrize("text", [
    "Договорились на 19:00. Осталось без ответа:\n• кто купит билеты;\n• где встречаемся (центр или вокзал);\n• сколько с человека.",
    "Расхождение одно:\nв 14:20 названа сумма 5000 (без доставки),\nв 18:05 уже 5600 (с доставкой).\n\nЦена = товар + доставка.",
    "Обсуждали питон: спорили, нужен ли import в начале файла. Решили спросить у друга :)\n\nТон спокойный {почти}",
    "Договорились так:\n• среда (вечер);\n• пятница (утро);\n• суббота (весь день).",
    "Кто что сказал:\n1. Он приедет (5 мая);\n2. Деньги вернёт (до 10 мая);",
    "Цены = за штуку (без доставки);\nсрок = неделя (рабочая);",
    "If you mean the meeting:\nit was moved to Friday.\nFor both of you: the place is the same.",
])
async def test_ordinary_answers_are_not_code(text):
    assert not main.has_code(text)


async def test_websearch(monkeypatch):
    news = """<rss><channel><item><title>Заголовок - с тире - Газета</title><link>https://n/1</link>
        <pubDate>Tue, 29 Dec 2026 07:47:00 GMT</pubDate><source url="x">Газета</source></item></channel></rss>"""
    pages = {"1": {"index": 2, "title": "Б", "extract": "второй", "fullurl": "https://w/2"},
             "2": {"index": 1, "title": "А", "extract": "первый", "fullurl": "https://w/1"}}
    status, asked = {"wiki": 200}, []

    async def wiki(request):
        asked.append(request.query["gsrsearch"])
        return web.json_response({"query": {"pages": pages}}, status=status["wiki"])

    async def rss(request):
        return web.Response(text=news, content_type="application/xml")

    app = web.Application()
    app.router.add_get("/w/api.php", wiki)
    app.router.add_get("/rss/search", rss)
    async with TestServer(app) as server:
        real = main.websearch.aiohttp.ClientSession.get
        monkeypatch.setattr(main.websearch.aiohttp.ClientSession, "get", lambda self, url, **kw: real(
            self, str(server.make_url("/" + url.split("/", 3)[3])), **kw))
        found = await main.websearch.search("  что\nтакое " + "ы" * 500)
        assert [(f.source, f.text) for f in found] == [
            ("Википедия", "А. первый"), ("Википедия", "Б. второй"), ("Газета", "29.12.2026. Заголовок - с тире")]
        assert asked[0].startswith("что такое ы") and len(asked[0]) == main.websearch.QUERY_CHARS
        # Один источник сломался, второй всё равно помогает.
        status["wiki"] = 500
        assert [f.source for f in await main.websearch.search("что")] == ["Газета"]


async def test_ai_explains_replied_message(bot, ai):
    await say(bot, 11, text=".ai", reply_to_message=bot.business(OWNER, FRIEND, 10, text="ну ок."))
    assert "ну ок." in ai[0][1] and "Разбери это сообщение" in ai[0][1]
    await say(bot, 12, text=".ai", reply_to_message=bot.business(OWNER, FRIEND, 10, **PHOTO))
    assert "нет текста" in warnings(bot)[0] and len(ai) == 1


async def test_ai_private_answer(bot, ai):
    await say(bot, 10, text=".ai мне что ответить <ей>?")
    assert bot.session.sent("DeleteBusinessMessages")[0].message_ids == [10]
    # Анимация тоже только в личке: в чате не появляется ничего.
    [draft] = bot.session.sent("SendMessageDraft")
    assert draft.chat_id == OWNER and draft.text == "" and not bot.session.sent("EditMessageText")
    [answer] = bot.session.sent()
    assert answer.chat_id == OWNER and "что ответить &lt;ей&gt;?" in answer.text and "Ответ &lt;b&gt; &amp;" in answer.text
    assert "увидит только он" in ai[0][0] and "Вопрос владельца: что ответить" in ai[0][1]
    # Команду удалить нельзя: владелец должен узнать, что её видно.
    bot.session.fail["DeleteBusinessMessages"] = [TelegramBadRequest(SendMessage(chat_id=1, text="x"), "no rights")]
    await say(bot, 11, text=".ai мне ещё вопрос")
    assert "удалите её сами" in warnings(bot)[-1]


async def test_private_question_never_stays_in_chat(bot, ai, monkeypatch):
    """ИИ отказал, а собеседник вопрос всё равно видеть не должен. Владельцу он возвращается целиком."""
    question = "он мне врёт? " * 100
    removed = lambda: [c.message_ids[0] for c in bot.session.sent("DeleteBusinessMessages")]
    await main.SystemStateDB.set_value(f"ai_trial_{OWNER}", str(ui.AI_TRIAL_LIMIT))
    await say(bot, 10, text=f".ai мне {question}")
    assert removed() == [10] and "запросов кончились" in warnings(bot)[-1] and question.strip() in warnings(bot)[-1]
    await main.AIChatDB.set_enabled(OWNER, False)
    await say(bot, 11, text=".ai мне вопрос")
    assert removed() == [10, 11] and "выключена" in warnings(bot)[-1]
    # Команда была подписью: вместе с ней пропало бы и фото, поэтому только предупреждаем.
    await say(bot, 12, caption=".ai мне что тут?", **PHOTO)
    assert removed() == [10, 11] and "собеседник его видит" in warnings(bot)[-1]


async def test_unexpected_ai_error_is_reported(bot, ai, monkeypatch):
    async def ask(system, prompt):
        raise KeyError("choices")
    monkeypatch.setattr(main.ai_chat, "ask", ask)
    await say(bot, 10, text=".ai вопрос")
    assert "что-то сломалось" in warnings(bot)[-1] and not main._ai_busy
    assert await main.AIChatDB.trial_left(OWNER) == ui.AI_TRIAL_LIMIT


async def test_ai_reads_chat_only_after_permission(bot, ai):
    old = int(datetime.now(timezone.utc).timestamp()) - 25 * 3600
    await bot.receive(OWNER, FRIEND, 5, text="вчерашнее", date=old)
    await bot.receive(OWNER, FRIEND, 6, text="привет")
    await say(bot, 7, text="моё до разрешения")
    await say(bot, 8, text=".ai")
    [hint] = bot.session.sent()
    assert hint.chat_id == OWNER and hint.reply_markup.inline_keyboard[0][0].callback_data == "menu_aikey" and ai == []

    await bot.press(OWNER, "airead_on", **PICTURE)
    assert "с этого момента" in bot.session.sent("AnswerCallbackQuery")[-1].text
    await say(bot, 20, text="моё после")
    await bot.receive(OWNER, FRIEND, 21, text="удалю это")
    await bot.remove(OWNER, FRIEND, [21])
    await bot.receive(OWNER, 77, 22, text="другой чат")
    await bot.connect(OTHER)
    await bot.receive(OTHER, FRIEND, 23, text="чужая переписка")
    await say(bot, 24, text=".ai")
    prompt = ai[-1][1]
    history = json.loads(prompt.split("\n")[1])["переписка за сутки"]
    assert [m["text"] for m in history] == ["привет", "моё после"] and "что ты заметил" in prompt
    assert f"user{FRIEND}" not in prompt and "вчерашнее" not in prompt

    # Запретил чтение: свои сообщения стёрты и больше не копятся.
    await bot.press(OWNER, "airead_off", **PICTURE)
    await say(bot, 25, text="моё потом")
    assert not [row for row in await rows() if row["outgoing"]]


async def test_ai_trial_is_given_once(bot, ai):
    for number in range(ui.AI_TRIAL_LIMIT + 1):
        await say(bot, 100 + number, text=".ai вопрос")
    assert len(ai) == ui.AI_TRIAL_LIMIT
    # В личку: предупреждения на трёх последних запросах, потом отказ.
    *notices, end = [c for c in bot.session.sent() if c.chat_id == OWNER]
    icon = f'<tg-emoji emoji-id="{ui.TRIAL_EMOJI}">❗</tg-emoji>'
    assert [c.text for c in notices] == [
        f"{icon} <b>Осталось 3 пробных запроса</b>", f"{icon} <b>Осталось 2 пробных запроса</b>",
        f"{icon} <b>Остался 1 пробный запрос</b>"]
    assert "Пробные 10 запросов кончились" in end.text
    assert end.reply_markup.inline_keyboard[0][0].callback_data == "menu_aikey"
    assert "без него ИИ не ответит" in (await main.get_screen("ai", OWNER, bot.bot))[0]
    assert await main.AIChatDB.trial_left(OTHER) == ui.AI_TRIAL_LIMIT


KEYS = {
    "Gemini": "AIza" + "g" * 35, "OpenAI": "sk-proj-" + "o_-" * 12,
    "Claude": "sk-ant-api03-" + "c" * 40, "OpenRouter": "sk-or-v1-" + "a1" * 20,
}


@pytest.fixture
def services(monkeypatch):
    """Вместо настоящих сервисов: какой ключ куда ушёл. В refuse лежит отказ для проверки ключа."""
    class Services:
        used, refuse = [], None

    async def check(self):
        if Services.refuse:
            raise Services.refuse

    async def ask(self, system, prompt):
        Services.used.append((self.provider.name, self.key))
        return "ответ"

    monkeypatch.setattr(AIChat, "check", check)
    monkeypatch.setattr(AIChat, "ask", ask)
    return Services


@pytest.mark.parametrize("name", KEYS)
async def test_own_key_replaces_trial(bot, ai, services, name):
    key = KEYS[name]
    await main.SystemStateDB.set_value(f"ai_trial_{OWNER}", "10")
    await bot.direct(OWNER, text=f" {key} ")
    assert len(bot.session.sent("DeleteMessage")) == 1 and f"Ключ {name} подошёл" in bot.session.sent()[-1].text
    await say(bot, 10, text=".ai вопрос")
    assert services.used == [(name, key)] and await main.AIKeyDB.client(OWNER) is await main.AIKeyDB.client(OWNER)
    # Ключ виден только хвостом, в базе он зашифрован.
    text, keyboard = await main.get_screen("aikey", OWNER, bot.bot)
    assert f"{name}, …{key[-4:]}" in text and name in (await main.get_screen("ai", OWNER, bot.bot))[0]
    everything = json.dumps(await rows("SELECT * FROM messages") + await rows("SELECT * FROM system_state"), default=str)
    assert key not in everything and all(key not in str(c) for c in bot.session.calls)
    # Чужому человеку ключ не достаётся и не показывается.
    assert await main.AIKeyDB.client(OTHER) is main.ai_chat
    assert "не добавлен" in (await main.get_screen("aikey", OTHER, bot.bot))[0]


async def test_bot_owner_has_no_limit(bot, ai, monkeypatch):
    monkeypatch.setattr(main, "USER_ID", OWNER)
    await main.SystemStateDB.set_value(f"ai_trial_{OWNER}", "10")
    for number in range(ui.AI_TRIAL_LIMIT + 5):
        await say(bot, 100 + number, text=".ai вопрос")
    assert len(ai) == ui.AI_TRIAL_LIMIT + 5 and warnings(bot) == []
    assert "без лимита" in (await main.get_screen("ai", OWNER, bot.bot))[0]
    assert "У владельца бота лимита нет" in (await main.get_screen("aikey", OWNER, bot.bot))[0]
    assert "10 из 10" in ui.ai_chat_screen(True, False, await main.AIChatDB.trial_left(OTHER))[0]
    # Без общего ключа отвечать нечем и владельцу.
    monkeypatch.setattr(main.ai_chat, "key", "")
    assert "без него ИИ не ответит" in (await main.get_screen("ai", OWNER, bot.bot))[0]


async def test_trial_notice_cases(bot, ai, services):
    # После ответа в личку уведомление приходит отдельно и последним.
    await main.SystemStateDB.set_value(f"ai_trial_{OWNER}", "7")
    await say(bot, 10, text=".ai мне вопрос")
    answer, notice = warnings(bot)
    assert "Ответ" in answer and "Осталось 2 пробных запроса" in notice
    # Premium закончился: то же самое с обычным значком.
    bot.session.fail["SendMessage"] = [TelegramBadRequest(method=None, message="DOCUMENT_INVALID")]
    await main.send_notice(bot.bot, OWNER, ui.trial_notice(3))
    assert warnings(bot)[-1] == "❗ <b>Осталось 3 пробных запроса</b>"
    # Со своим ключом считать нечего.
    await bot.direct(OWNER, text=KEYS["OpenAI"])
    before = len(bot.session.sent())
    await say(bot, 11, text=".ai вопрос")
    assert [c.chat_id for c in bot.session.sent()[before:]] == [FRIEND]


async def test_own_key_is_deleted(bot, ai, services):
    await bot.direct(OWNER, text=KEYS["Claude"])
    await bot.direct(OTHER, text=KEYS["OpenAI"])
    await bot.press(OWNER, "airead_on", **PICTURE)
    await bot.press(OWNER, "aikey_delete", **PICTURE)
    # Читать переписку разрешали со своим ключом, на общий бесплатный она уходить не должна.
    assert "выключено" in bot.session.sent("AnswerCallbackQuery")[-1].text and not await main.AIChatDB.may_read(OWNER)
    assert await main.AIKeyDB.client(OWNER) is main.ai_chat
    assert (await main.AIKeyDB.client(OTHER)).key == KEYS["OpenAI"]
    assert not await rows(f"SELECT * FROM system_state WHERE key = 'ai_key_{OWNER}'")


async def test_bad_key_is_not_saved(bot, ai, services):
    services.refuse = AIError("OpenAI не принял ключ.")
    await bot.direct(OWNER, text=KEYS["OpenAI"])
    assert "не принял ключ" in bot.session.sent()[-1].text and "я удалил" in bot.session.sent()[-1].text
    assert await main.AIKeyDB.client(OWNER) is main.ai_chat
    bot.session.fail["DeleteMessage"] = [TelegramBadRequest(method=None, message="message can't be deleted")]
    await bot.direct(OWNER, text=KEYS["OpenAI"])
    assert "удалите его сами" in bot.session.sent()[-1].text
    await bot.direct(OWNER, text="sk- это не ключ")
    assert len(bot.session.sent("DeleteMessage")) == 1


async def test_ai_refuses(bot, ai, monkeypatch):
    # Собеседник командой пользоваться не может, похожие слова команду не запускают.
    await bot.receive(OWNER, FRIEND, 10, text=".ai кто прав?")
    await say(bot, 11, text=".airdrop сегодня")
    assert bot.session.calls == [] and ai == []
    await say(bot, 12, text=".ai старое", date=int(datetime.now(timezone.utc).timestamp()) - 3600)
    await say(bot, 13, caption=".ai что тут?", **PHOTO)
    main._ai_busy.add(OWNER)
    await say(bot, 14, text=".ai второй вопрос")
    main._ai_busy.clear()
    await main.AIChatDB.set_enabled(OWNER, False)
    await say(bot, 15, text=".ai вопрос")
    texts = warnings(bot)
    for text, reason in zip(texts, ("был выключен", "только текст", "Ещё думаю", "выключена"), strict=True):
        assert reason in text
    assert ai == [] and all(c.chat_id == OWNER for c in bot.session.sent())


async def test_ai_answer_is_not_lost(bot, ai):
    # Telegram не пускает в чат ни анимацию, ни ответ.
    bot.session.fail["SendMessage"] = [
        TelegramBadRequest(SendMessage(chat_id=1, text="x"), "BUSINESS_PEER_USAGE_MISSING") for _ in range(2)]
    await say(bot, 10, text=".ai вопрос")
    [answer] = bot.session.sent()
    assert answer.chat_id == OWNER and "не дал ответить в этом чате" in answer.text and "Ответ &lt;b&gt;" in answer.text
    assert "24 часа" in answer.text and not answer.reply_markup
    assert '<tg-emoji emoji-id="6039573425268201570">❓</tg-emoji> вопрос' in answer.text


async def test_ai_names_missing_rights(bot, ai):
    async def refused(message_id, text, **rights):
        bot.session.calls.clear()
        bot.session.rights = rights
        await say(bot, message_id, text=text)
        [answer] = bot.session.sent()
        assert answer.chat_id == OWNER and "Ответ &lt;b&gt;" in answer.text
        return answer

    invalid = [TelegramBadRequest(SendMessage(chat_id=1, text="x"), "BUSINESS_PEER_INVALID") for _ in range(2)]
    bot.session.fail["SendMessage"] = list(invalid)
    answer = await refused(10, ".ai вопрос", can_read_messages=True)
    assert "нет права отвечать" in answer.text and "24 часа" not in answer.text
    assert answer.reply_markup.inline_keyboard[0][0].url == "tg://settings/edit"
    # Право есть, а Telegram всё равно отказал: ни права, ни сутки не виним.
    bot.session.fail["SendMessage"] = list(invalid)
    answer = await refused(11, ".ai вопрос", can_reply=True)
    assert "не дал ответить" in answer.text and "права" not in answer.text and "24 часа" not in answer.text
    bot.session.fail["DeleteBusinessMessages"] = [TelegramBadRequest(SendMessage(chat_id=1, text="x"), "no rights")]
    answer = await refused(12, ".ai мне вопрос", can_reply=True)
    assert "нет права удалять" in answer.text


async def test_ai_thinking_never_stays_in_chat(bot, ai, monkeypatch):
    def refuse(text="no rights"):
        return TelegramBadRequest(method=None, message=text)

    async def fail(system, prompt):
        raise AIError("ИИ сейчас не отвечает.")

    # Кастомный эмодзи не разрешён: показываем обычный.
    bot.session.fail["SendMessage"] = [refuse("DOCUMENT_INVALID")]
    await say(bot, 10, text=".ai вопрос")
    assert bot.session.sent()[-1].text == "🤔" and len(bot.session.sent("EditMessageText")) == 1

    # То же с роботом: без Premium ответ уходит с обычным и не теряется.
    bot.session.fail["EditMessageText"] = [refuse("DOCUMENT_INVALID")]
    await say(bot, 14, text=".ai вопрос")
    assert bot.session.sent("EditMessageText")[-1].text.startswith("🤖 <b>Ответ")
    assert not bot.session.sent("DeleteBusinessMessages")

    # Анимацию не вышло превратить в ответ: убираем её и отвечаем новым сообщением.
    bot.session.fail["EditMessageText"] = [refuse(), refuse()]
    await say(bot, 11, text=".ai вопрос")
    assert len(bot.session.sent("DeleteBusinessMessages")) == 1
    assert bot.session.sent()[-1].text.startswith(f"{ROBOT} <b>Ответ") and bot.session.sent()[-1].reply_parameters.message_id == 11

    # ИИ не ответил: анимация исчезает, а если удалять нельзя, то меняется на короткий текст.
    monkeypatch.setattr(main.ai_chat, "ask", fail)
    await say(bot, 12, text=".ai вопрос")
    assert len(bot.session.sent("DeleteBusinessMessages")) == 2 and len(bot.session.sent("EditMessageText")) == 2
    bot.session.fail["DeleteBusinessMessages"] = [refuse()]
    await say(bot, 13, text=".ai вопрос")
    assert bot.session.sent("EditMessageText")[-1].text == f"{ROBOT} <b>Ответить не получилось</b>"
    assert "ИИ сейчас не отвечает" in warnings(bot)[-1]


async def test_ai_failure_does_not_spend_limit(bot, ai, monkeypatch):
    async def ask(system, prompt):
        raise AIError("ИИ не ответил.")
    monkeypatch.setattr(main.ai_chat, "ask", ask)
    await say(bot, 10, text=".ai вопрос")
    assert "ИИ не ответил" in warnings(bot)[0] and not main._ai_busy
    assert await main.AIChatDB.trial_left(OWNER) == ui.AI_TRIAL_LIMIT


async def test_requests_to_services():
    replies, requests = [], []

    async def handler(request):
        body = await request.json() if request.method == "POST" else None
        requests.append((request.path, dict(request.headers), body))
        status, answer = replies.pop(0)
        return web.json_response(answer, status=status, headers={"Location": "/elsewhere"} if status == 302 else None)

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handler)
    good = (200, {"choices": [{"message": {"content": "## Итог\n**Он** прав\n* раз"}}]})
    async with TestServer(app) as server:
        def client(provider=GEMINI, own=False):
            return AIChat("KEY", provider._replace(url=str(server.make_url("")).rstrip("/"), spare=()), own)

        # У сильной модели кончился лимит: отвечает следующая, а первую минуту не трогаем.
        chat = client()
        replies += [(429, {"error": "quota"}), good, good]
        assert await chat.ask("правила", "вопрос") == "Итог\nОн прав\n• раз"
        await chat.ask("правила", "вопрос")
        assert [body["model"] for _, _, body in requests] == ["gemini-helium", "gemini-4-hydrogen", "gemini-4-hydrogen"]

        for provider in (OPENAI, OPENROUTER):
            replies.append(good)
            await client(provider, own=True).ask("правила", "вопрос")
            path, headers, body = requests[-1]
            assert path == "/chat/completions" and headers["Authorization"] == "Bearer KEY"
            assert [m["content"] for m in body["messages"]] == ["правила", "вопрос"]
        replies.append((200, {"content": [{"type": "thinking", "thinking": "хм"}, {"type": "text", "text": "Да"}]}))
        assert await client(CLAUDE, own=True).ask("правила", "вопрос") == "Да"
        path, headers, body = requests[-1]
        assert path == "/messages" and headers["x-api-key"] == "KEY" and "Authorization" not in headers
        assert body["system"] == "правила" and body["messages"] == [{"role": "user", "content": "вопрос"}]

        for provider, own, reply, reason in (
            (GEMINI, False, (400, [{"error": {"message": "Please pass a valid API key"}}]), "GEMINI_API_KEY"),
            (GEMINI, True, (400, [{"error": {"message": "User location is not supported for the API use."}}]), "в стране"),
            (GEMINI, False, (200, {"choices": [{"message": {}, "finish_reason": "content_filter"}]}), "не стал отвечать"),
            (OPENAI, True, (401, {"error": {"message": "Incorrect API key provided"}}), "OpenAI не принял ключ"),
            (OPENAI, True, (403, {"error": {"message": "Country, region, or territory not supported"}}), "в стране"),
            (OPENAI, True, (429, {"error": {"code": "credit_balance_exhausted"}}), "кончились деньги"),
            (OPENAI, True, (429, {"error": {"message": "Rate limit reached"}}), "лимит запросов"),
            (CLAUDE, True, (400, {"error": {"message": "You have reached your API usage limits"}}), "кончились деньги"),
            (CLAUDE, True, (529, {"error": {"type": "overloaded_error"}}), "сейчас не отвечает"),
            (OPENROUTER, True, (402, {"error": {}}), "кончились деньги"),
            (OPENROUTER, True, (302, {}), "отклонил"),
        ):
            replies.append(reply)
            with pytest.raises(AIError, match=reason):
                await client(provider, own).ask("a", "b")
        replies += [(429, {})] * len(GEMINI.models)
        with pytest.raises(AIError, match="Общий лимит"):
            await client().ask("a", "b")

        for provider in PROVIDERS:
            replies += [(200, {}), (401, {})]
            await client(provider, own=True).check()
            assert requests[-1][0] == provider.check_path
            with pytest.raises(AIError, match="не принял ключ"):
                await client(provider, own=True).check()
        assert replies == []
    with pytest.raises(AIError, match="Общего ключа"):
        await AIChat().ask("a", "b")


async def test_models_race(monkeypatch):
    monkeypatch.setattr("ai.NEXT_SEC", 0.1)
    monkeypatch.setattr("ai.STRONG_SEC", 0.3)
    monkeypatch.setattr("ai.ANSWER_SEC", 1)
    helium, hydrogen, *others = GEMINI.models
    lite, lite2 = GEMINI.spare
    asked, delay, status = [], {}, {}

    async def handler(request):
        body = await request.json()
        model = body["model"]
        assert body["reasoning_effort"] == ("minimal" if model in GEMINI.spare else "low")
        asked.append(model)
        await asyncio.sleep(delay.get(model, 0))
        return web.json_response({"choices": [{"message": {"content": model}}]}, status=status.get(model, 200))

    app = web.Application()
    app.router.add_post("/chat/completions", handler)
    async with TestServer(app, handler_cancellation=True) as server:
        def client():
            asked.clear(), delay.clear(), status.clear()
            return AIChat("KEY", GEMINI._replace(url=str(server.make_url("")).rstrip("/")))

        # Быстрая ответила раньше, но сильная успела: берём сильную и лишних не спрашиваем.
        chat = client()
        delay[helium] = 0.05
        assert await chat.ask("a", "b") == helium and sorted(asked) == sorted([helium, lite])

        # Первая молчит: зовём вторую, а на следующий вопрос начинаем сразу с неё.
        chat = client()
        delay[helium] = 5
        assert await chat.ask("a", "b") == hydrogen
        asked.clear()
        assert await chat.ask("a", "b") == hydrogen and helium not in asked

        # Как было на самом деле: две сильные перегружены, две молчат. Отвечает быстрая, а потом сразу она.
        chat = client()
        status.update({helium: 503, hydrogen: 503})
        delay.update({model: 5 for model in others})
        started = time.monotonic()
        assert await chat.ask("a", "b") == lite and time.monotonic() - started < 0.6
        asked.clear()
        started = time.monotonic()
        assert await chat.ask("a", "b") == lite and time.monotonic() - started < 0.1 and asked == [lite]

        # Сильные не успели: пять минут отвечает сразу быстрая, даже если до части сильных очередь не дошла.
        monkeypatch.setattr("ai.STRONG_SEC", 0.15)
        chat = client()
        delay.update({helium: 5, hydrogen: 5})
        assert await chat.ask("a", "b") == lite and others[0] not in asked
        asked.clear()
        assert await chat.ask("a", "b") == lite and asked == [lite]

        # Молчат все: ждём не дольше общего срока, а когда оживут, спрашиваем снова.
        chat = client()
        delay.update({model: 5 for model in GEMINI.models + GEMINI.spare})
        started = time.monotonic()
        with pytest.raises(AIError, match="сейчас не отвечает"):
            await chat.ask("a", "b")
        assert time.monotonic() - started < 1.5
        delay.clear()
        assert await chat.ask("a", "b") == helium


async def test_own_key_never_gets_to_log(caplog):
    chat = AIChat("sk-proj-SECRETSECRET", OPENAI, own=True)
    chat._refusal(401, "Incorrect API key provided: sk-proj-SECR****CRET")
    assert "SECR" not in caplog.text and "OpenAI" in caplog.text


async def test_startup_notice(bot):
    now = main.datetime.now(main.timezone.utc).isoformat()
    await main.notify_startup(bot.bot, now)
    notice = bot.session.sent("SendMessage")[-1]
    assert notice.chat_id == OWNER and notice.parse_mode == "html"
    assert notice.text == f'<tg-emoji emoji-id="{ui.ONLINE_EMOJI}">🟢</tg-emoji> <b>Бот перезапущен, v.2.1</b>'
    bot.session.fail["SendMessage"] = [TelegramBadRequest(method=None, message="DOCUMENT_INVALID")]
    await main.notify_startup(bot.bot, None)
    notice = bot.session.sent("SendMessage")[-1]
    assert notice.text == "🟢 <b>Бот запущен, v.2.1</b>" and notice.parse_mode == "html"


PICTURE = {"photo": [{"file_id": "p", "file_unique_id": "p", "width": 16, "height": 9}], "caption": "x"}


async def test_connect_window(bot):
    await bot.press(OWNER, "menu_connect", **PICTURE)
    window = bot.session.sent("EditMessageMedia")[-1]
    assert window.message_id == 7 and window.media.media.path.endswith("connect.png") and "@spy_bot" in window.media.caption
    settings, back = [row[0] for row in window.reply_markup.inline_keyboard]
    assert settings.url == "tg://settings/edit" and back.callback_data == "menu_welcome"
    await bot.press(OWNER, "menu_welcome", **PICTURE)
    assert bot.session.sent("EditMessageMedia")[-1].media.media.path.endswith("welcome.mp4")
    # Инструкцию закрыли, поэтому после подключения сообщение остаётся в чате.
    await bot.connect(OWNER)
    assert not bot.session.sent("DeleteMessage", "SendAnimation")


async def test_connect_window_is_deleted_after_connection(bot):
    await bot.press(OWNER, "menu_connect", **PICTURE)
    await bot.press(OWNER, "menu_connect", **PICTURE)
    assert not bot.session.sent("DeleteMessage")
    await bot.connect(OWNER)
    assert [c.message_id for c in bot.session.sent("DeleteMessage")] == [7]
    notice = bot.session.sent()[-1]
    assert notice.text == f"{ui.CONNECTED} <b>Бот подключён</b>"
    assert notice.reply_markup.inline_keyboard[0][0].callback_data == "menu_home"
    # Права или чаты поменяли: новое уведомление сменяет прошлое, а не копится.
    await bot.connect(OWNER)
    await bot.connect(OWNER)
    assert len(bot.session.sent("DeleteMessage")) == 3 and len(bot.session.sent()) == 3


async def test_connect_tells_missing_rights(bot):
    async def connect(**rights):
        await bot.connect(OWNER, **rights)
        notice = bot.session.sent()[-1]
        return notice.text, [b.url or b.callback_data for row in notice.reply_markup.inline_keyboard for b in row]

    both = ["tg://settings/edit", "menu_home"]
    text, buttons = await connect(can_read_messages=True)
    assert "не хватает разрешений" in text and "❶ <b>Ответы на сообщения</b>" in text and "❷ <b>Удаление входящих</b>" in text and buttons == both
    text, buttons = await connect(can_reply=True)
    assert "❶ <b>Удаление входящих</b>" in text and "Ответы" not in text and "❷" not in text and buttons == both
    # «Удаление исходящих» касается только сообщений самого бота: точку владельца с ним не убрать.
    text, _ = await connect(can_reply=True, can_delete_sent_messages=True)
    assert "❶ <b>Удаление входящих</b>" in text
    text, _ = await connect(can_delete_all_messages=True)
    assert "❶ <b>Ответы на сообщения</b>" in text and "Удаление" not in text
    # Права включили: Telegram присылает подключение ещё раз, и бот больше не жалуется.
    assert await connect() == (f"{ui.CONNECTED} <b>Бот подключён</b>", ["menu_home"])


async def test_missing_rights_notice_is_deleted(bot):
    deleted = lambda: [c.message_id for c in bot.session.sent("DeleteMessage")]
    window = lambda: main.SystemStateDB.get_value(f"connect_window_{OWNER}")

    await bot.connect(OWNER, can_read_messages=True)
    first = int(await window())
    # Включили только одно право: старое предупреждение сменяется новым, а не копится.
    await bot.connect(OWNER, can_reply=True)
    second = int(await window())
    assert deleted() == [first] and second != first
    await bot.connect(OWNER)
    third = int(await window())
    assert deleted() == [first, second]
    assert bot.session.sent()[-1].text == f"{ui.CONNECTED} <b>Бот подключён</b>"

    # Из предупреждения ушли в меню: это сообщение теперь меню, удалять его нельзя.
    await main.SystemStateDB.set_value(f"connect_window_{OWNER}", "7")
    await bot.press(OWNER, "menu_home")
    await bot.connect(OWNER)
    assert deleted() == [first, second] and third


async def test_disconnect_notice(bot):
    gone = {"id": f"conn{OWNER}", "user": bot.user(OWNER), "user_chat_id": OWNER, "date": 1, "is_enabled": False}
    await bot.connect(OWNER, can_reply=True)
    await bot.feed(business_connection=gone)
    # Предупреждение о правах отключённому боту тоже ни к чему.
    assert len(bot.session.sent("DeleteMessage")) == 1
    assert bot.session.sent()[-1].text.startswith('<tg-emoji emoji-id="6042029429301973188">⚪️</tg-emoji> <b>Бот отключён')
    # Кастомный эмодзи не приняли: сообщение приходит с обычным.
    bot.session.fail["SendMessage"] = [TelegramBadRequest(method=None, message="DOCUMENT_INVALID")]
    await bot.feed(business_connection=gone)
    assert bot.session.sent()[-1].text.startswith("⚪️ <b>Бот отключён")


async def test_rights_enabled_one_after_another(bot):
    await asyncio.gather(bot.connect(OWNER, can_reply=True), bot.connect(OWNER))
    first, last = bot.session.sent()
    assert "не хватает" in first.text and "не хватает" not in last.text
    assert len(bot.session.sent("DeleteMessage")) == 1


async def test_connect_button_only_until_connected(bot):
    async def first_button():
        await bot.direct(OWNER, text="/help")
        return bot.session.sent("SendAnimation")[-1].reply_markup.inline_keyboard[0][0].text

    assert await first_button() == "Подключить"
    await bot.connect(OWNER)
    assert await first_button() == "Подключён"
    assert bot.session.sent("SendAnimation")[-1].reply_markup.inline_keyboard[0][0].icon_custom_emoji_id == ui.CHECK_EMOJI
    assert bot.session.sent("SendAnimation")[-1].reply_markup.inline_keyboard[0][0].style == "success"
    await bot.press(OWNER, "status")
    assert bot.session.sent("AnswerCallbackQuery")[-1].text == "Бот подключён и работает"
    await bot.feed(business_connection={
        "id": f"conn{OWNER}", "user": bot.user(OWNER), "user_chat_id": OWNER, "date": 1, "is_enabled": False})
    await bot.press(OWNER, "status")
    assert "отключён" in bot.session.sent("AnswerCallbackQuery")[-1].text
    assert await first_button() == "Подключить"


async def test_connection_to_previous_bot_does_not_count(bot):
    await main.ConnectionsDB.add_or_update("old", OWNER)
    main.ConnectionsDB._cache.clear()
    error = TelegramBadRequest(method=GetMe(), message="Bad Request: BUSINESS_CONNECTION_INVALID")
    bot.session.fail["GetBusinessConnection"] = [error]
    assert not await main.ConnectionsDB.is_connected(OWNER, bot.bot)
    assert await main.ConnectionsDB.is_connected(OWNER, bot.bot)  # Telegram не ответил
    bot.session.rights = {}
    assert await main.ConnectionsDB.is_connected(OWNER, bot.bot)
    assert "old" in main.ConnectionsDB._cache


async def test_start_media_is_replaced_by_gif_and_uploaded_once(bot, monkeypatch, tmp_path):
    monkeypatch.setattr(main, "ASSETS_DIR", str(tmp_path))
    monkeypatch.setattr(main, "_pictures", {})
    (tmp_path / "start.png").write_bytes(b"png")
    (tmp_path / "start.gif").write_bytes(b"gif")
    for _ in range(2):
        await bot.direct(OWNER, text="/start")
    first, second = bot.session.sent("SendAnimation")
    assert first.animation.path.endswith("start.gif") and second.animation == "uploaded"
    os.utime(tmp_path / "start.gif", (1, 1))
    await bot.direct(OWNER, text="/start")
    assert bot.session.sent("SendAnimation")[-1].animation.path.endswith("start.gif")


async def test_menu_changes_inside_one_message(bot, monkeypatch, tmp_path):
    """У раздела со своей GIF меняется и она, остальные показывают стартовую. Сообщение остаётся тем же."""
    monkeypatch.setattr(main, "ASSETS_DIR", str(tmp_path))
    monkeypatch.setattr(main, "_pictures", {})
    for name in ("start.gif", "settings.gif", "privacy.mp4", "connect.png"):
        (tmp_path / name).write_bytes(b"x")
    for name, title, file in (
        ("home", "ЧТО УМЕЕТ", "start.gif"), ("settings", "Настройки", "settings.gif"), ("ai", "ИИ В ЧАТЕ", "start.gif"),
        ("security", "ПРИВАТНОСТЬ", "privacy.mp4"), ("mirror", "Render", "privacy.mp4"), ("connect", "КАК ПОДКЛЮЧИТЬ", "connect.png"),
    ):
        main._pictures.clear()
        await bot.press(OWNER, f"menu_{name}", **PICTURE)
        edit = bot.session.sent("EditMessageMedia")[-1]
        assert edit.message_id == 7 and title in edit.media.caption and edit.media.media.path.endswith(file)
        assert edit.media.type == ("photo" if file.endswith(".png") else "animation")
    # Переключатели меняют только подпись, GIF продолжает играть.
    changed = len(bot.session.sent("EditMessageMedia"))
    await bot.press(OWNER, "toggle_notify_startup", **PICTURE)
    assert "Настройки" in bot.session.sent("EditMessageCaption")[-1].caption
    # Нужная GIF уже в сообщении: её тоже не трогаем.
    main._pictures[(str(tmp_path / "start.gif"), os.path.getmtime(tmp_path / "start.gif"))] = main.types.PhotoSize(
        file_id="p", file_unique_id="p", width=16, height=9)
    await bot.press(OWNER, "menu_home", **PICTURE)
    assert "ЧТО УМЕЕТ" in bot.session.sent("EditMessageCaption")[-1].caption
    assert len(bot.session.sent("EditMessageMedia")) == changed
    # Текстовое сообщение, например «Бот подключён», превращается в главное меню.
    await bot.press(OWNER, "menu_home")
    assert bot.session.sent("EditMessageMedia")[-1].media.media == "p"
    assert not bot.session.sent("DeleteMessage", "SendMessage", "SendPhoto", "SendAnimation")


async def test_menu_double_tap_and_lost_message(bot):
    error = lambda text: [TelegramBadRequest(method=None, message=text)]
    bot.session.fail["EditMessageMedia"] = error("message is not modified")
    await bot.press(OWNER, "menu_home", **PICTURE)
    assert not bot.session.sent("SendAnimation", "SendPhoto", "EditMessageMedia")
    # Второй раз бот пробует без кастомных эмодзи и только потом присылает новое сообщение.
    bot.session.fail["EditMessageMedia"] = error("message to edit not found") * 2
    await bot.press(OWNER, "menu_security", **PICTURE)
    assert "ПРИВАТНОСТЬ" in bot.session.sent("SendPhoto")[-1].caption
    await bot.press(OWNER, "menu_home", date=0)
    assert "ЧТО УМЕЕТ" in bot.session.sent("SendAnimation")[-1].caption
    # Имя раздела приходит от приложения пользователя. Чужие файлы по нему не открываются.
    assert main.picture_path("../downloads/secret").endswith("start.mp4")


async def test_titles_beside_spy_fit_phone(bot):
    """Длинный заголовок переносится на новую строку и разрывает шпиона."""
    titles = []
    for name in ("home", *main.PICTURES):
        for line in (await main.get_screen(name, OWNER, bot.bot))[0].split("\n"):
            if ui.START_GAP in line:
                titles.append(re.sub(r"<[^>]+>", "", line.split(ui.START_GAP)[1]))
    assert {"ВИДЕО", "И ГОЛОСОВЫЕ", "ПЕРЕПИСКА", "ОТПРАВИТЬ", "ПРИВАТНОСТЬ"} <= set(titles)
    assert [title for title in titles if len(title) > 13] == []


async def test_start_spy_is_three_rows_of_three():
    text = ui.home_screen(True)[0]
    lines = text.split("\n")
    assert [line.count("<tg-emoji") for line in lines[:4]] == [3, 3, 3, 0]
    assert lines[0].endswith("</tg-emoji>")
    assert lines[1].endswith(f"</tg-emoji>{ui.START_GAP}<b>ЧТО УМЕЕТ</b>")
    assert lines[2].endswith(f"</tg-emoji>{ui.START_GAP}<b>@logispy_bot</b>")
    assert len({emoji_id for row in ui.START_EMOJI for emoji_id in row}) == 9
    plain = ui.without_custom_emoji(text)
    assert plain.startswith("<blockquote expandable><b>ЧТО УМЕЕТ</b>\n<b>@logispy_bot</b>\n\n") and "tg-emoji" not in plain


async def test_broadcast_only_from_admin_and_respects_setting(bot):
    for uid in (OWNER, OTHER, 3):
        await main.UserSettingsDB.get_settings(uid)
    await main.UserSettingsDB.toggle(3, "notify_updates")
    await bot.direct(OTHER, text="/broadcast взлом")
    assert not [c for c in bot.session.sent() if "взлом" in c.text]
    await bot.direct(OWNER, text="/broadcast привет")
    assert {c.chat_id for c in bot.session.sent() if c.text == "привет"} == {OWNER, OTHER}


# --- База ---

async def test_upgrade_from_previous_version(bot):
    def old_schema(c):
        for table in ("messages", "user_settings"):
            c.execute(f"DROP TABLE {table}")
        key = "SERIAL PRIMARY KEY" if main.DATABASE_URL else "INTEGER PRIMARY KEY"
        c.execute(f"CREATE TABLE messages (id {key}, user_id BIGINT, message_id BIGINT, message_text TEXT, "
                  "timestamp TEXT, media_type TEXT DEFAULT 'text', file_id TEXT, forward_info TEXT)")
        c.execute(main.q("INSERT INTO messages (user_id, message_id, message_text, timestamp, forward_info) VALUES (?, ?, ?, ?, ?)"),
                  [FRIEND, 1, main.encrypt_text("из старой версии"), datetime.now(timezone.utc).isoformat(),
                   json.dumps({"sender_name": "Автор", "sender_id": 5}, ensure_ascii=False)])
        c.execute("DROP TABLE chats")
        c.execute("CREATE TABLE chats (owner_id BIGINT, chat_id BIGINT, profile TEXT, PRIMARY KEY (owner_id, chat_id))")
        c.execute(main.q("INSERT INTO chats VALUES (?, ?, ?)"), [OWNER, 7, main.encrypt_text('{"name": "Давний"}')])
        c.execute("CREATE TABLE user_settings (user_id BIGINT PRIMARY KEY, notify_updates INTEGER DEFAULT 1, "
                  "notify_startup INTEGER DEFAULT 1)")
        c.execute("INSERT INTO user_settings VALUES (1, 0, 1)")
    await main.run_db(old_schema)
    await main.init_db()
    await main.init_db()  # повторный запуск ничего не ломает
    assert (await main.UserSettingsDB.get_settings(OWNER)) == {
        "delete_reply": 1, "auto_transcribe": 0, "auto_video": 0, "notify_startup": 1, "notify_updates": 0}
    # Автор пересланного сообщения раньше лежал без шифра.
    [row] = await rows()
    assert "Автор" not in row["forward_info"] and "Автор" in main.decrypt_text(row["forward_info"])
    assert await main.ChatsDB.get_profiles(OWNER) == {7: {"name": "Давний"}}
    await bot.connect(OWNER)
    await bot.remove(OWNER, FRIEND, [1])
    assert "из старой версии" in bot.session.sent()[-1].text and "Автор" in bot.session.sent()[-1].text and await rows() == []


async def test_cleanup_removes_only_old(bot):
    await bot.connect(OWNER)
    now = int(datetime.now(timezone.utc).timestamp())
    await bot.receive(OWNER, FRIEND, 1, date=now - 86400 * 40, **PHOTO)
    await bot.receive(OWNER, FRIEND, 2, text="новое")
    await main.MessageStore.delete_old_messages((datetime.now(timezone.utc) - timedelta(days=30)).isoformat())
    assert [r["message_id"] for r in await rows()] == [2] and os.listdir(main.DOWNLOADS_DIR) == []
    # Имена собеседников стираются через те же 30 дней после последнего сообщения.
    await main.run_db(lambda c: c.execute(main.q("INSERT INTO chats VALUES (?, ?, ?, ?)"), [OWNER, 7, "x", "2020-01-01T00:00:00+00:00"]))
    await main.MessageStore.delete_old_messages((datetime.now(timezone.utc) - timedelta(days=30)).isoformat())
    assert [r["chat_id"] for r in await rows("SELECT * FROM chats")] == [FRIEND]


async def test_forget_everything(bot):
    """После отключения переписку можно стереть сразу. Чужую это не трогает."""
    gone = {"id": f"conn{OWNER}", "user": bot.user(OWNER), "user_chat_id": OWNER, "date": 1, "is_enabled": False}
    for owner in (OWNER, OTHER):
        await bot.connect(owner)
        await bot.receive(owner, FRIEND, 1, text="привет")
    await bot.receive(OWNER, FRIEND, 2, **PHOTO)
    await bot.feed(business_connection=gone)
    notice = bot.session.sent()[-1]
    assert "сотрётся сама через 30 дней" in notice.text and notice.reply_markup.inline_keyboard[0][0].callback_data == "forget_ask"
    await bot.press(OWNER, "forget_ask")
    question = bot.session.sent("EditMessageText")[-1]
    assert [b.callback_data for b in question.reply_markup.inline_keyboard[0]] == ["forget_yes", "forget_no"]
    await bot.press(OWNER, "forget_no")
    assert "Бот отключён" in bot.session.sent("EditMessageText")[-1].text and len(await rows()) == 3
    await bot.press(OWNER, "forget_yes")
    assert "Переписка стёрта" in bot.session.sent("EditMessageText")[-1].text
    assert [r["owner_id"] for r in await rows()] == [OTHER] and os.listdir(main.DOWNLOADS_DIR) == []
    assert [r["owner_id"] for r in await rows("SELECT * FROM chats")] == [OTHER]


@pytest.mark.skipif(not main.DATABASE_URL, reason="только PostgreSQL")
async def test_recovers_from_dropped_connections(bot):
    await asyncio.gather(*(main.run_db(lambda c: c.execute("SELECT pg_sleep(0.1)")) for _ in range(6)))
    import psycopg2
    admin = psycopg2.connect(main.DATABASE_URL)
    admin.autocommit = True
    admin.cursor().execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE pid <> pg_backend_pid() AND datname = current_database()")
    admin.close()
    assert await rows() == []


# --- Расшифровка и видео ---

@pytest.fixture
def speech(monkeypatch):
    async def fake(path, name):
        assert os.path.getsize(path) > 0
        return "привет, это голосовое"
    monkeypatch.setattr(main.transcriber, "api_key", "k")
    monkeypatch.setattr(main.transcriber, "transcribe", fake)


async def test_transcribes_forwarded_voice(bot, speech):
    await bot.direct(OWNER, **VOICE)
    assert "привет, это голосовое" in bot.session.sent("EditMessageText")[-1].text


async def test_transcription_not_configured(bot, monkeypatch):
    monkeypatch.setattr(type(main.transcriber), "mode", None)
    await bot.direct(OWNER, **VOICE)
    assert "не настроена" in bot.session.sent("EditMessageText")[-1].text


async def test_auto_transcription(bot, speech):
    await bot.connect(OWNER)
    await bot.receive(OWNER, FRIEND, 1, **VOICE)
    assert not [c for c in bot.session.sent() if "голосовое</b>" in c.text or "привет" in c.text]
    await main.UserSettingsDB.toggle(OWNER, "auto_transcribe")
    await bot.receive(OWNER, FRIEND, 2, **VOICE)
    notice = bot.session.sent()[-1].text
    assert "привет, это голосовое" in notice and notice.startswith(f"{ui.VOICE} <b>Расшифровано голосовое</b>\n{ui.PERSON} ")
    assert f"<code>{FRIEND}</code>\n{ui.TIME} <b>" in notice
    assert [main.decrypt_text(row["transcript"]) for row in await rows()] == [None, "привет, это голосовое"]
    await bot.remove(OWNER, FRIEND, [1, 2])
    plain, transcribed = bot.session.sent("SendVoice")
    assert plain.reply_markup.inline_keyboard[0][0].icon_custom_emoji_id == ui.VOICE_EMOJI
    assert not transcribed.reply_markup and "привет" in transcribed.caption

    # Без Premium Telegram отклоняет и иконку на кнопке, а голосовое всё равно должно дойти.
    await main.UserSettingsDB.toggle(OWNER, "auto_transcribe")
    await bot.receive(OWNER, FRIEND, 3, **VOICE)
    bot.session.fail["SendVoice"] = [TelegramBadRequest(method=None, message="DOCUMENT_INVALID") for _ in range(2)]
    await bot.remove(OWNER, FRIEND, [3])
    voice = bot.session.sent("SendVoice")[-1]
    assert "tg-emoji" not in voice.caption and voice.reply_markup.inline_keyboard[0][0].icon_custom_emoji_id is None


async def test_transcribe_button(bot, speech):
    await bot.press(OWNER, "transcribe", **VOICE)
    assert "привет" in bot.session.sent("EditMessageText")[-1].text


@pytest.mark.parametrize("name, sent_name", [("voice.oga", "audio.ogg"), ("song.mp3", "audio.mp3")])
async def test_transcription_api_request(tmp_path, name, sent_name):
    from aiohttp import web
    from transcriber import Transcriber, TranscriptionError
    seen = {}

    async def handler(request):
        if request.headers["Authorization"] != "Bearer good":
            return web.Response(status=401)
        form = await request.post()
        seen.update(name=form["file"].filename, model=form["model"], data=form["file"].file.read())
        return web.json_response({"text": " готово "})

    app = web.Application()
    app.router.add_post("/v1/audio/transcriptions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    url = f"http://127.0.0.1:{runner.addresses[0][1]}/v1"
    source = tmp_path / "f"
    source.write_bytes(b"sound")
    try:
        assert await Transcriber("good", url).transcribe(str(source), name) == "готово"
        assert seen == {"name": sent_name, "model": "whisper-large-v3-turbo", "data": b"sound"}
        with pytest.raises(TranscriptionError, match="ключ"):
            await Transcriber("bad", url).transcribe(str(source), name)
    finally:
        await runner.cleanup()


async def test_video_link(bot, monkeypatch):
    async def fake(url, folder):
        assert url == "https://youtu.be/abc"
        path = os.path.join(folder, "video.mp4")
        open(path, "wb").write(b"1")
        return downloader.Video(path, "Кот & <пёс>", 5, 640, 360)
    monkeypatch.setattr(downloader, "download", fake)
    text = "😀 смотри youtu.be/abc"
    await bot.direct(OWNER, text=text, entities=[{"type": "url", "offset": 10, "length": 12}])
    [video] = bot.session.sent("SendVideo")
    assert "Кот &amp; &lt;пёс&gt;" in video.caption and not main.video_users


async def test_video_from_chat_link(bot, monkeypatch):
    asked = []

    async def fake(url, folder):
        asked.append(url)
        if "article" in url:
            raise downloader.DownloadError("По этой ссылке нет видео.")
        path = os.path.join(folder, "video.mp4")
        open(path, "wb").write(b"1")
        return downloader.Video(path, "Кот & <пёс> " + "а" * 2000, 5, 640, 360)
    monkeypatch.setattr(downloader, "download", fake)

    async def link(number, address, **options):
        await bot.receive(OWNER, FRIEND, number, text=address, date=1767034800, entities=[
            {"type": "url", "offset": 0, "length": len(address)}], **options)

    await bot.connect(OWNER)
    bot.session.calls.clear()
    await link(1, "https://youtu.be/off")
    assert not asked  # по умолчанию выключено
    await main.UserSettingsDB.toggle(OWNER, "auto_video")
    # Свои сообщения бот теперь тоже разбирает, но ссылки из них не качает.
    await main.AIChatDB.set_enabled(OWNER, True)
    await main.AIChatDB.set_reading(OWNER, True)
    await link(2, "https://youtu.be/mine", outgoing=True)
    await bot.receive(OWNER, FRIEND, 3, text="без ссылки")
    assert not asked
    # Не видео: бот молчит.
    await link(4, "https://site.com/article")
    assert asked == ["https://site.com/article"] and bot.session.calls == []
    await link(5, "youtu.be/cat")
    [video] = bot.session.calls
    assert (video.chat_id, video.duration, video.business_connection_id) == (OWNER, 5, None)
    assert video.caption.startswith(f"{ui.VIDEO} <b>Видео по ссылке</b>\n{ui.PERSON} <b>User{FRIEND} · @user{FRIEND}</b>")
    assert f"\n{ui.TIME} <b>29.12.25 22:00</b>\n\n<blockquote" in video.caption and "Кот &amp; &lt;пёс&gt;" in video.caption
    # Без Premium видео всё равно доходит.
    bot.session.fail["SendVideo"] = [TelegramBadRequest(method=None, message="DOCUMENT_INVALID")]
    await link(6, "https://youtu.be/cat")
    assert "tg-emoji" not in bot.session.sent("SendVideo")[-1].caption


async def test_media_toggles_stay_in_their_tab(bot, speech):
    async def press(data):
        await bot.press(OWNER, data, **PICTURE)
        screen = bot.session.sent("EditMessageMedia", "EditMessageCaption")[-1]
        text = getattr(screen, "caption", None) or screen.media.caption
        return text, {b.callback_data: b.icon_custom_emoji_id for row in screen.reply_markup.inline_keyboard for b in row}

    text, buttons = await press("menu_media")
    assert "И ГОЛОСОВЫЕ" in text and "❸" in text
    assert buttons == {"toggle_auto_video": ui.CROSS_EMOJI, "toggle_auto_transcribe": ui.CROSS_EMOJI, "menu_home": None}
    # После нажатия человек остаётся в той же вкладке.
    text, buttons = await press("toggle_auto_video")
    assert "И ГОЛОСОВЫЕ" in text and buttons["toggle_auto_video"] == ui.CHECK_EMOJI
    text, buttons = await press("menu_settings")
    assert list(buttons) == ["toggle_delete_reply", "toggle_notify_startup", "toggle_notify_updates", "menu_home"]
    text, _ = await press("toggle_delete_reply")
    assert "Настройки" in text
    assert "❸" not in ui.media_screen({}, False)[0] and "кружок" not in ui.media_screen({}, False)[0]


@pytest.fixture
def tinyasr(tmp_path, monkeypatch):
    """Вместо программы расшифровки подставляет скрипт и возвращает функцию, которая прогоняет через него файл."""
    if not shutil.which("ffmpeg"):
        pytest.skip("нужен ffmpeg")
    import transcriber
    program, sound = tmp_path / "speech", tmp_path / "voice"
    monkeypatch.setattr(transcriber, "SPEECH_PROGRAM", str(program))
    with wave.open(str(sound), "wb") as file:
        file.setparams((2, 2, 48000, 0, "NONE", ""))
        file.writeframes(bytes(48000 * 4))

    async def run(script, content=None):
        program.write_text(f"#!/bin/sh\n{script}\n")
        program.chmod(0o755)
        if content is not None:
            sound.write_bytes(content)
        assert transcriber.Transcriber().mode == "tinyasr" and transcriber.Transcriber("key").mode == "api"
        return await asyncio.wait_for(transcriber.Transcriber().transcribe(str(sound), "voice.oga"), 10)
    return run


async def test_tinyasr_gets_sound_and_models(tinyasr):
    # Секунда звука: 16 000 отсчётов по 4 байта, хотя в файле стерео 48 кГц.
    assert (await tinyasr('echo "$(basename $1) $(wc -c | tr -d " ")"')) == "models 64000"


@pytest.mark.parametrize("script, content, reason", [
    ("cat > /dev/null", None, "Речь не распознана"),
    ("cat > /dev/null; exit 101", None, "Не получилось расшифровать"),
    ("exit 101", None, "Не получилось расшифровать"),
    ("cat > /dev/null", b"not a sound", "нет звука"),
])
async def test_tinyasr_problems_are_explained(tinyasr, script, content, reason):
    from transcriber import TranscriptionError
    with pytest.raises(TranscriptionError, match=reason):
        await tinyasr(script, content)


async def test_tinyasr_does_not_hang_forever(tinyasr, tmp_path, monkeypatch):
    import transcriber
    monkeypatch.setattr(transcriber, "SPEECH_SEC", 0.5)
    with pytest.raises(transcriber.TranscriptionError, match="слишком длинная"):
        await tinyasr(f"echo $$ > {tmp_path}/pid; exec sleep 60")
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "pid").read_text()), 0)


async def test_video_error_is_explained(bot, monkeypatch):
    async def fake(url, folder):
        raise downloader.DownloadError("С этого сайта я скачивать не умею.")
    monkeypatch.setattr(downloader, "download", fake)
    await bot.direct(OWNER, text="http://a.b/c", entities=[{"type": "url", "offset": 0, "length": 12}])
    assert "не умею" in bot.session.sent("EditMessageText")[-1].text and not main.video_users


@pytest.mark.parametrize("url", ["http://127.0.0.1:1/x.mp4", "http://169.254.169.254/latest", "file:///etc/passwd"])
async def test_downloader_refuses_arbitrary_addresses(tmp_path, url):
    with pytest.raises(downloader.DownloadError, match="не умею"):
        await downloader.download(url, str(tmp_path))


async def test_split_text_keeps_everything():
    for text in ("слово " * 3000, "😀" * 5000, "a" * 9000, ""):
        chunks = ui.split_text(text)
        assert "".join(chunks) == text and all(ui.utf16_len(c) <= ui.QUOTE_LIMIT for c in chunks)


# --- Обычные эмодзи ---

# Кастомными быть не могут: названия старых кнопок и метка ответов ИИ.
PLAIN_EMOJI_NEEDED = {*main.LEGACY_BUTTONS, main.AI_MARK}


async def test_no_new_plain_emoji():
    """Показывает место, где в текст бота попал обычный эмодзи вместо ui._custom_emoji."""
    emoji = re.compile("[\U0001F000-\U0001FAFF\u203C\u2049\u2139\u231A-\u23FF\u25AA-\u25FE\u2600-\u2712\u2716-\u2767\u2795-\u27BF\u2B00-\u2BFF]")
    found = []
    for name in ("ui.py", "main.py", "ai.py", "downloader.py", "transcriber.py"):
        tree = ast.parse(open(os.path.join(os.path.dirname(main.__file__), name), encoding="utf-8").read())
        skip = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "_custom_emoji":
                skip |= {id(child) for child in ast.walk(node)}
            elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
                skip.add(id(node.value))  # описание функции
        found += [
            f"{name}:{node.lineno} {node.value[:60]!r}" for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip
            and emoji.search(node.value) and node.value not in PLAIN_EMOJI_NEEDED
        ]
    assert found == []
