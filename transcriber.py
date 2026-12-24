"""Расшифровка аудио в текст.

Два варианта:
* внешний сервис с API в формате OpenAI (по умолчанию Groq), если задан ключ;
* модель Whisper на самом сервере, если установлен пакет faster-whisper.
"""
import asyncio
import importlib.util
import logging
import os
import shutil
import tempfile
from typing import Union

import aiohttp

logger = logging.getLogger(__name__)

API_FORMATS = {"flac", "mp3", "mp4", "mpeg", "mpga", "m4a", "ogg", "wav", "webm"}


class TranscriptionError(Exception):
    """Текст ошибки показывается пользователю."""


class Transcriber:
    def __init__(self, api_key: str = "", api_url: str = "", model: str = "", local_model: str = ""):
        self.api_key = api_key
        self.api_url = (api_url or "https://api.groq.com/openai/v1").rstrip("/")
        self.model = model or "whisper-large-v3-turbo"
        self.local_model = local_model or "base"
        self._whisper = None
        self._lock = asyncio.Semaphore(2 if api_key else 1)

    @property
    def mode(self) -> Union[str, None]:
        if self.api_key:
            return "api"
        return "local" if importlib.util.find_spec("faster_whisper") else None

    async def transcribe(self, path: str, file_name: str) -> str:
        """file_name нужен для расширения: у скачанных файлов его в пути нет."""
        if not self.mode:
            raise TranscriptionError("Расшифровка не настроена на этом сервере.")
        async with self._lock:
            try:
                if self.mode == "api":
                    text = await self._via_api(path, file_name)
                else:
                    text = await asyncio.to_thread(self._via_local, path)
            except TranscriptionError:
                raise
            except Exception as e:
                logger.error(f"Transcription failed: {type(e).__name__}: {e}")
                raise TranscriptionError("Не получилось расшифровать. Попробуйте ещё раз позже.") from e
        if not text.strip():
            raise TranscriptionError("Речь не распознана.")
        return text.strip()

    async def _via_api(self, path: str, file_name: str) -> str:
        ext = os.path.splitext(file_name)[1].lstrip(".").lower()
        ext = {"oga": "ogg", "opus": "ogg"}.get(ext, ext)  # тот же контейнер, другое имя
        with tempfile.TemporaryDirectory() as folder:
            if ext not in API_FORMATS:
                path, ext = await self._convert(path, folder), "ogg"
            with open(path, "rb") as file:
                form = aiohttp.FormData()
                form.add_field("file", file, filename=f"audio.{ext}")
                form.add_field("model", self.model)
                form.add_field("response_format", "json")
                timeout = aiohttp.ClientTimeout(total=180)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.post(
                        f"{self.api_url}/audio/transcriptions", data=form,
                        headers={"Authorization": f"Bearer {self.api_key}"},
                    ) as response:
                        if response.status == 200:
                            return (await response.json())["text"]
                        logger.error(f"Transcription API {response.status}: {(await response.text())[:300]}")
        if response.status == 429:
            raise TranscriptionError("Лимит распознавания исчерпан, попробуйте позже.")
        if response.status in (401, 403):
            raise TranscriptionError("Сервис распознавания отклонил ключ. Проверьте TRANSCRIBE_API_KEY.")
        raise TranscriptionError("Сервис распознавания не смог обработать этот файл.")

    @staticmethod
    async def _convert(path: str, folder: str) -> str:
        if not shutil.which("ffmpeg"):
            raise TranscriptionError("Этот формат аудио не поддерживается.")
        target = os.path.join(folder, "audio.ogg")
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-v", "error", "-y", "-i", path, "-vn", "-ac", "1", "-ar", "16000",
            "-c:a", "libopus", "-b:a", "32k", target,
            stdin=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(proc.wait(), 120)
        finally:
            if proc.returncode is None:
                proc.kill()
        if proc.returncode != 0:
            raise TranscriptionError("В этом файле нет звука, который можно распознать.")
        return target

    def _via_local(self, path: str) -> str:
        from faster_whisper import WhisperModel
        if self._whisper is None:
            logger.info(f"Loading local Whisper model '{self.local_model}'...")
            self._whisper = WhisperModel(self.local_model, device="cpu", compute_type="int8")
        segments, _ = self._whisper.transcribe(path, vad_filter=True)
        return " ".join(segment.text.strip() for segment in segments)
