"""
Сборщик видео (Reels) с Instagram.

ВАЖНО про техническую реальность:
- У Instagram нет открытого, доступного без партнёрства API для чтения
  чужих публичных хэштег-/аккаунт-страниц (Graph API требует Business/Creator
  аккаунт + права, которые на хакатоне не выдадут за 5 минут).
- В отличие от TikTok, анонимный HTTP-запрос к странице хэштега/аккаунта
  Instagram почти всегда возвращает либо урезанный HTML без embedded JSON,
  либо редирект на логин/checkpoint. Поэтому здесь НЕТ "лёгкого" анонимного
  discovery-пути, как был для TikTok (requests + regex) — он не работает
  стабильно даже как попытка.
- Вместо этого используем yt-dlp с встроенными экстракторами
  "instagram:tag" (поиск по хэштегу) и "instagram:user" (видео аккаунта)
  через --flat-playlist + --cookies. yt-dlp инкапсулирует логику запроса
  к internal API Instagram и переживает мелкие изменения вёрстки лучше,
  чем самописный regex.
- Эти экстракторы ТРЕБУЮТ авторизованную сессию (--cookies файл из
  реального залогиненного браузера) почти всегда — даже для технически
  публичных страниц. Без кук discovery, как правило, упадёт с
  login_required. Это сознательное архитектурное решение (см. обсуждение
  с командой), а не временная заглушка.
- DOWNLOAD (скачивание уже известного Reels по прямой ссылке) использует
  тот же экстрактор yt-dlp "instagram" и тоже принимает --cookies — без
  кук скачивание иногда проходит для полностью открытых роликов, но
  Instagram может в любой момент потребовать сессию и для этого, поэтому
  куки передаются всегда, если заданы (та же переменная окружения, что и
  для discovery: YTDLP_COOKIES_FILE).
- MANUAL FALLBACK: discover_manual_urls() — как и в TikTok-коллекторе,
  позволяет подмешать заранее подготовленный список ссылок на демо, если
  live discovery откажет (просрочены куки, checkpoint и т.п.).

Формат video_id единый для всей системы: "instagram_<shortcode>",
где shortcode — короткий код Reels из URL (.../reel/<shortcode>/).
"""
import json
import logging
import os
import re
from pathlib import Path

from dotenv import load_dotenv

import database as db
from download_utils import (
    DownloadFailedError,
    classify_failure,
    cleanup_partial,
    run_ytdlp,
    validate_downloaded_file,
)
from ws_manager import manager as ws_manager

load_dotenv()

logger = logging.getLogger("collector_instagram")

DOWNLOAD_DIR = Path(__file__).parent / "downloads"
DOWNLOAD_DIR.mkdir(exist_ok=True)

DISCOVERY_TIMEOUT_SEC = 60

SHORTCODE_RE = re.compile(r"instagram\.com/(?:reel|reels|p)/([A-Za-z0-9_-]+)")


def _cookies_file() -> str | None:
    # Сначала ищем Instagram-специфичный файл кук, затем общий фолбэк
    for env_var in ("INST_COOKIES_FILE", "YTDLP_COOKIES_FILE"):
        path = os.getenv(env_var)
        if path and os.path.exists(path):
            return path
    return None


def _extract_shortcode(url: str) -> str | None:
    m = SHORTCODE_RE.search(url)
    return m.group(1) if m else None


