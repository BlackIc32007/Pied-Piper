"""
Платформенный роутер: единая точка входа для multi-platform мониторинга
(TikTok, Instagram, ...). main.py и фоновый поллер должны использовать
ЭТОТ модуль, а не дёргать collector.py / collector_instagram.py напрямую,
чтобы не дублировать ветвление "если platform == ...".

Добавление новой платформы в будущем = новый модуль с тем же интерфейсом
(discover_by_hashtag, discover_by_account, discover_manual_urls,
download_video, poll_sources) + одна строка в PLATFORMS.

Цепочка скачивания (download_video):
  1. Платформенный коллектор (collector.py / collector_instagram.py)
     — со всеми своими попытками (куки, impersonate, Playwright).
  2. Универсальный фолбэк через downloader.py (yt-dlp Python API + tikwm)
     — срабатывает только если платформенный коллектор бросил исключение.
     Использует тот же output_path, чтобы worker не менял логику.
"""
import logging
from pathlib import Path

import collector as tiktok
import collector_instagram as instagram
from download_utils import DownloadFailedError  # noqa: F401  (реэкспорт для main.py)
import downloader

logger = logging.getLogger("platform_router")

PLATFORMS = {
    "tiktok": tiktok,
    "instagram": instagram,
}


def detect_platform(url: str) -> str | None:
    """Определяет платформу по URL — нужно для ручных ссылок без явного указания платформы."""
    u = url.lower()
    if "tiktok.com" in u or "vm.tiktok" in u or "vt.tiktok" in u:
        return "tiktok"
    if "instagram.com" in u or "instagr.am" in u:
        return "instagram"
    return None


def poll_all_sources(sources: dict) -> int:
    """
    Запускает poll_sources для каждой платформы, перечисленной в sources.

    sources ожидается в формате:
    {
        "tiktok": {"hashtags": [...], "accounts": [...], "manual_urls": [...]},
        "instagram": {"hashtags": [...], "accounts": [...], "manual_urls": [...]},
    }

    Возвращает суммарное количество новых видео по всем платформам.
    Ошибка одной платформы не должна останавливать другую.
    """
    total_new = 0
    for platform_name, module in PLATFORMS.items():
        cfg = sources.get(platform_name) or {}
        hashtags = cfg.get("hashtags", [])
        accounts = cfg.get("accounts", [])
        manual_urls = cfg.get("manual_urls", [])

        if not (hashtags or accounts or manual_urls):
            continue

        try:
            new_count = module.poll_sources(
                hashtags=hashtags, accounts=accounts, manual_urls=manual_urls
            )
            total_new += new_count
        except Exception as e:
            logger.error(f"Ошибка поллинга платформы '{platform_name}': {e}")

    return total_new


def split_manual_urls_by_platform(urls: list[str]) -> dict[str, list[str]]:
    """
    Раскладывает общий список ручных ссылок по платформам, определяя её
    по самому URL. Ссылки с нераспознанной платформой отбрасываются с
    предупреждением в лог.
    """
    buckets: dict[str, list[str]] = {name: [] for name in PLATFORMS}
    for url in urls:
        platform = detect_platform(url)
        if platform is None:
            logger.warning(f"Не удалось определить платформу для ручной ссылки: {url}")
            continue
        buckets[platform].append(url)
    return buckets


def download_video(platform: str, url: str, video_id: str) -> str:
    """
    Скачивает видео, делегируя платформенному коллектору.

    Если коллектор исчерпал все свои попытки (бросил любое исключение),
    запускается универсальный фолбэк через downloader.py:
      - yt-dlp Python API (не subprocess — иной путь, другие шансы на успех)
      - tikwm (для TikTok — публичный API без водяного знака)

    Если и фолбэк не помог — пробрасывает DownloadFailedError с reason
    'universal_fallback_failed', чтобы worker мог отличить его от других причин.

    Временный файл НЕ создаётся: фолбэк пишет в тот же путь в downloads/,
    что и платформенный коллектор, поэтому worker не меняет своей логики.
    """
    module = PLATFORMS.get(platform)
    if module is None:
        raise DownloadFailedError("unknown_platform", f"Неизвестная платформа: {platform}")

    # Валидация URL до любых попыток скачивания
    if not downloader.is_valid_url(url):
        raise DownloadFailedError("invalid_url", f"Некорректная ссылка: {url}")

    # --- Уровень 1: платформенный коллектор (subprocess yt-dlp + Playwright) ---
    primary_error: Exception | None = None
    try:
        return module.download_video(url, video_id)
    except Exception as e:
        primary_error = e
        logger.warning(
            f"Платформенный коллектор не справился с {video_id} ({e}). "
            f"Запускаем универсальный фолбэк (downloader)."
        )

    # --- Уровень 2: универсальный фолбэк (yt-dlp Python API + tikwm) ---
    # Пишем в downloads/ с тем же video_id — worker найдёт файл без изменений.
    downloads_dir = Path(__file__).parent / "downloads"
    downloads_dir.mkdir(exist_ok=True)
    output_path = str(downloads_dir / f"{video_id}.mp4")

    try:
        final_path, detected_platform = downloader.download_video_universal(
            url=url,
            output_path=output_path,
        )
        logger.info(
            f"Универсальный фолбэк успешно скачал {video_id} "
            f"(платформа: {detected_platform}, путь: {final_path})"
        )
        return final_path
    except Exception as fallback_error:
        logger.error(
            f"Универсальный фолбэк также не справился с {video_id}: {fallback_error}. "
            f"Первичная ошибка была: {primary_error}"
        )
        raise DownloadFailedError(
            "universal_fallback_failed",
            f"Все методы скачивания исчерпаны для {video_id}. "
            f"Платформенный коллектор: {primary_error}. "
            f"Универсальный фолбэк: {fallback_error}",
        )