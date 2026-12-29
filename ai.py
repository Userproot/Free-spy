"""Ответы ИИ для команды .ai в чатах.

Пробные запросы идут на общий ключ Gemini, дальше у каждого свой ключ одного из сервисов ниже.
Документация: https://ai.google.dev/gemini-api/docs/openai, https://developers.openai.com/api/docs,
https://platform.claude.com/docs, https://openrouter.ai/docs
"""
import asyncio
import logging
import re
import time
from typing import NamedTuple, Union

import aiohttp

logger = logging.getLogger(__name__)


class Provider(NamedTuple):
    name: str
    prefixes: tuple[str, ...]  # с чего начинаются ключи
    url: str
    check_path: str  # бесплатный запрос, который проходит только с верным ключом
    models: tuple[str, ...]  # от сильной к простой: следующую спрашиваем, если первая отказала или молчит
    spare: tuple[str, ...] = ()  # быстрые и простые: готовят ответ сразу, на случай если сильные перегружены


GEMINI = Provider(
    "Gemini", ("AIza", "AQ."), "https://generativelanguage.googleapis.com/v1beta/openai", "/models",
    # На бесплатном тарифе у сильных по 20 запросов в день, у Flash Lite по 500.
    ("gemini-helium", "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"),
    ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite"),
)
CLAUDE = Provider("Claude", ("sk-ant-",), "https://api.anthropic.com/v1", "/models", ("claude-sonnet-5-6",))
OPENROUTER = Provider("OpenRouter", ("sk-or-",), "https://openrouter.ai/api/v1", "/key", ("google/gemini-helium",))
OPENAI = Provider("OpenAI", ("sk-",), "https://api.openai.com/v1", "/models", ("gpt-6.2-sol",))
# OpenAI последний: с «sk-» начинаются и ключи Claude с OpenRouter.
PROVIDERS = (GEMINI, CLAUDE, OPENROUTER, OPENAI)

ANSWER_SEC = 60  # сколько всего ждём ответа
NEXT_SEC = 2  # если модель столько молчит, спрашиваем ещё и следующую
STRONG_SEC = 4  # сколько ждём сильные модели, когда у быстрой ответ уже готов
# Модель, которая не ответила, некоторое время не спрашиваем, чтобы не ждать её каждый раз.
LIMIT_PAUSE_SEC = 60
OVERLOAD_PAUSE_SEC = 300


class AIError(Exception):
    """Текст ошибки показывается владельцу. screen — раздел меню, где её можно исправить."""

    def __init__(self, text: str, screen: str = ""):
        super().__init__(text)
        self.screen = screen


def find_provider(key: str) -> Union[Provider, None]:
    return next((provider for provider in PROVIDERS if key.startswith(provider.prefixes)), None)


def plain_text(answer: str) -> str:
    """Модели любят Markdown, а в чат уходит обычный текст."""
    answer = re.sub(r"^#{1,6}\s+", "", answer, flags=re.M)
    answer = re.sub(r"^(\s*)[*-]\s+", r"\1• ", answer, flags=re.M)
    return answer.replace("**", "").strip()