def _run_discovery_ytdlp(url: str) -> list[dict]:
    """
    Общая обвязка для discover_by_hashtag/discover_by_account: запускает
    yt-dlp в режиме --flat-playlist -J (вывод метаданных в JSON без
    скачивания самого видео) и парсит список entries.

    Возвращает [] при любой ошибке — discovery не должен ронять весь
    поллинг-цикл, только залогировать причину.
    """
    cmd = [
        "yt-dlp",
        url,
        "--flat-playlist",
        "-J",  # дамп метаданных плейлиста в JSON, без скачивания видео
        "--no-warnings",
        "--playlist-end", "30",
    ]
    cookies = _cookies_file()
    if cookies:
        cmd += ["--cookies", cookies]
    else:
        logger.warning(
            "YTDLP_COOKIES_FILE не задан — discovery Instagram почти "
            "наверняка упадёт с login_required."
        )

    try:
        result = run_ytdlp_with_timeout(cmd, DISCOVERY_TIMEOUT_SEC)
    except Exception as e:
        logger.warning(f"yt-dlp discovery не выполнился: {e}")
        return []

    if result.returncode != 0:
        reason = classify_failure(result.stderr)
        logger.warning(
            f"Instagram discovery упал для {url} (причина: {reason}). "
            f"STDERR: {result.stderr.strip()[:500]}"
        )
        return []

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        logger.warning(f"Не удалось разобрать JSON discovery для {url}: {e}")
        return []

    entries = data.get("entries") or []
    return entries


def run_ytdlp_with_timeout(cmd: list[str], timeout_sec: int):
    """Локальная обёртка с произвольным таймаутом (для discovery он короче, чем для download)."""
    import subprocess
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec)


def discover_by_hashtag(hashtag: str, max_items: int = 15) -> list[dict]:
    """
    Возвращает список {video_id, url, author, caption} для заданного хэштега
    Instagram через экстрактор yt-dlp "instagram:tag".

    Требует валидные куки (YTDLP_COOKIES_FILE) почти во всех случаях —
    см. модульный docstring. При их отсутствии или истечении вернёт [].
    """
    hashtag = hashtag.lstrip("#").strip()
    url = f"https://www.instagram.com/explore/tags/{hashtag}/"
    entries = _run_discovery_ytdlp(url)

    results = []
    for entry in entries[:max_items]:
        try:
            entry_url = entry.get("url") or entry.get("webpage_url")
            if not entry_url:
                continue
            shortcode = _extract_shortcode(entry_url) or entry.get("id")
            if not shortcode:
                continue
            author = entry.get("uploader") or entry.get("uploader_id") or "unknown"
            caption = entry.get("description") or entry.get("title") or ""
            results.append({
                "video_id": f"instagram_{shortcode}",
                "url": f"https://www.instagram.com/reel/{shortcode}/",
                "author": author,
                "caption": caption,
            })
        except (KeyError, TypeError):
            continue

    if not results and entries:
        logger.warning(
            f"Instagram discovery по #{hashtag}: yt-dlp вернул {len(entries)} "
            f"записей, но ни одна не распарсилась в video_id/url — возможно, "
            f"изменился формат entries."
        )

    return results


def discover_by_account(username: str, max_items: int = 15) -> list[dict]:
    """
    Аналог discover_by_hashtag, но для ленты конкретного аккаунта,
    через экстрактор yt-dlp "instagram:user".
    """
    username = username.lstrip("@").strip()
    url = f"https://www.instagram.com/{username}/reels/"
    entries = _run_discovery_ytdlp(url)

    results = []
    for entry in entries[:max_items]:
        try:
            entry_url = entry.get("url") or entry.get("webpage_url")
            if not entry_url:
                continue
            shortcode = _extract_shortcode(entry_url) or entry.get("id")
            if not shortcode:
                continue
            caption = entry.get("description") or entry.get("title") or ""
            results.append({
                "video_id": f"instagram_{shortcode}",
                "url": f"https://www.instagram.com/reel/{shortcode}/",
                "author": username,
                "caption": caption,
            })
        except (KeyError, TypeError):
            continue

    if not results and entries:
        logger.warning(
            f"Instagram discovery по @{username}: yt-dlp вернул {len(entries)} "
            f"записей, но ни одна не распарсилась в video_id/url."
        )

    return results


def discover_manual_urls(urls: list[str]) -> list[dict]:
    """
    Аварийный/демонстрационный режим: список готовых ссылок на Reels,
    которые точно попытаются скачаться через yt-dlp, без зависимости от
    live discovery (куки могли протухнуть прямо на сцене).
    """
    results = []
    for url in urls:
        shortcode = _extract_shortcode(url)
        video_id = f"instagram_{shortcode}" if shortcode else f"instagram_manual_{abs(hash(url))}"
        results.append({
            "video_id": video_id,
            "url": url,
            "author": "manual",
            "caption": "",
        })
    return results


