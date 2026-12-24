import asyncio
import json
import os
from datetime import datetime, timedelta, timezone

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import SendMessage

import downloader
import main
import ui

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
    for i in range(30):
        await bot.receive(OWNER, FRIEND, i + 1, text=f"сообщение {i}")
    bot.session.calls.clear()
    await bot.remove(OWNER, FRIEND, list(range(1, 31)))
    assert len(bot.session.sent()) == 1
    assert all(f"сообщение {i}" in bot.session.sent()[0].text for i in range(30))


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
    bot.session.fail["SendPhoto"] = [TelegramBadRequest(SendMessage(chat_id=1, text=""), "wrong file") for _ in range(2)]
    await bot.remove(OWNER, FRIEND, [1])
    assert "подпись" in bot.session.sent()[0].text


async def test_flood_wait_is_retried(bot):
    await bot.connect(OWNER)
    await bot.receive(OWNER, FRIEND, 1, **PHOTO)
    bot.session.fail["SendPhoto"] = [TelegramRetryAfter(SendMessage(chat_id=1, text=""), "wait", 0)]
    await bot.remove(OWNER, FRIEND, [1])
    assert len(bot.session.sent("SendPhoto")) == 1


async def test_protected_media_saved_by_dot(bot):
    await bot.connect(OWNER)
    original = {**bot.business(OWNER, FRIEND, 5, caption="1 раз", **PHOTO), "has_protected_content": True}
    await bot.receive(OWNER, FRIEND, 6, outgoing=True, text=".", reply_to_message=original)
    [photo] = bot.session.sent("SendPhoto")
    assert photo.chat_id == OWNER and "1 раз" in photo.caption
    assert len(bot.session.sent("DeleteBusinessMessages")) == 1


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
    await main.AIAccess.issue(OWNER)
    await bot.receive(OWNER, FRIEND, 2, outgoing=True, text="после")
    await bot.receive(OWNER, FRIEND, 3, text="ответ")
    bot.session.calls.clear()
    await bot.remove(OWNER, FRIEND, [2, 3])
    assert len(bot.session.sent()) == 1 and "ответ" in bot.session.sent()[0].text
    history = await main.ChatArchive.get_history(OWNER, FRIEND, 10)
    assert [m["text"] for m in history] == ["после", "ответ"] and all("deleted_at" in m for m in history)
    await bot.receive(OWNER, FRIEND, 4, text="живое")
    await main.AIAccess.revoke(OWNER)
    assert [r["message_id"] for r in await rows()] == [4]


async def test_ai_link_works_once_and_can_be_revoked(bot):
    await bot.press(OWNER, "ai_enable")
    text = bot.session.sent("EditMessageText")[-1].text
    token = text.split("/mcp/")[1].split("<")[0]
    assert await main.AIAccess.find_owner(token) == OWNER
    assert token not in json.dumps(await rows("SELECT * FROM ai_access"))
    await bot.press(OWNER, "ai_enable")
    assert await main.AIAccess.find_owner(token) is None
    await bot.press(OWNER, "ai_disable")
    assert await main.AIAccess.get(OWNER) is None


