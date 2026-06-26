"""
Общие утилиты для скачивания видео через yt-dlp, переиспользуемые
разными платформенными коллекторами (TikTok, Instagram, ...).

Вынесены из collector.py, чтобы при добавлении Instagram не дублировать
классификацию ошибок, очистку частичных файлов и проверку длительности.
"""
import logging
import subprocess
from pathlib import Path

logger = logging.getLogger("download_utils")

DOWNLOAD_TIMEOUT_SEC = 120
MIN_VALID_VIDEO_DURATION_SEC = 3.0


class DownloadFailedError(RuntimeError):
    def __init__(self, reason: str, message: str):
        self.reason = reason  # машиночитаемая категория, см. classify_failure
        super().__init__(message)


def run_ytdlp(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=DOWNLOAD_TIMEOUT_SEC,
    )


def classify_failure(stderr: str) -> str:
    """
    Различает причины отказа yt-dlp, чтобы не сваливать всё в один
    generic-реазон. Общие для TikTok/Instagram категории + специфичные
    для Instagram добавляются через extra_patterns.
    """
    lowered = stderr.lower()
    if "log in for access" in lowered or "login required" in lowered:
        return "login_required"
    if "rate-limit" in lowered or "429" in lowered or "wait a few minutes" in lowered:
        return "rate_limited"
    if "private" in lowered and ("account" in lowered or "profile" in lowered):
        return "private_account"
    if "captcha" in lowered or "checkpoint" in lowered or "challenge" in lowered:
        return "captcha_or_checkpoint"
    if "unable to extract" in lowered or "rehydration" in lowered or "sharedData" in lowered:
        return "extractor_or_session_invalid"
    if "does not exist" in lowered or "not found" in lowered:
        return "not_found"
    return "unknown"


def cleanup_partial(download_dir: Path, video_id: str) -> None:
    for partial in download_dir.glob(f"{video_id}.*"):
        try:
            partial.unlink()
            logger.debug(f"Удалён частичный файл: {partial}")
        except Exception:
            pass


def probe_duration_seconds(file_path: str) -> float | None:
    """Возвращает длительность видео в секундах через ffprobe, либо None при ошибке."""
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                file_path,
            ],
            capture_output=True, text=True, timeout=15,
        )
        return float(result.stdout.strip())
    except Exception as e:
        logger.debug(f"Не удалось получить длительность через ffprobe: {e}")
        return None


def validate_downloaded_file(file_path: Path) -> None:
    """
    Общая постпроверка после скачивания: файл существует, не пустой,
    и не короче минимально валидной длительности (отсекает превью-сегменты).
    Бросает DownloadFailedError при провале проверки.
    """
    if not file_path.exists() or file_path.stat().st_size == 0:
        raise DownloadFailedError(
            "empty_file", f"Файл {file_path.name} пуст или отсутствует после скачивания"
        )

    duration = probe_duration_seconds(str(file_path))
    if duration is not None and duration < MIN_VALID_VIDEO_DURATION_SEC:
        file_path.unlink(missing_ok=True)
        raise DownloadFailedError(
            "too_short",
            f"Скачанный файл подозрительно короткий ({duration:.1f}с) — "
            f"вероятно, неполный сегмент, а не полное видео",
        )
