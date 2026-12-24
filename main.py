import asyncio
import configparser
import contextlib
import gc
import hashlib
import json
import logging
import os
import re
import secrets
import signal
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Any, Awaitable, Callable, Union

import pytz
import uvicorn
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router, types
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from cryptography.fernet import Fernet
from pydantic import BaseModel

import downloader
import ui
from mcp_server import build_app
from transcriber import Transcriber, TranscriptionError

try:
    import psycopg2
    from psycopg2.extras import RealDictCursor
    from psycopg2.pool import ThreadedConnectionPool
    psycopg2_available = True
except ImportError:
    psycopg2_available = False

BOT_VERSION = "2.0.0"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOADS_DIR = os.path.join(BASE_DIR, "downloads")

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, force=True)

# --- Настройки ----------------------------------------------------------

config = configparser.ConfigParser(interpolation=None)
config.read(os.path.join(BASE_DIR, "config.ini"), encoding="utf-8")


def get_option(name: str, default: str = "", config_name: Union[str, None] = None) -> str:
    """Значение из переменной окружения, иначе из config.ini."""
    return (os.environ.get(name) or config.get("settings", config_name or name, fallback="") or default).strip()


# Render генерирует ключ в обычном base64, а Fernet ждёт url-safe вариант.
ENCRYPTION_KEY = get_option("ENCRYPTION_KEY").replace("+", "-").replace("/", "_")
if not ENCRYPTION_KEY:
    raise ValueError("ENCRYPTION_KEY is not configured! Please generate a key with generate_key.py and set it in config.ini or environment variables.")
try:
    cipher_suite = Fernet(ENCRYPTION_KEY.encode())
except Exception as e:
    raise ValueError(f"Invalid ENCRYPTION_KEY format: {e}. The key must be a valid 32-byte url-safe base64-encoded key.")

TOKEN = get_option("BOT_TOKEN", config_name="TOKEN")
if not TOKEN or TOKEN == "YOUR_BOT_TOKEN_HERE":
    raise ValueError("BOT_TOKEN is not configured! Get a token from @BotFather and set it in config.ini or environment variables.")

try:
    USER_ID = int(get_option("USER_ID"))
except ValueError as e:
    raise ValueError("USER_ID is not configured! Please set your numeric Telegram ID in config.ini or environment variables.") from e
if USER_ID <= 0:
    raise ValueError(f"USER_ID must be a positive integer, got {USER_ID}")

# В личном режиме бот обслуживает только USER_ID.
PRIVATE_MODE = get_option("PRIVATE_MODE", "0").lower() in {"1", "true", "yes", "on"}

timezone_local = pytz.timezone(get_option("TIMEZONE_NAME", "Europe/Moscow"))
DATABASE_URL = get_option("DATABASE_URL")
PORT = int(get_option("PORT", "8080"))

DB_PATH = "messages.db"
if os.path.basename(BASE_DIR) == "test":
    DB_PATH = os.path.join(os.path.dirname(BASE_DIR), "messages.db")

_railway_domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN")
PUBLIC_URL = (
    get_option("PUBLIC_URL")
    or os.environ.get("RENDER_EXTERNAL_URL")
    or (f"https://{_railway_domain}" if _railway_domain else "")
    or f"http://localhost:{PORT}"
).rstrip("/")

MEMORY_GC_THRESHOLD_MB = int(os.getenv("MEMORY_GC_THRESHOLD_MB", "150"))
MEMORY_KILL_THRESHOLD_MB = int(os.getenv("MEMORY_KILL_THRESHOLD_MB", "400"))
CLEANUP_DAYS = int(os.getenv("CLEANUP_DAYS", "30"))
SELF_PING_INTERVAL_SEC = int(os.getenv("SELF_PING_INTERVAL_SEC", "300"))
RACE_CONDITION_RETRY_ATTEMPTS = int(os.getenv("RACE_CONDITION_RETRY_ATTEMPTS", "10"))
RACE_CONDITION_RETRY_DELAY = float(os.getenv("RACE_CONDITION_RETRY_DELAY", "0.1"))

BOT_API_DOWNLOAD_LIMIT = 20 * 1024 * 1024
SEARCH_SCAN_LIMIT = 50_000

transcriber = Transcriber(
    api_key=get_option("TRANSCRIBE_API_KEY"),
    api_url=get_option("TRANSCRIBE_API_URL"),
    model=get_option("TRANSCRIBE_MODEL"),
    local_model=get_option("WHISPER_LOCAL_MODEL"),
)

router = Router(name=__name__)
background_tasks: set[asyncio.Task] = set()


def spawn(coro) -> asyncio.Task:
    """Фоновая задача. Ссылку держим сами, иначе сборщик мусора может её оборвать."""
    async def guarded():
        try:
            await coro
        except Exception:
            logger.exception("Background task failed")

    task = asyncio.create_task(guarded())
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)
    return task


# --- Шифрование ---------------------------------------------------------

def encrypt_text(text: Union[str, None]) -> Union[str, None]:
    return cipher_suite.encrypt(text.encode()).decode() if text else None


def decrypt_text(encrypted_text: Union[str, None]) -> Union[str, None]:
    if not encrypted_text:
        return encrypted_text
    try:
        return cipher_suite.decrypt(encrypted_text.encode()).decode()
    except Exception as e:
        logger.error(f"Failed to decrypt message: {type(e).__name__}")
        return "[Зашифрованное сообщение - Ошибка дешифрования]"


# --- База данных --------------------------------------------------------

db_pool = None
DB_POOL_SIZE = 10
_db_slots = asyncio.Semaphore(DB_POOL_SIZE)


@contextmanager
def db_session():
    if DATABASE_URL:
        if not db_pool:
            raise RuntimeError("Database connection pool is not initialized.")
        conn = db_pool.getconn()
        broken = False
        try:
            yield conn.cursor(cursor_factory=RealDictCursor)
            conn.commit()
        except (psycopg2.OperationalError, psycopg2.InterfaceError):
            broken = True
            raise
        except Exception:
            conn.rollback()
            raise
        finally:
            db_pool.putconn(conn, close=broken)
    else:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            yield conn.cursor()
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


async def run_db(func: Callable[[Any], Any]) -> Any:
    """Выполняет func(cursor) в потоке, одной транзакцией."""
    def _sync():
        with db_session() as cursor:
            return func(cursor)

    async with _db_slots:
        if not DATABASE_URL:
            return await asyncio.to_thread(_sync)
        # Облачные базы закрывают простаивающие соединения. Каждая неудача выбрасывает
        # из пула одно мёртвое соединение, поэтому повторяем, пока не дойдём до живого.
        for attempt in range(DB_POOL_SIZE + 1):
            try:
                return await asyncio.to_thread(_sync)
            except (psycopg2.OperationalError, psycopg2.InterfaceError) as e:
                if attempt == DB_POOL_SIZE:
                    raise
                logger.warning(f"Database connection lost, retrying: {type(e).__name__}")
                await asyncio.sleep(0.1 * attempt)


def q(sql: str) -> str:
    """Запросы пишутся с «?», для PostgreSQL он меняется на «%s»."""
    return sql.replace("?", "%s") if DATABASE_URL else sql


def add_missing_columns(cursor, table: str, columns: dict[str, str]):
    # Нельзя полагаться на try/except вокруг ALTER TABLE: в PostgreSQL ошибка
    # обрывает всю транзакцию, и вместе с ней молча пропадает созданная таблица.
    if DATABASE_URL:
        for name, definition in columns.items():
            cursor.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {name} {definition}")
    else:
        cursor.execute(f"PRAGMA table_info({table})")
        existing = {row["name"] for row in cursor.fetchall()}
        for name, definition in columns.items():
            if name not in existing:
                cursor.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


