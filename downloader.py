"""Скачивание видео по ссылке через yt-dlp.

yt-dlp запускается отдельным процессом: его память освобождается сразу после
загрузки, а зависшую загрузку можно оборвать.
"""
import asyncio
import json
import logging
import os
import shutil
import sys
from dataclasses import dataclass
from typing import Union

logger = logging.getLogger(__name__)

MAX_BYTES = 49 * 1024 * 1024  # Telegram принимает от ботов файлы до 50 МБ
MAX_DURATION_SEC = 2 * 60 * 60
TIMEOUT_SEC = int(os.getenv("VIDEO_TIMEOUT_SEC", "300"))


class DownloadError(Exception):
    """Текст ошибки показывается пользователю."""


@dataclass
class Video:
    path: str
    title: str
    duration: Union[int, None]
    width: Union[int, None]
    height: Union[int, None]


def build_command(url: str, folder: str) -> list[str]:
    small = "[filesize<?40M][filesize_approx<?40M]"
    if shutil.which("ffmpeg"):
        # Сначала варианты с известным размером: у потоковых он не указан, и yt-dlp
        # взял бы слишком большой файл вместо качества пониже.
        formats = (
            "bv*[filesize<37M]+ba[filesize<11M]/bv*[filesize<24M]+ba[filesize<24M]/b[filesize<48M]"
            f"/bv*{small}+ba[filesize<?9M]/b{small}/b"
        )
    else:  # без ffmpeg дорожки не склеить, берём готовый файл
        formats = f"b[ext=mp4][filesize<48M]/b[ext=mp4]{small}/b{small}/b"
    return [
        sys.executable, "-m", "yt_dlp",
        "--ignore-config", "--no-cache-dir", "--no-warnings", "--no-progress",
        # Только известные сайты. Универсальный загрузчик открыл бы любой адрес,
        # в том числе внутренней сети сервера.
        "--ies", "default,-generic",
        "--no-playlist", "--playlist-items", "1",
        "--match-filters", f"!is_live & duration<=?{MAX_DURATION_SEC}",
        "--max-filesize", str(MAX_BYTES),
        "--js-runtimes", "deno", "--js-runtimes", "node",
        "--socket-timeout", "20", "--retries", "3",
        "-f", formats,
        "-S", "res:720,vcodec:h264,acodec:aac,ext:mp4:m4a",
        "--merge-output-format", "mp4",
        "-o", os.path.join(folder, "video.%(ext)s"),
        "--print", "after_move:%(.{title,duration,width,height,filepath})j",
        "--", url,
    ]


def explain(stderr: str, stdout: str = "") -> str:
    text = f"{stderr}\n{stdout}".lower()
    if "no suitable extractor" in text or "unsupported url" in text:
        return "С этого сайта я скачивать не умею."
    if "max-filesize" in text:
        return "Видео больше 50 МБ — Telegram не разрешает ботам отправлять такие файлы."
    if "does not pass filter" in text:
        return "Прямые эфиры и видео длиннее двух часов я не скачиваю."
    if any(s in text for s in ("sign in", "log in", "login", "cookies", "not a bot")):
        return "Сайт не отдаёт это видео без входа в аккаунт."
    if "private" in text:
        return "Это закрытое видео."
    if "available in your country" in text or "geo restrict" in text or "geo-restrict" in text:
        return "Видео недоступно в стране, где стоит сервер бота."
    if "no video" in text:
        return "По этой ссылке нет видео."
    return "Не получилось скачать. Возможно, видео удалено или сайт изменился."


def _folder_size(folder: str) -> int:
    total = 0
    for entry in os.scandir(folder):
        try:
            total += entry.stat().st_size
        except FileNotFoundError:  # временный файл уже переименован
            pass
    return total


async def download(url: str, folder: str) -> Video:
    proc = await asyncio.create_subprocess_exec(
        *build_command(url, folder),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    output = asyncio.ensure_future(proc.communicate())
    deadline = asyncio.get_running_loop().time() + TIMEOUT_SEC
    try:
        while True:
            done, _ = await asyncio.wait({output}, timeout=1)
            if done:
                break
            if asyncio.get_running_loop().time() > deadline:
                raise DownloadError("Скачивание заняло слишком много времени.")
            # У потоковых форматов размер заранее неизвестен, поэтому следим за диском.
            # Двойной запас: при склейке рядом лежат исходники и результат.
            if _folder_size(folder) > MAX_BYTES * 2.5:
                raise DownloadError(explain("max-filesize"))
    finally:
        if proc.returncode is None:
            proc.kill()
            await asyncio.wait({output})

    stdout, stderr = (part.decode(errors="replace") for part in output.result())
    info = next((json.loads(line) for line in stdout.splitlines() if line.startswith("{")), None)
    if not info or not os.path.exists(info.get("filepath") or ""):
        logger.warning(f"yt-dlp failed (code {proc.returncode}): {stderr.strip()[-500:]}")
        raise DownloadError(explain(stderr, stdout))
    if os.path.getsize(info["filepath"]) > MAX_BYTES:
        raise DownloadError(explain("max-filesize"))
    duration = info.get("duration")
    return Video(
        path=info["filepath"], title=info.get("title") or "Видео",
        duration=int(duration) if duration else None,
        width=info.get("width"), height=info.get("height"),
    )