async def test_mcp_with_official_client(bot, monkeypatch):
    from mcp import Client

    await bot.connect(OWNER)
    await bot.connect(OTHER)
    token, other_token = await main.AIAccess.issue(OWNER), await main.AIAccess.issue(OTHER)
    now = int(datetime.now(timezone.utc).timestamp())
    await bot.receive(OWNER, FRIEND, 1, name="Алёна", date=now - 86400 * 3, text="Купи ёлку")
    await bot.receive(OWNER, FRIEND, 2, name="Алёна", outgoing=True, date=now, text="Уже купил")
    await bot.receive(OTHER, 200, 1, text="чужая елку тайна")

    import socket
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    monkeypatch.setattr(main, "PORT", port)
    await main.start_web_server()
    try:
        async def ask(tool, tok=token, **args):
            async with Client(f"http://127.0.0.1:{port}/mcp/{tok}") as client:
                result = await client.call_tool(tool, args)
                assert not result.is_error, result.content
                text = result.content[0].text
                assert "\\u04" not in text  # кириллица не раздувается в \\uXXXX
                return json.loads(text)

        async with Client(f"http://127.0.0.1:{port}/mcp/{token}") as client:
            tools = (await client.list_tools()).tools
            assert {t.name for t in tools} == {"list_chats", "get_messages", "search_messages"}
            assert all(t.annotations.read_only_hint for t in tools)

        [chat] = (await ask("list_chats", query="алена"))["chats"]
        assert chat["chat_id"] == FRIEND and chat["messages"] == 2
        messages = (await ask("get_messages", chat_id=FRIEND))["messages"]
        assert [m["text"] for m in messages] == ["Купи ёлку", "Уже купил"]
        assert messages[1]["from"].startswith("me")
        yesterday = (datetime.now() - timedelta(days=1)).date().isoformat()
        assert len((await ask("get_messages", chat_id=FRIEND, since=yesterday))["messages"]) == 1
        found = await ask("search_messages", query="ЕЛКУ")
        assert [m["text"] for m in found["matches"]] == ["Купи ёлку"] and found["searched_whole_history"]
        assert (await ask("get_messages", tok=other_token, chat_id=FRIEND))["messages"] == []

        import aiohttp
        async with aiohttp.ClientSession() as http:
            for path, status in (("/", 200), ("/mcp", 404), ("/mcp/wrong", 404), ("/mcp/" + token + "/x", 404)):
                async with http.post(f"http://127.0.0.1:{port}{path}") if path != "/" else http.get(
                        f"http://127.0.0.1:{port}/") as response:
                    assert response.status == status, path
            # Старый протокол с initialize, на нём ещё работает часть клиентов.
            async with http.post(
                f"http://127.0.0.1:{port}/mcp/{token}", headers={"Accept": "application/json, text/event-stream"},
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                    "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
            ) as response:
                assert (await response.json())["result"]["protocolVersion"] == "2025-06-18"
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
    assert "Free Spy" in bot.session.sent()[-1].text


# --- Меню ---

async def test_all_screens_render(bot, monkeypatch):
    monkeypatch.setattr(main.transcriber, "api_key", "k")
    await bot.direct(OWNER, text="/start")
    for name in ("home", "connect", "settings", "ai", "security", "mirror"):
        await bot.press(OWNER, f"menu_{name}")
    await bot.press(OWNER, "ai_enable")
    await bot.press(OWNER, "menu_ai")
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
        c.execute(main.q("INSERT INTO messages (user_id, message_id, message_text, timestamp) VALUES (?, ?, ?, ?)"),
                  [FRIEND, 1, main.encrypt_text("из старой версии"), datetime.now(timezone.utc).isoformat()])
        c.execute("CREATE TABLE user_settings (user_id BIGINT PRIMARY KEY, notify_updates INTEGER DEFAULT 1, "
                  "notify_startup INTEGER DEFAULT 1)")
        c.execute("INSERT INTO user_settings VALUES (1, 0, 1)")
    await main.run_db(old_schema)
    await main.init_db()
    await main.init_db()  # повторный запуск ничего не ломает
    assert (await main.UserSettingsDB.get_settings(OWNER)) == {
        "delete_reply": 1, "auto_transcribe": 0, "notify_startup": 1, "notify_updates": 0}
    await bot.connect(OWNER)
    assert await main.ChatArchive.list_chats(OWNER, "", 10) == []
    await bot.remove(OWNER, FRIEND, [1])
    assert "из старой версии" in bot.session.sent()[-1].text and await rows() == []


async def test_cleanup_removes_only_old(bot):
    await bot.connect(OWNER)
    now = int(datetime.now(timezone.utc).timestamp())
    await bot.receive(OWNER, FRIEND, 1, date=now - 86400 * 40, **PHOTO)
    await bot.receive(OWNER, FRIEND, 2, text="новое")
    await main.MessageStore.delete_old_messages((datetime.now(timezone.utc) - timedelta(days=30)).isoformat())
    assert [r["message_id"] for r in await rows()] == [2] and os.listdir(main.DOWNLOADS_DIR) == []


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
    assert "привет, это голосовое" in bot.session.sent()[-1].text
    found = await main.ChatArchive.search(OWNER, "голосовое", None, 10)
    assert [m["message_id"] for m in found["matches"]] == [2]
    await bot.remove(OWNER, FRIEND, [1, 2])
    plain, transcribed = bot.session.sent("SendVoice")
    assert plain.reply_markup and not transcribed.reply_markup and "привет" in transcribed.caption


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
