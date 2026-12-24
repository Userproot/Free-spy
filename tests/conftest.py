"""Тесты гоняют настоящий диспетчер, а вместо Telegram подставлена фальшивая сессия.

База — SQLite во временной папке. Чтобы проверить PostgreSQL, задайте TEST_DATABASE_URL
с адресом пустой базы: таблицы в ней будут пересозданы.
"""
import os
import sys
import tempfile
from datetime import datetime, timezone
from html.parser import HTMLParser

from cryptography.fernet import Fernet

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.update(
    BOT_TOKEN="42:TEST", USER_ID="1", ENCRYPTION_KEY=Fernet.generate_key().decode(),
    DATABASE_URL=os.environ.get("TEST_DATABASE_URL", ""), PRIVATE_MODE="0",
    TRANSCRIBE_API_KEY="", RACE_CONDITION_RETRY_ATTEMPTS="2", RACE_CONDITION_RETRY_DELAY="0.01",
    TIMEZONE_NAME="Europe/Moscow",
)

import pytest
import pytest_asyncio
from aiogram import Bot, types
from aiogram.client.session.base import BaseSession
from aiogram.methods import GetBusinessConnection, GetFile, GetMe

import main
import ui

# Тесты пересоздают таблицы. Настоящую базу из config.ini они трогать не должны.
main.DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
main.DB_PATH = os.path.join(tempfile.mkdtemp(), "messages.db")
main.transcriber.api_key = ""

ALLOWED_TAGS = {"b", "i", "s", "u", "code", "blockquote"}


class TagChecker(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []

    def handle_starttag(self, tag, attrs):
        assert tag in ALLOWED_TAGS, f"Telegram не знает тег <{tag}>"
        assert not (tag == "blockquote" and "blockquote" in self.stack), "вложенные цитаты запрещены"
        self.stack.append(tag)

    def handle_endtag(self, tag):
        assert self.stack and self.stack.pop() == tag, f"тег </{tag}> закрыт не по порядку"


def check_html(text: str, limit: int):
    checker = TagChecker()
    checker.feed(text)
    checker.close()
    assert not checker.stack, f"незакрытые теги {checker.stack}"
    assert 0 < ui.visible_len(text) <= limit


class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls, self.fail, self.files = [], {}, b"media-bytes"

    async def make_request(self, bot, method, timeout=None):
        name = type(method).__name__
        if self.fail.get(name):
            raise self.fail[name].pop(0)
        self.calls.append(method)
        for field, limit in (("text", ui.MESSAGE_LIMIT), ("caption", ui.CAPTION_LIMIT)):
            value = getattr(method, field, None)
            if value and getattr(method, "parse_mode", None) == "html":
                check_html(value, limit)
        if isinstance(method, GetMe):
            return types.User(id=42, is_bot=True, first_name="Spy", username="spy_bot")
        if isinstance(method, GetFile):
            return types.File(file_id=method.file_id, file_unique_id="u", file_path="x")
        if isinstance(method, GetBusinessConnection):
            raise RuntimeError("connection not found")
        if name.startswith("Send") or name.startswith("EditMessage"):
            chat_id = getattr(method, "chat_id", None) or 1
            return types.Message(
                message_id=len(self.calls) + 1000, date=datetime.now(timezone.utc),
                chat=types.Chat(id=chat_id, type="private"), text="x",
            ).as_(bot)
        return True

    async def stream_content(self, *args, **kwargs):
        yield self.files

    async def close(self):
        pass

    def sent(self, *names):
        return [c for c in self.calls if type(c).__name__ in (names or ("SendMessage",))]


class Harness:
    """Короткая запись действий: кто, что и кому написал."""

    def __init__(self):
        self.session = FakeSession()
        self.bot = Bot("42:TEST", session=self.session)
        self.update_id = 0

    async def feed(self, **payload):
        self.update_id += 1
        await self.dp.feed_update(self.bot, types.Update.model_validate(
            {"update_id": self.update_id, **payload}, context={"bot": self.bot}))

    async def settle(self):
        while main.background_tasks:
            await __import__("asyncio").gather(*main.background_tasks)

    @staticmethod
    def user(uid, name=None):
        return {"id": uid, "is_bot": False, "first_name": name or f"User{uid}", "username": f"user{uid}"}

    async def connect(self, owner):
        await self.feed(business_connection={
            "id": f"conn{owner}", "user": self.user(owner), "user_chat_id": owner, "date": 1, "is_enabled": True})

    def business(self, owner, chat, message_id, outgoing=False, name=None, date=None, **content):
        return {
            "message_id": message_id, "date": date or int(datetime.now(timezone.utc).timestamp()),
            "chat": {"type": "private", **{k: v for k, v in self.user(chat, name).items() if k != "is_bot"}},
            "from": self.user(owner if outgoing else chat, name),
            "business_connection_id": f"conn{owner}", **content}

    async def receive(self, *args, **kwargs):
        await self.feed(business_message=self.business(*args, **kwargs))
        await self.settle()

    async def edit(self, *args, **kwargs):
        await self.feed(edited_business_message={**self.business(*args, **kwargs), "edit_date": 2})
        await self.settle()

    async def remove(self, owner, chat, ids):
        await self.feed(deleted_business_messages={
            "business_connection_id": f"conn{owner}", "message_ids": ids,
            "chat": {"id": chat, "type": "private", "first_name": f"User{chat}", "username": f"user{chat}"}})

    async def direct(self, uid, **content):
        await self.feed(message={
            "message_id": self.update_id + 500, "date": 1, "chat": {"id": uid, "type": "private", "first_name": "x"},
            "from": self.user(uid), **content})

    async def press(self, uid, data, **message):
        await self.feed(callback_query={
            "id": "1", "from": self.user(uid), "chat_instance": "1", "data": data,
            "message": {"message_id": 7, "date": 1, "chat": {"id": uid, "type": "private", "first_name": "x"},
                        **(message or {"text": "menu"})}})


@pytest_asyncio.fixture
async def bot(monkeypatch):
    if main.DATABASE_URL and not main.db_pool:
        main.db_pool = main.ThreadedConnectionPool(1, main.DB_POOL_SIZE, dsn=main.DATABASE_URL)
    monkeypatch.setattr(main, "_db_slots", __import__("asyncio").Semaphore(main.DB_POOL_SIZE))
    monkeypatch.setattr(main, "video_slots", __import__("asyncio").Semaphore(2))
    monkeypatch.setattr(main, "DOWNLOADS_DIR", tempfile.mkdtemp())
    monkeypatch.setattr(main, "IS_BOOTING", False)
    main.ConnectionsDB._cache.clear()
    await main.run_db(lambda c: [
        c.execute(f"DROP TABLE IF EXISTS {t}")
        for t in ("messages", "connections", "system_state", "user_settings", "chats", "ai_access")])
    await main.init_db()
    harness = Harness()
    main.router._parent_router = None
    harness.dp = main.create_dispatcher()
    yield harness
    await harness.settle()
