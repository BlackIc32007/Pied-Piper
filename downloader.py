"""
downloader.py — Универсальный фолбэк-загрузчик видео по ссылке.

Используется как ПОСЛЕДНИЙ УРОВЕНЬ защиты в platform_router.download_video(),
когда платформенные коллекторы (collector.py, collector_instagram.py) исчерпали
свои попытки.

Цепочка попыток:
  1. yt-dlp Python API (yt_dlp.YoutubeDL) — поддерживает 1000+ сайтов,
     в т.ч. TikTok, Instagram, YouTube, Twitter/X, Facebook, Reddit, VK.
  2. tikwm — специфичный публичный API для TikTok без водяного знака
     (только если платформа определена как TikTok).

Отличие от subprocess-вызовов в collector.py:
  - Использует Python API yt-dlp напрямую, что даёт доступ к info-объекту
    и не зависит от особенностей subprocess в asyncio/uvicorn окружении.
  - Является аварийным фолбэком, а не основным путём скачивания,
    поэтому не дублирует логику cookie/impersonate из collector.py.
"""

import logging
import os
import re
import tempfile

import requests
import yt_dlp

logger = logging.getLogger("downloader")

SUPPORTED_DOMAINS = [
    "tiktok.com", "instagram.com", "youtube.com", "youtu.be",
    "twitter.com", "x.com", "facebook.com", "fb.watch",
    "reddit.com", "vk.com", "ok.ru", "likee.com",
]

_URL_RE = re.compile(
    r'^https?://'
    r'(?:(?:[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?\.)+[A-Z]{2,6}\.?|'
    r'localhost|\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})'
    r'(?::\d+)?'
    r'(?:/?|[/?]\S+)$', re.IGNORECASE
)


def is_valid_url(url: str) -> bool:
    return bool(_URL_RE.match(url))


def detect_platform(url: str) -> str:
    url_lower = url.lower()
    if "tiktok.com" in url_lower:
        return "tiktok"
    if "instagram.com" in url_lower:
        return "instagram"
    if "youtube.com" in url_lower or "youtu.be" in url_lower:
        return "youtube"
    if "twitter.com" in url_lower or "x.com" in url_lower:
        return "twitter"
    if "facebook.com" in url_lower or "fb.watch" in url_lower:
        return "facebook"
    return "unknown"


def _download_ytdlp(url: str, output_path: str, cookiefile: str | None = None) -> str:
    """
    Скачивает через Python API yt-dlp (не subprocess).
    cookiefile — путь к cookies.txt; берётся из YTDLP_COOKIES_FILE если не передан явно.
    """
    if cookiefile is None:
        cookiefile = os.getenv("YTDLP_COOKIES_FILE")

    ydl_opts = {
        "outtmpl": output_path,
        "format": "best[ext=mp4][filesize<50M]/best[filesize<50M]/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "max_filesize": 50 * 1024 * 1024,  # 50 MB — лимит Gemini Files API
    }
    if cookiefile and os.path.exists(cookiefile):
        ydl_opts["cookiefile"] = cookiefile

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        final_path = ydl.prepare_filename(info)
        # yt-dlp может добавить расширение к шаблону имени
        if not os.path.exists(final_path) and os.path.exists(output_path):
            final_path = output_path
    return final_path


def _download_tikwm(url: str, output_path: str) -> str:
    """
    Фолбэк для TikTok: публичный сервис tikwm.com.
    Возвращает mp4 без водяного знака без авторизации.
    """
    api_url = "https://www.tikwm.com/api/"
    resp = requests.post(api_url, data={"url": url, "hd": 1}, timeout=20)
    resp.raise_for_status()
    data = resp.json()

    if data.get("code") != 0:
        raise RuntimeError(f"tikwm API error: {data.get('msg', 'unknown')}")

    video_dl_url = data["data"].get("hdplay") or data["data"]["play"]
    video_bytes = requests.get(video_dl_url, timeout=60).content

    with open(output_path, "wb") as f:
        f.write(video_bytes)

    return output_path


def download_video_universal(url: str, output_path: str | None = None,
                              cookiefile: str | None = None) -> tuple[str, str]:
    """
    Универсальное скачивание видео: yt-dlp Python API → tikwm (для TikTok).

    Параметры:
        url         — ссылка на видео
        output_path — путь для сохранения; если None, создаётся временный файл
                      (вызывающий код отвечает за удаление)
        cookiefile  — явный путь к cookies.txt; если None, берётся из env

    Возвращает: (путь_к_файлу, платформа)
    Бросает: ValueError при невалидном URL, RuntimeError если всё упало.
    """
    if not is_valid_url(url):
        raise ValueError(f"Некорректная ссылка: {url}")

    platform = detect_platform(url)
    owns_tmp = output_path is None

    if owns_tmp:
        fd, output_path = tempfile.mkstemp(suffix=".mp4")
        os.close(fd)

    errors: list[str] = []

    # Попытка 1: yt-dlp Python API
    try:
        final_path = _download_ytdlp(url, output_path, cookiefile)
        if os.path.exists(final_path) and os.path.getsize(final_path) > 1024:
            return final_path, platform
        errors.append("yt-dlp (python api): файл пустой или не создан")
    except Exception as e:
        errors.append(f"yt-dlp (python api): {e}")
        logger.debug(f"downloader: yt-dlp упал для {url}: {e}")

    # Попытка 2: tikwm (только TikTok)
    if platform == "tiktok":
        try:
            final_path = _download_tikwm(url, output_path)
            if os.path.exists(final_path) and os.path.getsize(final_path) > 1024:
                return final_path, platform
            errors.append("tikwm: файл пустой")
        except Exception as e:
            errors.append(f"tikwm: {e}")
            logger.debug(f"downloader: tikwm упал для {url}: {e}")

    # Всё упало — убираем временный файл если создавали сами
    if owns_tmp and os.path.exists(output_path):
        os.remove(output_path)

    raise RuntimeError(
        f"downloader: не удалось скачать {url}.\n" + "\n".join(errors)
    )