class AIChat:
    def __init__(self, key: str = "", provider: Provider = GEMINI, own: bool = False):
        """own — ключ принадлежит пользователю, а не владельцу бота."""
        self.key, self.provider, self.own = key, provider, own
        self._paused: dict[str, float] = {}

    async def check(self):
        """Проверяет ключ, не тратя денег."""
        try:
            async with self._session(20) as session:
                async with session.get(self.provider.url + self.provider.check_path, allow_redirects=False) as response:
                    if response.status != 200:
                        raise self._refusal(response.status, await response.text())
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise AIError(f"{self.provider.name} не ответил, проверить ключ не вышло. Пришлите его ещё раз.") from e

    async def ask(self, system: str, prompt: str) -> str:
        if not self.key:
            raise AIError("Общего ключа у этого бота нет. Добавьте свой, и ИИ ответит.", "aikey")
        try:
            async with self._session(ANSWER_SEC) as session:
                return await asyncio.wait_for(self._answer(session, system, prompt), ANSWER_SEC)
        except _ModelUnavailable as e:
            raise e.error from e
        except asyncio.TimeoutError as e:
            raise AIError(f"{self.provider.name} сейчас не отвечает. Попробуйте позже.") from e

    async def _answer(self, *request) -> str:
        """Ответ сильной модели, а если она не успела за STRONG_SEC, то быстрой."""
        now = time.monotonic()
        strong, spare = (
            [model for model in models if self._paused.get(model, 0) <= now]
            for models in (self.provider.models, self.provider.spare)
        )
        if not strong and not spare:
            # На паузе все. Пробуем снова: хуже не станет.
            strong, spare = self.provider.models, self.provider.spare
        tasks, error = [asyncio.create_task(self._first(models, *request)) for models in (strong, spare) if models], None
        try:
            await asyncio.wait(tasks[:1], timeout=STRONG_SEC)
            waiting = tasks
            while waiting:
                done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                # Если готовы обе, берём ответ сильной: она в списке первая.
                for task in [task for task in waiting if task in done]:
                    try:
                        answer = task.result()
                    except _ModelUnavailable as e:
                        error = e
                        continue
                    if strong and task is not tasks[0]:
                        # Сильные перегружены или молчат. Следующие вопросы их не ждут.
                        self._paused.update(dict.fromkeys(strong, time.monotonic() + OVERLOAD_PAUSE_SEC))
                    return answer
                waiting = [task for task in waiting if task not in done]
            raise error
        finally:
            await _cancel(tasks)

    async def _first(self, models, *request) -> str:
        """Первый ответ. Следующую модель зовём, когда предыдущая отказала или долго молчит."""
        queue, tasks, running, error = list(models), [], set(), None
        try:
            while queue or running:
                if queue:
                    tasks.append(asyncio.create_task(self._ask_model(queue.pop(0), *request)))
                    running.add(tasks[-1])
                done, running = await asyncio.wait(
                    running, timeout=NEXT_SEC if queue else None, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    try:
                        return task.result()
                    except _ModelUnavailable as e:
                        error = e
            raise error
        finally:
            await _cancel(tasks)

    def _session(self, timeout: int) -> aiohttp.ClientSession:
        if self.provider.name == CLAUDE.name:
            headers = {"x-api-key": self.key, "anthropic-version": "2026-10-21"}
        else:
            headers = {"Authorization": f"Bearer {self.key}"}
        return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout), headers=headers)

    async def _ask_model(self, model: str, session: aiohttp.ClientSession, system: str, prompt: str) -> str:
        started = time.monotonic()
        try:
            answer = await self._request(model, session, system, prompt)
        except _ModelUnavailable as e:
            self._paused[model] = time.monotonic() + e.pause
            raise
        except asyncio.CancelledError:
            # Другая модель ответила раньше. Если эта молчала долго, в следующий раз начнём не с неё.
            if time.monotonic() - started >= NEXT_SEC:
                logger.warning(f"AI {model}: no answer in {time.monotonic() - started:.0f} s")
                self._paused[model] = time.monotonic() + OVERLOAD_PAUSE_SEC
            raise
        logger.info(f"AI answered: {model}, {time.monotonic() - started:.1f} s")
        return answer

    async def _request(self, model: str, session: aiohttp.ClientSession, system: str, prompt: str) -> str:
        user = {"role": "user", "content": prompt}
        if self.provider.name == CLAUDE.name:
            path, body = "/messages", {"max_tokens": 16000, "system": system, "messages": [user]}
        else:
            path = "/chat/completions"
            # Меньше размышлений — быстрее ответ, для вопросов в чате этого хватает.
            effort = "minimal" if model in self.provider.spare else "low"
            body = {"reasoning_effort": effort, "messages": [{"role": "system", "content": system}, user]}
        # Перенаправления выключены, чтобы ключ не ушёл на другой адрес.
        try:
            async with session.post(
                self.provider.url + path, json={"model": model, **body}, allow_redirects=False,
            ) as response:
                if response.status != 200:
                    error = self._refusal(response.status, await response.text(), model)
                    if response.status == 429:
                        raise _ModelUnavailable(error, LIMIT_PAUSE_SEC)
                    if response.status in (404, 408) or response.status >= 500:
                        raise _ModelUnavailable(error)
                    raise error
                data = await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:  # ValueError: вместо JSON пришла страница
            logger.error(f"AI {model} failed: {type(e).__name__}")
            raise _ModelUnavailable(AIError("ИИ не ответил. Попробуйте ещё раз.")) from e
        if self.provider.name == CLAUDE.name:
            answer = "".join(block.get("text") or "" for block in data.get("content") or [])
        else:
            answer = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        if not plain_text(answer):
            raise AIError("ИИ не стал отвечать на это. Попробуйте спросить иначе.")
        return plain_text(answer)

    def _refusal(self, status: int, body: str, model: str = "") -> AIError:
        # В отказе может быть кусок ключа, поэтому для чужих ключей пишем в журнал только код.
        logger.error(f"AI {self.provider.name} {model} {status}{'' if self.own else ': ' + ' '.join(body.split())[:300]}")
        name, body = self.provider.name, body.lower()
        if any(word in body for word in ("location is not supported", "country", "territory")):
            return AIError(f"{name} не работает в стране, где запущен бот.")
        if status == 402 or status in (400, 403, 429) and any(
            word in body for word in ("credit", "balance", "billing", "budget", "spend", "usage limit")
        ):
            return AIError(f"На ключе {name} кончились деньги или лимит трат." if self.own else "ИИ сейчас недоступен.")
        if status == 401 or status in (400, 403) and "api key" in body:
            if self.own:
                return AIError(f"{name} не принял ключ. Проверьте, что он скопирован целиком и не удалён.", "aikey")
            return AIError("Google не принял общий ключ. Владельцу бота нужно проверить GEMINI_API_KEY.")
        if status == 429:
            return AIError(
                f"На ключе {name} кончился лимит запросов. Попробуйте позже." if self.own else
                "Общий лимит ИИ сейчас исчерпан. Попробуйте через минуту, а если не поможет, то завтра или со своим ключом.",
                "" if self.own else "aikey",
            )
        if status == 404:
            return AIError(f"Ключу {name} недоступна модель {model}.")
        if status == 408 or status >= 500:
            return AIError(f"{name} сейчас не отвечает. Попробуйте позже.")
        return AIError(f"{name} отклонил запрос.")


class _ModelUnavailable(Exception):
    """Эта модель сейчас не ответит, но может ответить следующая."""

    def __init__(self, error: AIError, pause: int = OVERLOAD_PAUSE_SEC):
        super().__init__(str(error))
        self.error, self.pause = error, pause


async def _cancel(tasks: list[asyncio.Task]):
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
