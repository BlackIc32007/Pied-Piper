"""
Воркер: разбирает очередь видео из БД и прогоняет их через пайплайн анализа.

Жизненный цикл одного видео:
    discovered -> downloading -> downloaded -> analyzing -> done | error

Ключевые исправления по сравнению с оригиналом:
- Временный видеофайл удаляется с диска после анализа (в блоке finally),
  чтобы не заполнять диск при длительной работе.
- local_path в БД обнуляется после удаления файла.
- При завершении потока закрывается SQLite-соединение.
"""
import logging
import os
import traceback

import database as db
import platform_router as platforms
from engine import process_video_pipeline, extract_thumbnail
from ws_manager import manager as ws_manager

logger = logging.getLogger("worker")


def _notify(video_id: str, status: str, extra: dict = None):
    """Шлёт live-событие в дашборд через WebSocket (не блокирует при отсутствии клиентов)."""
    payload = {"video_id": video_id, "status": status}
    if extra:
        payload.update(extra)
    try:
        ws_manager.push_event("video_status", payload)
    except Exception as e:
        logger.debug(f"Не удалось отправить WS-событие: {e}")


def _delete_file(path: str | None, video_id: str):
    """Удаляет временный видеофайл с диска и обнуляет local_path в БД."""
    if not path:
        return
    try:
        if os.path.exists(path):
            os.remove(path)
            logger.info(f"Удалён временный файл: {path}")
    except Exception as e:
        logger.warning(f"Не удалось удалить файл {path}: {e}")
    finally:
        # Обнуляем путь в БД в любом случае — файл больше не нужен
        try:
            db.clear_local_path(video_id)
        except Exception as e:
            logger.debug(f"Не удалось обнулить local_path в БД для {video_id}: {e}")


def process_one(video_row) -> None:
    """
    Обрабатывает одно видео целиком: скачивание → анализ → сохранение результата.
    Временный файл удаляется с диска после завершения (успешного или нет).
    """
    video_id = video_row["id"]
    url = video_row["url"]
    platform = video_row["platform"]
    local_path: str | None = None

    # --- Скачивание ---
    try:
        db.update_video_status(video_id, "downloading")
        _notify(video_id, "downloading")
        local_path = platforms.download_video(platform, url, video_id)
        db.update_video_status(video_id, "downloaded", local_path=local_path)
        _notify(video_id, "downloaded")

        # Превью — снимаем сразу пока файл ещё на диске
        thumb_url = extract_thumbnail(local_path, video_id)
        if thumb_url:
            db.save_thumbnail(video_id, thumb_url)
            _notify(video_id, "downloaded", {"thumbnail_url": thumb_url})
    except Exception as e:
        logger.error(f"Ошибка скачивания {video_id}: {e}")
        db.update_video_status(video_id, "error", error_message=f"Скачивание: {e}")
        _notify(video_id, "error", {"error_message": f"Скачивание: {e}"})
        _delete_file(local_path, video_id)
        return

    # --- Анализ ---
    try:
        db.update_video_status(video_id, "analyzing")
        _notify(video_id, "analyzing")
        result = process_video_pipeline(local_path)
        risk_score = result.get("risk_score", 0)

        # risk_score=-1 означает ошибку анализа (Gemini недоступен / API-ошибка).
        # В этом случае сохраняем результат с пометкой ошибки, но НЕ считаем видео
        # успешно обработанным — статус остаётся «error», а не «done».
        if risk_score == -1:
            db.save_analysis(
                video_id=video_id,
                risk_score=risk_score,
                verdict=result.get("verdict", "Ошибка анализа"),
                reasons=result.get("reasons", []),
                summary=result.get("summary", ""),
                transcript=result.get("transcript", ""),
            )
            error_msg = result.get("summary", "Ошибка анализа")
            db.update_video_status(video_id, "error", error_message=error_msg)
            _notify(video_id, "error", {"error_message": error_msg})
        else:
            db.save_analysis(
                video_id=video_id,
                risk_score=risk_score,
                verdict=result.get("verdict", "Не определён"),
                reasons=result.get("reasons", []),
                summary=result.get("summary", ""),
                transcript=result.get("transcript", ""),
            )
            db.update_video_status(video_id, "done")
            _notify(video_id, "done", {
                "risk_score": risk_score,
                "verdict": result.get("verdict", ""),
                "summary": result.get("summary", ""),
            })
    except Exception as e:
        logger.error(f"Ошибка анализа {video_id}: {e}\n{traceback.format_exc()}")
        db.update_video_status(video_id, "error", error_message=f"Анализ: {e}")
        _notify(video_id, "error", {"error_message": f"Анализ: {e}"})
    finally:
        # Всегда удаляем файл с диска — результат уже сохранён в БД
        _delete_file(local_path, video_id)


def process_queue(batch_size: int = 3) -> int:
    """
    Забирает до batch_size видео со статусом 'discovered' и обрабатывает их
    последовательно. Возвращает количество обработанных видео.

    Видео обрабатываются по одному (не параллельно): Whisper и так
    использует все ядра/GPU при транскрипции, а параллельные вызовы
    Gemini быстро упрутся в rate limit бесплатного тарифа.
    """
    queue = db.get_queue(status="discovered", limit=batch_size)
    for row in queue:
        process_one(row)

    # Закрываем SQLite-соединение потока после батча — поток фоновый, долгоживущий,
    # но между батчами есть пауза, и держать соединение открытым нет необходимости.
    # При следующем обращении к БД соединение откроется заново.
    db.close_thread_conn()

    return len(queue)