def download_video(url: str, video_id: str) -> str:
    """
    Скачивает Reels по прямой ссылке через yt-dlp.

    Куки передаются всегда, если YTDLP_COOKIES_FILE задан: для полностью
    открытых роликов скачивание иногда проходит и без них, но Instagram
    может потребовать сессию в любой момент, так что попытка без кук как
    отдельный шаг здесь не имеет смысла — в отличие от TikTok, где
    анонимный путь являлся основным.

    Бросает DownloadFailedError с .reason для UI/логов:
      login_required / rate_limited / private_account / captcha_or_checkpoint /
      extractor_or_session_invalid / not_found / unknown
    """
    output_template = str(DOWNLOAD_DIR / f"{video_id}.%(ext)s")

    cmd = [
        "yt-dlp",
        url,
        "-o", output_template,
        "-f", "mp4/best",
        "--no-warnings",
        "--no-progress",
        "--retries", "3",
    ]

    cookies = _cookies_file()
    if cookies:
        cmd += ["--cookies", cookies]
    else:
        logger.warning(
            f"{video_id}: YTDLP_COOKIES_FILE не задан — попытка скачать "
            f"без сессии (сработает только для полностью открытых Reels)."
        )

    result = run_ytdlp(cmd)

    if result.returncode != 0:
        error_msg = result.stderr.strip()[:500]
        reason = classify_failure(error_msg)
        cleanup_partial(DOWNLOAD_DIR, video_id)
        logger.error(
            f"Скачивание Instagram-видео не удалось для {video_id} "
            f"(причина: {reason}). STDERR: {error_msg}"
        )
        raise DownloadFailedError(
            reason, f"yt-dlp не смог скачать Instagram-видео ({reason}): {error_msg}"
        )

    matches = list(DOWNLOAD_DIR.glob(f"{video_id}.*"))
    if not matches:
        raise DownloadFailedError(
            "unknown",
            f"yt-dlp завершился без ошибки, но файл для {video_id} не найден",
        )

    output_path = matches[0]
    validate_downloaded_file(output_path)
    return str(output_path)


def poll_sources(hashtags: list[str], accounts: list[str],
                  manual_urls: list[str] = None) -> int:
    """
    Один проход поллинга Instagram: обходит все источники, добавляет новые
    видео в БД со статусом 'discovered'. Возвращает количество вновь
    найденных видео. Сигнатура и поведение зеркалят collector.poll_sources
    (TikTok), чтобы вызывающий код мог обращаться с обеими платформами
    одинаково.
    """
    found_items = []

    for tag in hashtags:
        try:
            found_items.extend(
                [{**item, "source_query": f"#{tag}"} for item in discover_by_hashtag(tag)]
            )
        except Exception as e:
            logger.error(f"Ошибка при опросе хэштега #{tag} (Instagram): {e}")

    for acc in accounts:
        try:
            found_items.extend(
                [{**item, "source_query": f"@{acc}"} for item in discover_by_account(acc)]
            )
        except Exception as e:
            logger.error(f"Ошибка при опросе аккаунта @{acc} (Instagram): {e}")

    if manual_urls:
        found_items.extend(
            [{**item, "source_query": "manual"} for item in discover_manual_urls(manual_urls)]
        )

    new_count = 0
    for item in found_items:
        is_new = db.upsert_discovered_video(
            video_id=item["video_id"],
            platform="instagram",
            url=item["url"],
            source_query=item["source_query"],
            author=item.get("author", ""),
            caption=item.get("caption", ""),
        )
        if is_new:
            new_count += 1
            try:
                ws_manager.push_event("video_discovered", {
                    "video_id": item["video_id"],
                    "url": item["url"],
                    "author": item.get("author", ""),
                    "caption": item.get("caption", ""),
                    "source_query": item["source_query"],
                })
            except Exception as e:
                logger.debug(f"Не удалось отправить WS-событие discovery (Instagram): {e}")

    return new_count