async def init_db():
    def _init(cursor):
        serial = "SERIAL PRIMARY KEY" if DATABASE_URL else "INTEGER PRIMARY KEY"
        cursor.execute(
            f"CREATE TABLE IF NOT EXISTS messages (id {serial}, user_id BIGINT, message_id BIGINT, "
            "message_text TEXT, timestamp TEXT)"
        )
        add_missing_columns(cursor, "messages", {
            "media_type": "TEXT DEFAULT 'text'",
            "file_id": "TEXT",
            "forward_info": "TEXT",
            "owner_id": "BIGINT",  # чья переписка; user_id — собеседник (id чата)
            "outgoing": "INTEGER DEFAULT 0",
            "file_unique_id": "TEXT",
            "file_name": "TEXT",
            "transcript": "TEXT",
            "edited_at": "TEXT",
            "deleted_at": "TEXT",
        })
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages (user_id, message_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_messages_owner ON messages (owner_id, user_id, message_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_messages_time ON messages (timestamp)")
        cursor.execute("CREATE TABLE IF NOT EXISTS connections (connection_id TEXT PRIMARY KEY, user_id BIGINT)")
        cursor.execute("CREATE TABLE IF NOT EXISTS system_state (key TEXT PRIMARY KEY, value TEXT)")
        cursor.execute("CREATE TABLE IF NOT EXISTS user_settings (user_id BIGINT PRIMARY KEY)")
        add_missing_columns(cursor, "user_settings", {
            "notify_updates": "INTEGER DEFAULT 1",
            "notify_startup": "INTEGER DEFAULT 1",
            "delete_reply": "INTEGER DEFAULT 1",
            "auto_transcribe": "INTEGER DEFAULT 0",
        })
        cursor.execute(
            "CREATE TABLE IF NOT EXISTS chats (owner_id BIGINT, chat_id BIGINT, profile TEXT, "
            "PRIMARY KEY (owner_id, chat_id))"
        )
        cursor.execute(
            "CREATE TABLE IF NOT EXISTS ai_access (owner_id BIGINT PRIMARY KEY, token_hash TEXT UNIQUE, last_used TEXT)"
        )
    await run_db(_init)


class MessageRecord(BaseModel):
    user_id: int
    message_id: int
    message_text: Union[str, None] = None
    timestamp: str
    media_type: str = "text"
    file_id: Union[str, None] = None
    file_unique_id: Union[str, None] = None
    file_name: Union[str, None] = None
    forward_info: Union[str, None] = None
    owner_id: Union[int, None] = None
    outgoing: int = 0
    transcript: Union[str, None] = None
    edited_at: Union[str, None] = None
    deleted_at: Union[str, None] = None

    @classmethod
    def from_row(cls, row) -> "MessageRecord":
        data = {k: v for k, v in dict(row).items() if k in cls.model_fields}
        for key in ("message_text", "transcript", "file_name"):
            data[key] = decrypt_text(data.get(key))
        data["media_type"] = data.get("media_type") or "text"
        data["outgoing"] = data.get("outgoing") or 0
        return cls(**data)

    @property
    def local_time(self) -> str:
        return datetime.fromisoformat(self.timestamp).astimezone(timezone_local).strftime("%d.%m.%y %H:%M")


class MessageStore:
    COLUMNS = tuple(MessageRecord.model_fields)
    ENCRYPTED = {"message_text", "transcript", "file_name"}

    @classmethod
    def _values(cls, fields: dict) -> list:
        unknown = set(fields) - set(cls.COLUMNS)
        if unknown:
            raise ValueError(f"Unknown message columns: {unknown}")
        return [encrypt_text(v) if k in cls.ENCRYPTED else v for k, v in fields.items()]

    @classmethod
    async def add(cls, record: MessageRecord):
        fields = record.model_dump()
        values = cls._values(fields)

        def _add(cursor):
            # Telegram может прислать одно обновление повторно после перезапуска.
            cursor.execute(
                q("DELETE FROM messages WHERE owner_id = ? AND user_id = ? AND message_id = ?"),
                [record.owner_id, record.user_id, record.message_id],
            )
            cursor.execute(
                q(f"INSERT INTO messages ({', '.join(fields)}) VALUES ({', '.join('?' * len(fields))})"), values
            )
        await run_db(_add)

    @staticmethod
    async def get_many(owner_id: int, user_id: int, message_ids: list[int]) -> dict[int, MessageRecord]:
        """Записи без владельца остались от старых версий бота, поэтому они запасной вариант."""
        def _get(cursor):
            cursor.execute(
                q("SELECT * FROM messages WHERE user_id = ? AND (owner_id = ? OR owner_id IS NULL) "
                  f"AND message_id IN ({', '.join('?' * len(message_ids))}) ORDER BY owner_id IS NULL DESC"),
                [user_id, owner_id, *message_ids],
            )
            return {row["message_id"]: MessageRecord.from_row(row) for row in cursor.fetchall()}
        return await run_db(_get)

    @classmethod
    async def wait_for(cls, owner_id: int, user_id: int, message_ids: list[int]) -> dict[int, MessageRecord]:
        """Правка или удаление могут обогнать запись самого сообщения, поэтому немного ждём."""
        found = await cls.get_many(owner_id, user_id, message_ids)
        for _ in range(RACE_CONDITION_RETRY_ATTEMPTS):
            if len(found) == len(set(message_ids)):
                break
            await asyncio.sleep(RACE_CONDITION_RETRY_DELAY)
            found = await cls.get_many(owner_id, user_id, message_ids)
        return found

    @classmethod
    async def update(cls, record: MessageRecord, **fields):
        values = cls._values(fields)
        assignments = ", ".join(f"{key} = ?" for key in fields)
        await run_db(lambda cursor: cursor.execute(
            q(f"UPDATE messages SET {assignments} WHERE user_id = ? AND message_id = ? "
              f"AND {'owner_id = ?' if record.owner_id else 'owner_id IS NULL'}"),
            [*values, record.user_id, record.message_id, *([record.owner_id] if record.owner_id else [])],
        ))

    @staticmethod
    async def delete(record: MessageRecord):
        await run_db(lambda cursor: cursor.execute(
            q("DELETE FROM messages WHERE user_id = ? AND message_id = ? "
              f"AND {'owner_id = ?' if record.owner_id else 'owner_id IS NULL'}"),
            [record.user_id, record.message_id, *([record.owner_id] if record.owner_id else [])],
        ))

    @staticmethod
    async def delete_old_messages(cutoff_timestamp: str):
        def _delete(cursor):
            cursor.execute(q("SELECT file_id FROM messages WHERE timestamp < ? AND file_id IS NOT NULL"), [cutoff_timestamp])
            file_ids = [row["file_id"] for row in cursor.fetchall()]
            cursor.execute(q("DELETE FROM messages WHERE timestamp < ?"), [cutoff_timestamp])
            return file_ids
        for file_id in await run_db(_delete):
            remove_local(file_id)


class ChatArchive:
    """Чтение переписки для ИИ. Каждый запрос ограничен владельцем."""

    @staticmethod
    async def remember_chat(owner_id: int, chat: types.Chat):
        profile = json.dumps({"name": chat.full_name, "username": chat.username}, ensure_ascii=False)
        await run_db(lambda cursor: cursor.execute(
            q("INSERT INTO chats (owner_id, chat_id, profile) VALUES (?, ?, ?) "
              "ON CONFLICT (owner_id, chat_id) DO UPDATE SET profile = EXCLUDED.profile"),
            [owner_id, chat.id, encrypt_text(profile)],
        ))

    @staticmethod
    def _profiles(cursor, owner_id: int) -> dict[int, dict]:
        cursor.execute(q("SELECT chat_id, profile FROM chats WHERE owner_id = ?"), [owner_id])
        profiles = {}
        for row in cursor.fetchall():
            try:
                profiles[row["chat_id"]] = json.loads(decrypt_text(row["profile"]))
            except ValueError:
                pass
        return profiles

    @staticmethod
    def _iso(timestamp: str) -> str:
        return datetime.fromisoformat(timestamp).astimezone(timezone_local).isoformat(timespec="seconds")

    @classmethod
    def _message(cls, row, profiles: dict) -> dict:
        record = MessageRecord.from_row(row)
        name = profiles.get(record.user_id, {}).get("name") or str(record.user_id)
        result = {
            "message_id": record.message_id,
            "time": cls._iso(record.timestamp),
            "from": "me (chat owner)" if record.outgoing else name,
            "type": record.media_type,
            "text": record.message_text or "",
        }
        if record.transcript:
            result["transcript"] = record.transcript
        if record.file_name:
            result["file_name"] = record.file_name
        if record.forward_info:
            result["forwarded_from"] = json.loads(record.forward_info).get("sender_name")
        if record.edited_at:
            result["edited_at"] = cls._iso(record.edited_at)
        if record.deleted_at:
            result["deleted_at"] = cls._iso(record.deleted_at)
        return result

    @classmethod
    async def list_chats(cls, owner_id: int, query: str, limit: int) -> list[dict]:
        def _list(cursor):
            profiles = cls._profiles(cursor, owner_id)
            cursor.execute(
                q("SELECT user_id, COUNT(*) AS total, MAX(timestamp) AS last_time FROM messages "
                  "WHERE owner_id = ? GROUP BY user_id ORDER BY MAX(timestamp) DESC"),
                [owner_id],
            )
            chats, needle = [], normalize(query).lstrip("@")
            for row in cursor.fetchall():
                profile = profiles.get(row["user_id"], {})
                name, username = profile.get("name") or "", profile.get("username") or ""
                if needle and needle not in normalize(name) and needle not in normalize(username):
                    continue
                chats.append({
                    "chat_id": row["user_id"], "name": name, "username": username,
                    "messages": row["total"], "last_message_at": cls._iso(row["last_time"]),
                })
                if len(chats) == limit:
                    break
            return chats
        return await run_db(_list)

    @classmethod
    async def get_history(
        cls, owner_id: int, chat_id: int, limit: int, before_message_id: Union[int, None] = None,
        since: Union[str, None] = None, until: Union[str, None] = None, only_deleted: bool = False,
    ) -> list[dict]:
        where, params = ["owner_id = ?", "user_id = ?"], [owner_id, chat_id]
        for condition, value in (("message_id < ?", before_message_id), ("timestamp >= ?", since), ("timestamp < ?", until)):
            if value is not None:
                where.append(condition)
                params.append(value)
        if only_deleted:
            where.append("deleted_at IS NOT NULL")

        def _history(cursor):
            profiles = cls._profiles(cursor, owner_id)
            cursor.execute(
                q(f"SELECT * FROM messages WHERE {' AND '.join(where)} ORDER BY message_id DESC LIMIT ?"),
                [*params, limit],
            )
            return [cls._message(row, profiles) for row in reversed(cursor.fetchall())]
        return await run_db(_history)

    @classmethod
    async def search(cls, owner_id: int, query: str, chat_id: Union[int, None], limit: int) -> dict:
        """Тексты в базе зашифрованы, поэтому поиск расшифровывает их пачками, начиная с новых."""
        needle = normalize(query)

        def _search(cursor):
            profiles = cls._profiles(cursor, owner_id)
            matches, scanned, last_id = [], 0, None
            while scanned < SEARCH_SCAN_LIMIT:
                where, params = ["owner_id = ?"], [owner_id]
                if chat_id is not None:
                    where.append("user_id = ?")
                    params.append(chat_id)
                if last_id is not None:
                    where.append("id < ?")
                    params.append(last_id)
                cursor.execute(q(f"SELECT * FROM messages WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT 1000"), params)
                rows = cursor.fetchall()
                for row in rows:
                    text = f"{decrypt_text(row['message_text']) or ''}\n{decrypt_text(row['transcript']) or ''}"
                    if needle in normalize(text):
                        matches.append({"chat_id": row["user_id"], **cls._message(row, profiles)})
                        if len(matches) == limit:
                            return {"matches": matches, "searched_whole_history": False}
                scanned += len(rows)
                if len(rows) < 1000:
                    return {"matches": matches, "searched_whole_history": True}
                last_id = rows[-1]["id"]
            return {"matches": matches, "searched_whole_history": False}
        return await run_db(_search)


def normalize(text: str) -> str:
    return text.casefold().replace("ё", "е").strip()


class AIAccess:
    """Токены MCP. В базе лежит только хэш, сам токен виден один раз при выпуске."""

    @staticmethod
    def _hash(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    @classmethod
    async def issue(cls, owner_id: int) -> str:
        token = secrets.token_urlsafe(32)
        await run_db(lambda cursor: cursor.execute(
            q("INSERT INTO ai_access (owner_id, token_hash, last_used) VALUES (?, ?, NULL) "
              "ON CONFLICT (owner_id) DO UPDATE SET token_hash = EXCLUDED.token_hash, last_used = NULL"),
            [owner_id, cls._hash(token)],
        ))
        return token

    @staticmethod
    async def get(owner_id: int) -> Union[dict, None]:
        def _get(cursor):
            cursor.execute(q("SELECT last_used FROM ai_access WHERE owner_id = ?"), [owner_id])
            row = cursor.fetchone()
            return dict(row) if row else None
        return await run_db(_get)

    @classmethod
    async def find_owner(cls, token: str) -> Union[int, None]:
        def _find(cursor):
            cursor.execute(q("SELECT owner_id, last_used FROM ai_access WHERE token_hash = ?"), [cls._hash(token)])
            row = cursor.fetchone()
            if not row or not is_allowed(row["owner_id"]):
                return None
            now = datetime.now(timezone.utc).isoformat(timespec="minutes")
            if row["last_used"] != now:
                cursor.execute(q("UPDATE ai_access SET last_used = ? WHERE owner_id = ?"), [now, row["owner_id"]])
            return row["owner_id"]
        return await run_db(_find)

    @staticmethod
    async def revoke(owner_id: int):
        def _revoke(cursor):
            cursor.execute(q("DELETE FROM ai_access WHERE owner_id = ?"), [owner_id])
            cursor.execute(
                q("DELETE FROM messages WHERE owner_id = ? AND (outgoing = 1 OR deleted_at IS NOT NULL)"), [owner_id]
            )
        await run_db(_revoke)


class ConnectionsDB:
    _cache: dict[str, int] = {}

    @classmethod
    async def add_or_update(cls, connection_id: str, user_id: int):
        await run_db(lambda cursor: cursor.execute(
            q("INSERT INTO connections (connection_id, user_id) VALUES (?, ?) "
              "ON CONFLICT (connection_id) DO UPDATE SET user_id = EXCLUDED.user_id"),
            [connection_id, user_id],
        ))
        cls._cache[connection_id] = user_id

    @classmethod
    async def get_owner(cls, connection_id: Union[str, None], bot: Bot) -> Union[int, None]:
        """Чей это аккаунт. Если базу пересоздали, спрашивает у Telegram."""
        if not connection_id:
            return None
        if connection_id not in cls._cache:
            def _get(cursor):
                cursor.execute(q("SELECT user_id FROM connections WHERE connection_id = ?"), [connection_id])
                row = cursor.fetchone()
                return row["user_id"] if row else None
            owner_id = await run_db(_get)
            if owner_id is not None:
                cls._cache[connection_id] = owner_id
            else:
                try:
                    connection = await bot.get_business_connection(connection_id)
                except Exception as e:
                    logger.warning(f"Unknown business connection: {e}")
                    return None
                if not connection.is_enabled:
                    return None
                await cls.add_or_update(connection_id, connection.user_chat_id)
        owner_id = cls._cache[connection_id]
        return owner_id if is_allowed(owner_id) else None

    @classmethod
    async def delete(cls, connection_id: str):
        await run_db(lambda cursor: cursor.execute(q("DELETE FROM connections WHERE connection_id = ?"), [connection_id]))
        cls._cache.pop(connection_id, None)

    @staticmethod
    async def is_connected(user_id: int) -> bool:
        def _get(cursor):
            cursor.execute(q("SELECT 1 AS found FROM connections WHERE user_id = ? LIMIT 1"), [user_id])
            return cursor.fetchone() is not None
        return await run_db(_get)


class SystemStateDB:
    @staticmethod
    async def get_value(key: str) -> Union[str, None]:
        def _get(cursor):
            cursor.execute(q("SELECT value FROM system_state WHERE key = ?"), [key])
            row = cursor.fetchone()
            return row["value"] if row else None
        return await run_db(_get)

    @staticmethod
    async def set_value(key: str, value: str):
        await run_db(lambda cursor: cursor.execute(
            q("INSERT INTO system_state (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"),
            [key, value],
        ))


class UserSettingsDB:
    DEFAULTS = {key: default for key, _, default in ui.SETTINGS}

    @classmethod
    async def get_settings(cls, user_id: int) -> dict:
        def _get(cursor):
            cursor.execute(q("INSERT INTO user_settings (user_id) VALUES (?) ON CONFLICT (user_id) DO NOTHING"), [user_id])
            cursor.execute(q("SELECT * FROM user_settings WHERE user_id = ?"), [user_id])
            return dict(cursor.fetchone())
        row = await run_db(_get)
        return {key: default if row.get(key) is None else row[key] for key, default in cls.DEFAULTS.items()}

    @classmethod
    async def toggle(cls, user_id: int, key: str) -> dict:
        settings = await cls.get_settings(user_id)
        if key not in settings:
            raise ValueError(f"Unknown setting: {key}")
        settings[key] = 0 if settings[key] == 1 else 1
        await run_db(lambda cursor: cursor.execute(
            q(f"UPDATE user_settings SET {key} = ? WHERE user_id = ?"), [settings[key], user_id]
        ))
        return settings

    @staticmethod
    async def get_all_user_ids() -> list[int]:
        def _get(cursor):
            cursor.execute("SELECT user_id FROM user_settings")
            return [row["user_id"] for row in cursor.fetchall()]
        return await run_db(_get)


def is_allowed(user_id: int) -> bool:
    return not PRIVATE_MODE or user_id == USER_ID


# --- Отправка в Telegram ------------------------------------------------

async def with_retry(call: Callable[[], Awaitable[Any]], attempts: int = 3) -> Any:
    """Повторяет запрос, если Telegram просит подождать (FloodWait)."""
    for attempt in range(attempts):
        try:
            return await call()
        except TelegramRetryAfter as e:
            if attempt == attempts - 1:
                raise
            logger.warning(f"FloodWait: sleeping for {e.retry_after}s")
            await asyncio.sleep(e.retry_after)


async def safe_send(bot: Bot, chat_id: int, text: str, **kwargs):
    return await with_retry(lambda: bot.send_message(chat_id, text, **kwargs))


async def send_html(bot: Bot, chat_id: int, parts: list[str]):
    for part in parts:
        await safe_send(bot, chat_id, part, parse_mode="html", disable_web_page_preview=True)


SEND_METHODS = {
    "photo": "send_photo",
    "video": "send_video",
    "voice": "send_voice",
    "video_note": "send_video_note",
    "document": "send_document",
    "audio": "send_audio",
    "sticker": "send_sticker",
    "animation": "send_animation",
}
NO_CAPTION_TYPES = {"video_note", "sticker"}
SPEECH_TYPES = {"voice", "video_note", "audio", "video"}
DEFAULT_FILE_NAMES = {
    "photo": "photo.jpg", "video": "video.mp4", "voice": "voice.ogg", "video_note": "video_note.mp4",
    "audio": "audio.mp3", "sticker": "sticker.webp", "animation": "animation.mp4", "document": "file",
}


def local_file(file_id: str) -> str:
    return os.path.join(DOWNLOADS_DIR, file_id)


def remove_local(file_id: Union[str, None]):
    if not file_id:
        return
    try:
        os.remove(local_file(file_id))
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.warning(f"Failed to delete local file: {e}")


async def send_media(
    bot: Bot, chat_id: int, media_type: str, file_id: str, file_name: Union[str, None],
    parts: list[str], use_file_id: bool = True, transcribed: bool = False,
) -> bool:
    """Отправляет медиа с описанием. Текст доходит, даже если файл недоступен."""
    candidates = []
    if os.path.exists(local_file(file_id)):
        candidates.append(types.FSInputFile(local_file(file_id), filename=file_name or DEFAULT_FILE_NAMES.get(media_type)))
    if use_file_id:
        candidates.append(file_id)

    extra = {}
    if media_type in SPEECH_TYPES and transcriber.mode and not transcribed:
        extra["reply_markup"] = types.InlineKeyboardMarkup(inline_keyboard=[
            [types.InlineKeyboardButton(text="🔤 Расшифровать", callback_data="transcribe")]
        ])
    fits_caption = (
        media_type not in NO_CAPTION_TYPES and len(parts) == 1 and ui.visible_len(parts[0]) <= ui.CAPTION_LIMIT
    )
    if fits_caption:
        extra.update(caption=parts[0], parse_mode="html")
    else:
        await send_html(bot, chat_id, parts)

    method = getattr(bot, SEND_METHODS[media_type])
    for media in candidates:
        try:
            await with_retry(lambda: method(chat_id, media, **extra))
            return True
        except Exception as e:
            logger.error(f"Failed to send {media_type}: {e}")
    if fits_caption:
        await send_html(bot, chat_id, parts)
    await safe_send(bot, chat_id, "⚠️ Сам файл получить не удалось.")
    return False


async def send_event(bot: Bot, recipient_id: int, item: dict):
    parts = ui.render_event(item)
    if item["media_type"] in SEND_METHODS and item.get("file_id"):
        await send_media(
            bot, recipient_id, item["media_type"], item["file_id"], item.get("file_name"), parts,
            transcribed=bool(item.get("transcript")),
        )
    else:
        await send_html(bot, recipient_id, parts)


# --- Разбор сообщений ---------------------------------------------------

def extract_media(message: types.Message) -> dict:
    # animation проверяется раньше document: у GIF Telegram заполняет оба поля.
    for media_type in ("photo", "video", "voice", "video_note", "animation", "document", "audio", "sticker"):
        media = getattr(message, media_type)
        if media:
            if media_type == "photo":
                media = media[-1]
            return {
                "media_type": media_type,
                "file_id": media.file_id,
                "file_unique_id": media.file_unique_id,
                "file_name": getattr(media, "file_name", None),
            }
    return {"media_type": "text", "file_id": None, "file_unique_id": None, "file_name": None}


def extract_text(message: types.Message) -> str:
    text = message.text or message.caption
    if text:
        return text
    if message.contact:
        name = " ".join(filter(None, (message.contact.first_name, message.contact.last_name)))
        return f"[Контакт] {name}, {message.contact.phone_number}"
    if message.venue:
        return f"[Место] {message.venue.title}, {message.venue.address}"
    if message.location:
        return f"[Геопозиция] {message.location.latitude}, {message.location.longitude}"
    if message.poll:
        return f"[Опрос] {message.poll.question}: " + "; ".join(option.text for option in message.poll.options)
    if message.dice:
        return f"{message.dice.emoji} {message.dice.value}"
    return ""


def extract_forward(message: types.Message) -> Union[str, None]:
    origin = message.forward_origin
    if not origin:
        return None
    name, sender_id, username = "Неизвестный источник", None, None
    if origin.type == "user":
        name, sender_id, username = origin.sender_user.full_name, origin.sender_user.id, origin.sender_user.username
    elif origin.type == "hidden_user":
        name = origin.sender_user_name
    elif origin.type == "chat":
        name, sender_id, username = origin.sender_chat.title, origin.sender_chat.id, origin.sender_chat.username
    elif origin.type == "channel":
        name, sender_id, username = f"{origin.chat.title} (канал)", origin.chat.id, origin.chat.username
    return json.dumps(
        {"sender_name": name, "sender_id": sender_id, "username": username, "date": origin.date.isoformat()},
        ensure_ascii=False,
    )


async def download_media(bot: Bot, file_id: str) -> Union[str, None]:
    path = local_file(file_id)
    if os.path.exists(path):
        return path
    # Пишем во временный файл: иначе уведомление об удалении могло бы уйти с недокачанным медиа.
    partial = f"{path}.{secrets.token_hex(4)}.part"
    try:
        os.makedirs(DOWNLOADS_DIR, exist_ok=True)
        file_info = await with_retry(lambda: bot.get_file(file_id))
        await bot.download_file(file_info.file_path, partial)
        os.replace(partial, path)
        return path
    except Exception as e:
        logger.error(f"Failed to download media: {e}")
        with contextlib.suppress(OSError):
            os.remove(partial)
        return None


# --- Сообщения из подключённых чатов ------------------------------------

# Обновления, накопленные за время простоя, приходят пачкой и собираются в один отчёт.
IS_BOOTING = True
MISSED_UPDATES_BUFFER: list[dict] = []
PENDING_STARTUP_MEDIA: dict[int, list[dict]] = {}
LAST_STARTUP_UPDATE_TIME = 0.0


def make_event(kind: str, record: MessageRecord, chat: types.Chat, new_text: str = "") -> dict:
    return {
        "type": kind,
        "user_fullname": chat.full_name,
        "username": chat.username,
        "user_id": chat.id,
        "timestamp": record.local_time,
        "media_type": record.media_type,
        "file_id": record.file_id,
        "file_name": record.file_name,
        "old_text": record.message_text or "",
        "new_text": new_text,
        "forward_info": record.forward_info,
        "transcript": record.transcript if kind == "delete" else None,
    }


@router.business_connection()
async def business_connection_handler(con: types.BusinessConnection, bot: Bot):
    if not is_allowed(con.user_chat_id):
        text = "🔒 Это личный бот, он работает только со своим владельцем."
    elif con.is_enabled:
        await ConnectionsDB.add_or_update(con.id, con.user_chat_id)
        await UserSettingsDB.get_settings(con.user_chat_id)
        text = "🟢 <b>Бот подключён</b>\n\nКопии удалённых и изменённых сообщений будут приходить сюда."
    else:
        await ConnectionsDB.delete(con.id)
        text = "⚪️ <b>Бот отключён от вашего аккаунта</b>\n\nНовых уведомлений не будет."
    try:
        await safe_send(bot, con.user_chat_id, text, parse_mode="html")
    except Exception as e:
        logger.warning(f"Failed to send connection notification: {e}")


async def save_protected_media(message: types.Message, owner_id: int):
    """Ответ на одноразовое медиа в чате: присылает его копию владельцу."""
    replied, bot = message.reply_to_message, message.bot
    media = extract_media(replied)
    if await download_media(bot, media["file_id"]):
        text = f"💾 <b>Сохранено {ui.MEDIA_NAMES[media['media_type']]}</b>\n👤 {ui.person(message.chat.full_name, message.chat.username, message.chat.id)}"
        parts = [text]
        if replied.caption and replied.caption.strip():
            blocks = ui.quote_blocks(replied.caption)
            parts = [f"{text}\n\n{blocks[0]}"] + blocks[1:]
        try:
            await send_media(bot, owner_id, media["media_type"], media["file_id"], media["file_name"], parts, use_file_id=False)
        finally:
            remove_local(media["file_id"])
    else:
        await safe_send(bot, owner_id, "⚠️ Не получилось сохранить медиа: Telegram не отдал файл.")

    settings = await UserSettingsDB.get_settings(owner_id)
    if message.text == "." and settings["delete_reply"] == 1:
        try:
            await bot.delete_business_messages(
                business_connection_id=message.business_connection_id, message_ids=[message.message_id]
            )
        except Exception as e:
            logger.error(f"Failed to delete reply message: {e}")


async def fetch_incoming_media(bot: Bot, owner_id: int, record: MessageRecord, chat: types.Chat):
    """Сохраняет файл, пока его не удалили, и при включённой настройке расшифровывает речь."""
    path = await download_media(bot, record.file_id)
    if not path or record.media_type not in {"voice", "video_note"} or not transcriber.mode:
        return
    if (await UserSettingsDB.get_settings(owner_id))["auto_transcribe"] != 1:
        return
    try:
        text = await transcriber.transcribe(path, DEFAULT_FILE_NAMES[record.media_type])
    except TranscriptionError as e:
        logger.warning(f"Auto transcription skipped: {e}")
        return
    await MessageStore.update(record, transcript=text)
    title = f"🔤 {ui.person(chat.full_name, chat.username, None)} · {ui.MEDIA_NAMES[record.media_type]}"
    await send_html(bot, owner_id, ui.render_transcript(text, title))


@router.business_message()
async def business_message(message: types.Message, bot: Bot):
    if not message.from_user:
        return
    owner_id = await ConnectionsDB.get_owner(message.business_connection_id, bot)
    if owner_id is None:
        return

    outgoing = message.from_user.id != message.chat.id
    if outgoing:
        replied = message.reply_to_message
        if replied and replied.has_protected_content and extract_media(replied)["file_id"]:
            await save_protected_media(message, owner_id)
            return
        # Свои сообщения нужны только ИИ, без него их не храним.
        if not await AIAccess.get(owner_id):
            return

    record = MessageRecord(
        owner_id=owner_id,
        user_id=message.chat.id,
        message_id=message.message_id,
        message_text=extract_text(message),
        timestamp=message.date.astimezone(timezone.utc).isoformat(),
        forward_info=extract_forward(message),
        outgoing=int(outgoing),
        **extract_media(message),
    )
    await MessageStore.add(record)
    await ChatArchive.remember_chat(owner_id, message.chat)
    if record.file_id and not outgoing and record.media_type != "sticker":
        spawn(fetch_incoming_media(bot, owner_id, record, message.chat))


@router.edited_business_message()
async def edited_business_message(message: types.Message, bot: Bot):
    if not message.from_user:
        return
    owner_id = await ConnectionsDB.get_owner(message.business_connection_id, bot)
    if owner_id is None:
        return
    outgoing = message.from_user.id != message.chat.id
    if outgoing and not await AIAccess.get(owner_id):
        return
    record = (await MessageStore.wait_for(owner_id, message.chat.id, [message.message_id])).get(message.message_id)
    if not record:
        return

    new_text, new_media = extract_text(message), extract_media(message)
    media_changed = (
        record.media_type != new_media["media_type"]
        or bool(record.file_unique_id and record.file_unique_id != new_media["file_unique_id"])
    )
    # Telegram присылает «правку» и когда текст прежний, например при появлении превью ссылки.
    if new_text == (record.message_text or "") and not media_changed:
        return

    changes = {"message_text": new_text, "edited_at": datetime.now(timezone.utc).isoformat()}
    if media_changed:
        changes.update(new_media, transcript=None)
    try:
        if not outgoing:
            event = make_event("edit", record, message.chat, new_text)
            if IS_BOOTING:
                MISSED_UPDATES_BUFFER.append({**event, "recipient_id": owner_id})
            else:
                await send_event(bot, owner_id, event)
                if media_changed:
                    remove_local(record.file_id)
    finally:
        await MessageStore.update(record, **changes)
    if media_changed and not outgoing and new_media["file_id"]:
        spawn(download_media(bot, new_media["file_id"]))


@router.deleted_business_messages()
async def deleted_business_messages(event: types.BusinessMessagesDeleted, bot: Bot):
    owner_id = await ConnectionsDB.get_owner(event.business_connection_id, bot)
    if owner_id is None:
        return
    found = await MessageStore.wait_for(owner_id, event.chat.id, event.message_ids)
    records = [found[i] for i in sorted(found) if not found[i].deleted_at]
    keep_for_ai = await AIAccess.get(owner_id) is not None

    async def finish(record: MessageRecord):
        if keep_for_ai and record.owner_id:
            await MessageStore.update(record, deleted_at=datetime.now(timezone.utc).isoformat())
        else:
            await MessageStore.delete(record)

    # Тексты, удалённые разом, приходят одним уведомлением, медиа — по одному.
    texts = [r for r in records if not r.outgoing and r.media_type == "text"]
    groups = [texts] if texts else []
    groups += [[r] for r in records if r.outgoing or r.media_type != "text"]
    for group in groups:
        try:
            items = [make_event("delete", record, event.chat) for record in group]
            if group[0].outgoing:
                pass
            elif IS_BOOTING:
                MISSED_UPDATES_BUFFER.extend({**item, "recipient_id": owner_id} for item in items)
            else:
                if len(items) > 1:
                    await send_html(bot, owner_id, ui.render_deleted_group(items))
                else:
                    await send_event(bot, owner_id, items[0])
                for record in group:
                    remove_local(record.file_id)
            for record in group:
                await finish(record)
        except Exception as e:
            logger.error(f"Error processing deleted messages: {e}")


async def process_startup_digest(bot: Bot):
    global IS_BOOTING
    # Ждём минимум 3 секунды, а потом тишины в 2 секунды.
    await asyncio.sleep(3)
    while asyncio.get_running_loop().time() - LAST_STARTUP_UPDATE_TIME < 2.0:
        await asyncio.sleep(0.5)
    IS_BOOTING = False
    missed = MISSED_UPDATES_BUFFER.copy()
    MISSED_UPDATES_BUFFER.clear()
    logger.info(f"Startup buffering complete. Processing {len(missed)} missed updates...")

    grouped: dict[int, list[dict]] = {}
    for item in missed:
        grouped.setdefault(item["recipient_id"], []).append(item)

    for recipient_id, items in grouped.items():
        try:
            blocks = ["📋 <b>Пока бота не было в сети</b>"]
            for item in items:
                blocks += ui.render_event(item)
            await send_html(bot, recipient_id, ui.pack(blocks))

            media_items = [item for item in items if item["media_type"] in SEND_METHODS and item.get("file_id")]
            if media_items:
                PENDING_STARTUP_MEDIA[recipient_id] = media_items
                await safe_send(
                    bot, recipient_id, f"📎 Среди них медиафайлов: {len(media_items)}. Прислать?",
                    reply_markup=types.InlineKeyboardMarkup(inline_keyboard=[[
                        types.InlineKeyboardButton(text="Прислать", callback_data="startup_media_yes", style="primary"),
                        types.InlineKeyboardButton(text="Не нужно", callback_data="startup_media_no"),
                    ]]),
                )
        except Exception as e:
            logger.error(f"Failed to send digest: {e}")


@router.callback_query(F.data.startswith("startup_media_"))
async def startup_media_callback(callback_query: types.CallbackQuery, bot: Bot):
    await callback_query.answer()
    user_id = callback_query.from_user.id
    media_items = PENDING_STARTUP_MEDIA.pop(user_id, [])
    if not media_items:
        await callback_query.message.edit_text("Эти файлы уже отправлены или больше не доступны.")
        return
    if callback_query.data == "startup_media_yes":
        await callback_query.message.edit_text(f"📎 Отправляю файлы: {len(media_items)}…")
        for item in media_items:
            try:
                await send_event(bot, user_id, item)
            except Exception as e:
                logger.error(f"Failed to send startup media: {e}")
        await callback_query.message.edit_text(f"📎 Готово, файлов: {len(media_items)}.")
    else:
        await callback_query.message.edit_text("Хорошо, файлы удалены.")
    for item in media_items:
        remove_local(item["file_id"])


# --- Меню ---------------------------------------------------------------

async def show_screen(callback_query: types.CallbackQuery, screen: tuple[str, types.InlineKeyboardMarkup]):
    text, keyboard = screen
    try:
        await callback_query.message.edit_text(text, parse_mode="html", reply_markup=keyboard, disable_web_page_preview=True)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            raise


async def send_screen(message: types.Message, screen: tuple[str, types.InlineKeyboardMarkup]):
    text, keyboard = screen
    await message.answer(text, parse_mode="html", reply_markup=keyboard, disable_web_page_preview=True)


async def get_screen(name: str, user_id: int, bot: Bot) -> tuple[str, types.InlineKeyboardMarkup]:
    if name == "connect":
        return ui.connect_screen((await bot.me()).username)
    if name == "settings":
        return ui.settings_screen(await UserSettingsDB.get_settings(user_id), transcriber.mode is not None)
    if name == "ai":
        access = await AIAccess.get(user_id)
        last_used = access and access["last_used"]
        if last_used:
            last_used = datetime.fromisoformat(last_used).astimezone(timezone_local).strftime("%d.%m.%y %H:%M")
        return ui.ai_screen(access is not None, last_used)
    if name == "security":
        return ui.security_screen(CLEANUP_DAYS, transcriber.mode or "")
    if name == "mirror":
        return ui.mirror_screen(user_id)
    return ui.home_screen(await ConnectionsDB.is_connected(user_id))


@router.message(CommandStart())
async def start_command(message: types.Message, bot: Bot):
    await UserSettingsDB.get_settings(message.from_user.id)
    # Убираем клавиатуру старых версий: её можно снять только отдельным сообщением.
    cleaner = await message.answer("👁", reply_markup=types.ReplyKeyboardRemove())
    await send_screen(message, await get_screen("home", message.from_user.id, bot))
    with contextlib.suppress(Exception):
        await cleaner.delete()


@router.message(Command("settings", "ai", "help"))
async def screen_command(message: types.Message, bot: Bot):
    name = message.text.split()[0].lstrip("/").split("@")[0]
    await send_screen(message, await get_screen(name, message.from_user.id, bot))


# Кнопки старой клавиатуры, которая могла остаться у пользователей.
LEGACY_BUTTONS = {
    "⚙️ Настройки": "settings",
    "🛡️ Безопасность и хостинг": "security",
    "🪞 Создать зеркало": "mirror",
}


@router.message(F.text.in_(LEGACY_BUTTONS))
async def legacy_button_handler(message: types.Message, bot: Bot):
    await send_screen(message, await get_screen(LEGACY_BUTTONS[message.text], message.from_user.id, bot))


@router.callback_query(F.data.startswith("menu_"))
async def menu_callback(callback_query: types.CallbackQuery, bot: Bot):
    await callback_query.answer()
    await show_screen(callback_query, await get_screen(callback_query.data[5:], callback_query.from_user.id, bot))


@router.callback_query(F.data.startswith("toggle_"))
async def toggle_callback(callback_query: types.CallbackQuery):
    key = callback_query.data.removeprefix("toggle_")
    if key not in UserSettingsDB.DEFAULTS:
        await callback_query.answer("Этой настройки больше нет")
        return
    settings = await UserSettingsDB.toggle(callback_query.from_user.id, key)
    await callback_query.answer("Включено" if settings[key] == 1 else "Выключено")
    await show_screen(callback_query, ui.settings_screen(settings, transcriber.mode is not None))


@router.callback_query(F.data == "ai_enable")
async def ai_enable_callback(callback_query: types.CallbackQuery):
    token = await AIAccess.issue(callback_query.from_user.id)
    await callback_query.answer()
    await show_screen(callback_query, ui.ai_link_screen(f"{PUBLIC_URL}/mcp/{token}"))


@router.callback_query(F.data == "ai_disable")
async def ai_disable_callback(callback_query: types.CallbackQuery, bot: Bot):
    await AIAccess.revoke(callback_query.from_user.id)
    await callback_query.answer("Доступ отключён, ссылка больше не работает")
    await show_screen(callback_query, await get_screen("ai", callback_query.from_user.id, bot))


@router.message(Command("broadcast", "sendall"), F.from_user.id == USER_ID)
async def broadcast_command(message: types.Message, bot: Bot):
    reply = message.reply_to_message
    args = (message.text or message.caption).split(maxsplit=1)
    if not reply and len(args) < 2:
        await message.answer(
            "📢 <b>Рассылка</b>\n\n"
            "Напишите <code>/broadcast текст</code> или ответьте командой <code>/broadcast</code> "
            "на любое сообщение, чтобы разослать его копию.\n\n"
            "Получат те, у кого включены «Новости бота».",
            parse_mode="html",
        )
        return

    user_ids = [
        uid for uid in await UserSettingsDB.get_all_user_ids()
        if (await UserSettingsDB.get_settings(uid))["notify_updates"] == 1
    ]
    status = await message.answer(f"Начинаю рассылку, получателей: {len(user_ids)}…")
    sent = 0
    for uid in user_ids:
        try:
            if reply:
                await with_retry(lambda: bot.copy_message(uid, message.chat.id, reply.message_id))
            else:
                await safe_send(bot, uid, args[1])
            sent += 1
        except Exception as e:
            logger.warning(f"Failed to send broadcast to {uid}: {e}")
        await asyncio.sleep(0.05)
    await status.edit_text(
        f"📢 <b>Рассылка завершена</b>\n\nДоставлено: {sent}\nНе доставлено: {len(user_ids) - sent}", parse_mode="html"
    )


# --- Расшифровка и видео по ссылке --------------------------------------

async def transcribe_message(message: types.Message, bot: Bot) -> bool:
    """Расшифровывает медиа из message и отвечает на него текстом."""
    media = extract_media(message)
    status = await message.reply("🔤 Расшифровываю…")
    try:
        source = getattr(message, media["media_type"])
        if (source.file_size or 0) > BOT_API_DOWNLOAD_LIMIT:
            raise TranscriptionError("Файл больше 20 МБ, Telegram не отдаёт такие ботам.")
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "audio")
            try:
                file_info = await with_retry(lambda: bot.get_file(media["file_id"]))
                await bot.download_file(file_info.file_path, path)
            except Exception as e:
                logger.error(f"Failed to download audio: {e}")
                raise TranscriptionError("Telegram не отдал файл. Попробуйте переслать его ещё раз.") from e
            name = media["file_name"] or DEFAULT_FILE_NAMES[media["media_type"]]
            parts = ui.render_transcript(await transcriber.transcribe(path, name))
    except TranscriptionError as e:
        await status.edit_text(f"⚠️ {e}")
        return False
    await status.edit_text(parts[0], parse_mode="html")
    await send_html(bot, message.chat.id, parts[1:])
    return True


@router.message(F.voice | F.video_note | F.audio | F.video | F.document.mime_type.startswith("audio/"))
async def speech_handler(message: types.Message, bot: Bot):
    await transcribe_message(message, bot)


@router.callback_query(F.data == "transcribe")
async def transcribe_callback(callback_query: types.CallbackQuery, bot: Bot):
    await callback_query.answer()
    message = callback_query.message
    if not isinstance(message, types.Message):
        return
    # Кнопку убираем сразу, чтобы двойное нажатие не запустило расшифровку дважды.
    with contextlib.suppress(TelegramBadRequest):
        await message.edit_reply_markup(reply_markup=None)
    if not await transcribe_message(message, bot):
        with contextlib.suppress(TelegramBadRequest):
            await message.edit_reply_markup(reply_markup=message.reply_markup)


def find_url(message: types.Message) -> Union[str, None]:
    text = message.text or message.caption or ""
    for entity in message.entities or message.caption_entities or []:
        if entity.type == "text_link":
            url = entity.url
        elif entity.type == "url":
            url = entity.extract_from(text)
        else:
            continue
        if not re.match(r"[a-z][a-z0-9+.-]*://", url, re.I):
            url = f"https://{url}"
        if re.match(r"https?://", url, re.I):
            return url
    return None


video_slots = asyncio.Semaphore(2)
video_users: set[int] = set()


@router.message(F.func(find_url).as_("url"))
async def video_link_handler(message: types.Message, bot: Bot, url: str):
    user_id = message.from_user.id
    if user_id in video_users:
        await message.reply("⏳ Ещё скачиваю предыдущее видео. Пришлите эту ссылку, когда оно придёт.")
        return
    video_users.add(user_id)
    try:
        status = await message.reply("🎬 Скачиваю видео…")
        try:
            async with video_slots:
                with tempfile.TemporaryDirectory() as folder:
                    video = await downloader.download(url, folder)
                    await status.edit_text("🎬 Отправляю…")
                    await with_retry(lambda: bot.send_video(
                        message.chat.id, types.FSInputFile(video.path, filename="video.mp4"),
                        caption=f"🎬 {escape(video.title[:900])}", parse_mode="html",
                        duration=video.duration, width=video.width, height=video.height,
                        supports_streaming=True, request_timeout=300,
                        reply_parameters=types.ReplyParameters(
                            message_id=message.message_id, allow_sending_without_reply=True
                        ),
                    ))
        except downloader.DownloadError as e:
            await status.edit_text(f"⚠️ {e}")
        except Exception as e:
            logger.error(f"Video sending failed: {e}")
            await status.edit_text("⚠️ Видео скачалось, но отправить его не получилось. Попробуйте ещё раз.")
        else:
            with contextlib.suppress(Exception):
                await status.delete()
    finally:
        video_users.discard(user_id)


@router.message(F.text)
async def unknown_message_handler(message: types.Message):
    await message.answer("Пришлите ссылку на видео или голосовое для расшифровки. Меню — /start")


# --- Фоновые задачи -----------------------------------------------------

async def cleanup_old_messages():
    while True:
        try:
            cutoff = datetime.now(timezone.utc) - timedelta(days=CLEANUP_DAYS)
            await MessageStore.delete_old_messages(cutoff.isoformat())
            if os.path.isdir(DOWNLOADS_DIR):
                for entry in os.scandir(DOWNLOADS_DIR):  # файлы, записи о которых уже нет
                    if entry.is_file() and entry.stat().st_mtime < cutoff.timestamp():
                        os.remove(entry.path)
        except Exception as e:
            logger.error(f"Cleanup failed: {e}")
        now_local = datetime.now(timezone_local)
        next_run = now_local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        await asyncio.sleep((next_run - now_local).total_seconds())


def current_memory_mb() -> Union[float, None]:
    """Память процесса сейчас. ru_maxrss не подходит: это пик за всё время, он не снижается."""
    try:
        with open("/proc/self/statm") as statm:
            return int(statm.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1024 / 1024
    except (OSError, AttributeError):  # не Linux
        return None


async def monitor_memory():
    while current_memory_mb() is not None:
        await asyncio.sleep(300)
        usage_mb = current_memory_mb()
        logger.info(f"Current memory usage: {usage_mb:.0f} MB")
        if usage_mb > MEMORY_GC_THRESHOLD_MB:
            gc.collect()
            usage_mb = current_memory_mb()
        if usage_mb > MEMORY_KILL_THRESHOLD_MB:
            logger.critical(f"Memory usage critical ({usage_mb:.0f} MB). Triggering graceful shutdown.")
            os.kill(os.getpid(), signal.SIGTERM)


async def update_last_active():
    while True:
        try:
            await SystemStateDB.set_value("last_active_timestamp", datetime.now(timezone.utc).isoformat())
        except Exception as e:
            logger.warning(f"Failed to update last active timestamp: {e}")
        await asyncio.sleep(60)


async def notify_startup(bot: Bot, last_active: Union[str, None]):
    is_restart = False
    if last_active:
        with contextlib.suppress(ValueError):
            is_restart = datetime.now(timezone.utc) - datetime.fromisoformat(last_active) < timedelta(minutes=15)

    if (await UserSettingsDB.get_settings(USER_ID))["notify_startup"] == 1:
        try:
            await safe_send(bot, USER_ID, f"🟢 Бот {'перезапущен' if is_restart else 'запущен'}, версия {BOT_VERSION}")
        except Exception as e:
            logger.warning(f"Failed to send startup notification to admin: {e}")

    if is_restart:
        return
    for uid in await UserSettingsDB.get_all_user_ids():
        if uid == USER_ID or not is_allowed(uid):
            continue
        if (await UserSettingsDB.get_settings(uid))["notify_startup"] == 1:
            try:
                await safe_send(bot, uid, "🟢 Бот снова в сети после перерыва.")
            except Exception as e:
                logger.warning(f"Failed to send recovery notification to {uid}: {e}")
            await asyncio.sleep(0.05)


async def self_ping():
    """Не даёт бесплатному серверу Render заснуть."""
    import aiohttp

    external_url = os.environ.get("RENDER_EXTERNAL_URL")
    while external_url:
        await asyncio.sleep(SELF_PING_INTERVAL_SEC)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
                async with session.get(external_url) as response:
                    logger.info(f"Self-ping: {response.status}")
        except Exception as e:
            logger.error(f"Self-ping error: {e}")


# --- Запуск -------------------------------------------------------------

web_server: Union[uvicorn.Server, None] = None
web_task: Union[asyncio.Task, None] = None


async def start_web_server():
    global web_server, web_task
    # Журнал запросов выключен: в адресе MCP находится секретный токен.
    web_server = uvicorn.Server(uvicorn.Config(
        build_app(ChatArchive, timezone_local, AIAccess.find_owner),
        host="0.0.0.0", port=PORT, access_log=False, log_config=None, log_level="warning",
        timeout_graceful_shutdown=5,
    ))
    web_server.capture_signals = contextlib.nullcontext  # сигналы обрабатывает aiogram
    web_task = asyncio.create_task(web_server.serve())
    while not web_server.started:
        if web_task.done():
            await web_task
            raise RuntimeError("Web server failed to start")
        await asyncio.sleep(0.05)
    logger.info(f"Web server started on port {PORT}")


async def stop_web_server():
    if web_server and web_task:
        web_server.should_exit = True
        await web_task


async def on_startup(bot: Bot):
    global LAST_STARTUP_UPDATE_TIME
    LAST_STARTUP_UPDATE_TIME = asyncio.get_running_loop().time()

    # Читаем до запуска update_last_active, иначе он успеет записать текущее время.
    last_active = await SystemStateDB.get_value("last_active_timestamp")
    try:
        await bot.set_my_commands([
            types.BotCommand(command="start", description="Меню"),
            types.BotCommand(command="settings", description="Настройки"),
            types.BotCommand(command="ai", description="Доступ для ИИ"),
        ])
    except Exception as e:
        logger.warning(f"Failed to set bot commands: {e}")

    for task in (
        process_startup_digest(bot), notify_startup(bot, last_active), update_last_active(),
        monitor_memory(), cleanup_old_messages(), self_ping(),
    ):
        spawn(task)


async def on_shutdown(bot: Bot):
    global db_pool
    logger.info("Shutdown initiated...")
    tasks = list(background_tasks)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await stop_web_server()
    if db_pool:
        db_pool.closeall()
        db_pool = None
    logger.info("Graceful shutdown complete.")


async def track_boot_updates(handler, event: types.Update, data):
    global LAST_STARTUP_UPDATE_TIME
    if IS_BOOTING:
        LAST_STARTUP_UPDATE_TIME = asyncio.get_running_loop().time()
    logger.info(f"Update {event.update_id}: {event.event_type}")
    return await handler(event, data)


class AccessMiddleware(BaseMiddleware):
    """Прямые сообщения и кнопки: только личные чаты, а в личном режиме — только владелец."""

    async def __call__(self, handler, event: Union[types.Message, types.CallbackQuery], data):
        chat = event.chat if isinstance(event, types.Message) else event.message and event.message.chat
        if not event.from_user or not chat or chat.type != "private":
            return None
        if not is_allowed(event.from_user.id):
            text = "🔒 Это личный бот, он отвечает только своему владельцу."
            await event.answer(text)
            return None
        return await handler(event, data)


def create_dispatcher() -> Dispatcher:
    dp = Dispatcher()
    dp.update.outer_middleware(track_boot_updates)
    dp.include_router(router)
    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)
    return dp


router.message.outer_middleware(AccessMiddleware())
router.callback_query.outer_middleware(AccessMiddleware())


async def main() -> None:
    global db_pool
    if DATABASE_URL:
        if not psycopg2_available:
            raise RuntimeError("psycopg2 is not installed but DATABASE_URL is set.")
        db_pool = ThreadedConnectionPool(1, DB_POOL_SIZE, dsn=DATABASE_URL)
    await init_db()
    await start_web_server()

    bot = Bot(token=TOKEN)
    await bot.delete_webhook(drop_pending_updates=False)
    await create_dispatcher().start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
