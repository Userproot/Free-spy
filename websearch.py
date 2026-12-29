"""Поиск фактов для ИИ: Википедия и Google Новости. Ключи не нужны.

У бесплатного Gemini свой поиск Google отключён, а DuckDuckGo и Bing ботам отвечают проверкой на робота или мусором.
"""
import asyncio
import logging
import re
import time
from email.utils import parsedate_to_datetime
from typing import NamedTuple
from xml.etree import ElementTree

import aiohttp

logger = logging.getLogger(__name__)

SEARCH_SEC = 5
QUERY_CHARS = 120
ARTICLES, ARTICLE_CHARS, NEWS = 3, 1000, 7


class Found(NamedTuple):
    source: str
    url: str
    text: str


async def search(query: str) -> list[Found]:
    """Что нашлось по запросу. Если один источник не ответил, хватит и другого."""
    query, started = " ".join(query.split())[:QUERY_CHARS], time.monotonic()
    language = "ru" if re.search("[а-яё]", query, re.I) else "en"
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=SEARCH_SEC), headers={"User-Agent": "telegram-ai-bot/1.0"},
    ) as session:
        parts = await asyncio.gather(
            _wikipedia(session, query, language), _news(session, query, language), return_exceptions=True)
    found = []
    for name, part in zip(("Wikipedia", "Google News"), parts):
        if isinstance(part, BaseException):
            logger.warning(f"{name} search failed: {type(part).__name__}")
        else:
            found += part
    # Сам запрос в журнал не пишем: в нём может быть личное.
    logger.info(f"Web search: {len(found)} results, {time.monotonic() - started:.1f} s")
    return found


async def _wikipedia(session: aiohttp.ClientSession, query: str, language: str) -> list[Found]:
    async with session.get(f"https://{language}.wikipedia.org/w/api.php", params={
        "action": "query", "format": "json", "generator": "search", "gsrsearch": query, "gsrlimit": ARTICLES,
        "prop": "extracts|info", "inprop": "url", "exintro": 1, "explaintext": 1, "exchars": ARTICLE_CHARS,
    }) as response:
        response.raise_for_status()
        pages = (await response.json()).get("query", {}).get("pages", {})
    return [
        Found("Википедия" if language == "ru" else "Wikipedia", page["fullurl"], f"{page['title']}. {page['extract']}")
        for page in sorted(pages.values(), key=lambda page: page["index"]) if page.get("extract")
    ]


async def _news(session: aiohttp.ClientSession, query: str, language: str) -> list[Found]:
    country = "RU" if language == "ru" else "US"
    async with session.get("https://news.google.com/rss/search", params={
        "q": query, "hl": language, "gl": country, "ceid": f"{country}:{language}",
    }) as response:
        response.raise_for_status()
        items = ElementTree.fromstring(await response.read()).iter("item")
    found = []
    for item in items:
        title, url, source = (item.findtext(tag) or "" for tag in ("title", "link", "source"))
        if len(found) == NEWS:
            break
        if title and source and url.startswith("https://"):
            date = parsedate_to_datetime(item.findtext("pubDate")).strftime("%d.%m.%Y")
            source = re.sub(r"^https?://(www\.)?|/$", "", source)
            found.append(Found(source, url, f"{date}. {title.rpartition(' - ')[0] or title}"))
    return found
