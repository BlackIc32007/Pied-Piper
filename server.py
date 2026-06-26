"""
FastAPI-сервер АнтиСкам Мониторинга.

Эндпоинты:
  GET  /                              -> фронтенд (static/index.html)
  GET  /api/videos                    -> список видео+анализа (с фильтрами)
  GET  /api/stats                     -> агрегированная статистика
  POST /api/monitoring/start          -> запускает фоновый поллинг
  POST /api/monitoring/stop           -> останавливает
  GET  /api/monitoring/status         -> текущее состояние мониторинга
  POST /api/videos/{id}/review        -> пометить видео как просмотренное модератором
  POST /api/admin/cleanup             -> удалить старые записи из БД (days=N)
  POST /api/admin/reset-db            -> полный сброс БД
  WS   /ws/live                       -> push-канал: video_discovered / video_status событий

Исправления по сравнению с оригиналом:
- lifespan вместо устаревшего @app.on_event("startup")
- init_db() теперь включает reset_stuck_statuses() — видео не зависают после краша
- Добавлены эндпоинты /api/admin/cleanup и /api/admin/reset-db для управления БД
- cleanup_old_videos() вызывается автоматически раз в CLEANUP_EVERY_N_POLLS циклов
"""
import json
import logging
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import database as db
import platform_router as platforms
import worker
from ws_manager import manager as ws_manager

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(message)s")
logger = logging.getLogger("server")

STATIC_DIR = Path(__file__).parent / "static"

# Раз в сколько циклов поллинга запускать автоочистку старых записей
CLEANUP_EVERY_N_POLLS = 20
# Хранить записи не более N дней
CLEANUP_DAYS = 3


# ---------- Lifespan (старт / остановка приложения) ----------

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Инициализация БД + сброс застрявших статусов
    db.init_db()
    # Запуск фонового broadcaster'а WebSocket
    import asyncio
    task = asyncio.create_task(ws_manager.broadcaster_loop())
    yield
    # Остановка мониторинга при завершении
    state.running = False
    task.cancel()


app = FastAPI(title="АнтиСкам Мониторинг API", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# ---------- Состояние фонового мониторинга ----------

class MonitorState:
    def __init__(self):
        self.running = False
        self.thread: threading.Thread | None = None
        self.lock = threading.Lock()
        self.poll_interval_sec = 30
        # Источники по платформам: {"tiktok": {"hashtags": [...], "accounts": [...]}, "instagram": {...}}
        self.tiktok_hashtags: list[str] = []
        self.tiktok_accounts: list[str] = []
        self.instagram_hashtags: list[str] = []
        self.instagram_accounts: list[str] = []
        # Общий список ручных ссылок — платформа определяется по домену (см. platform_router)
        self.manual_urls: list[str] = []
        self.last_poll_log = "Мониторинг не запущен."
        self.last_poll_at: str | None = None
        self._poll_count = 0  # счётчик для автоочистки


state = MonitorState()


def _monitor_loop():
    while state.running:
        try:
            auto_split = platforms.split_manual_urls_by_platform(state.manual_urls)
            sources = {
                "tiktok": {
                    "hashtags": state.tiktok_hashtags,
                    "accounts": state.tiktok_accounts,
                    "manual_urls": auto_split.get("tiktok", []),
                },
                "instagram": {
                    "hashtags": state.instagram_hashtags,
                    "accounts": state.instagram_accounts,
                    "manual_urls": auto_split.get("instagram", []),
                },
            }
            new_count = platforms.poll_all_sources(sources)
            processed = worker.process_queue(batch_size=3)
            state.last_poll_log = (
                f"Найдено новых видео: {new_count}. Обработано из очереди: {processed}."
            )
            state.last_poll_at = db.now()
            state._poll_count += 1
            logger.info(state.last_poll_log)
            ws_manager.push_event("poll_tick", {
                "log": state.last_poll_log,
                "new_count": new_count,
                "processed": processed,
            })

            # Автоочистка старых записей раз в N циклов
            if state._poll_count % CLEANUP_EVERY_N_POLLS == 0:
                deleted = db.cleanup_old_videos(days=CLEANUP_DAYS)
                if deleted:
                    logger.info(f"Автоочистка: удалено {deleted} старых записей (>{CLEANUP_DAYS}д)")

        except Exception as e:
            state.last_poll_log = f"Ошибка в цикле мониторинга: {e}"
            logger.error(state.last_poll_log, exc_info=True)
            ws_manager.push_event("poll_error", {"message": state.last_poll_log})

        for _ in range(state.poll_interval_sec):
            if not state.running:
                break
            time.sleep(1)

    db.close_thread_conn()
    logger.info("Поток мониторинга завершён.")


# ---------- API мониторинга ----------

def _normalize_manual_urls(raw: list[str]) -> list[str]:
    """
    Склеивает URL, разбитые переносом строки в textarea (например,
    когда пользователь вставляет длинную ссылку с query-параметрами
    и браузер/textarea переносит её на следующую строку).

    Логика: если очередная строка не начинается с 'http' —
    это продолжение предыдущей ссылки, склеиваем без пробела.
    В конце убираем пустые и дубликаты.
    """
    joined: list[str] = []
    for part in raw:
        part = part.strip()
        if not part:
            continue
        if part.lower().startswith("http"):
            joined.append(part)
        elif joined:
            # продолжение предыдущей строки (перенос внутри URL)
            joined[-1] = joined[-1] + part
        # если joined пуст и строка не URL — игнорируем мусор
    return list(dict.fromkeys(joined))  # убираем дубликаты, сохраняем порядок

class StartMonitoringRequest(BaseModel):
    tiktok_hashtags: list[str] = []
    tiktok_accounts: list[str] = []
    instagram_hashtags: list[str] = []
    instagram_accounts: list[str] = []
    manual_urls: list[str] = []
    interval_sec: int = 30


@app.post("/api/monitoring/start")
def start_monitoring(req: StartMonitoringRequest):
    with state.lock:
        if state.running:
            return {"ok": False, "message": "Мониторинг уже запущен."}

        state.tiktok_hashtags = [h.strip().lstrip("#") for h in req.tiktok_hashtags if h.strip()]
        state.tiktok_accounts = [a.strip().lstrip("@") for a in req.tiktok_accounts if a.strip()]
        state.instagram_hashtags = [h.strip().lstrip("#") for h in req.instagram_hashtags if h.strip()]
        state.instagram_accounts = [a.strip().lstrip("@") for a in req.instagram_accounts if a.strip()]
        state.manual_urls = _normalize_manual_urls(req.manual_urls)
        state.poll_interval_sec = max(10, req.interval_sec)

        has_any_source = (
            state.tiktok_hashtags or state.tiktok_accounts
            or state.instagram_hashtags or state.instagram_accounts
            or state.manual_urls
        )
        if not has_any_source:
            return {
                "ok": False,
                "message": "Укажите хотя бы один источник: хэштег, аккаунт или ручную ссылку.",
            }

        state.running = True
        state._poll_count = 0
        state.thread = threading.Thread(target=_monitor_loop, daemon=True, name="monitor")
        state.thread.start()

    message = (
        f"Мониторинг запущен. TikTok: хэштеги {state.tiktok_hashtags or '—'}, "
        f"аккаунты {state.tiktok_accounts or '—'}. "
        f"Instagram: хэштеги {state.instagram_hashtags or '—'}, "
        f"аккаунты {state.instagram_accounts or '—'}. "
        f"Интервал: {state.poll_interval_sec} сек."
    )
    ws_manager.push_event("monitoring_started", {"message": message})
    return {"ok": True, "message": message}


@app.post("/api/monitoring/stop")
def stop_monitoring():
    with state.lock:
        state.running = False
    ws_manager.push_event("monitoring_stopped", {"message": "Мониторинг остановлен."})
    return {"ok": True, "message": "Мониторинг остановлен."}


@app.get("/api/monitoring/status")
def monitoring_status():
    return {
        "running": state.running,
        "sources": {
            "tiktok": {
                "hashtags": state.tiktok_hashtags,
                "accounts": state.tiktok_accounts,
            },
            "instagram": {
                "hashtags": state.instagram_hashtags,
                "accounts": state.instagram_accounts,
            },
        },
        "manual_urls": state.manual_urls,
        "poll_interval_sec": state.poll_interval_sec,
        "last_poll_log": state.last_poll_log,
        "last_poll_at": state.last_poll_at,
    }


# ---------- Данные ----------

@app.get("/api/videos")
def get_videos(min_score: int = 0, only_unreviewed: bool = False, limit: int = 200,
               platform: str | None = None, search: str = ""):
    rows = db.get_dashboard_rows(min_score=min_score, only_unreviewed=only_unreviewed,
                                  limit=limit, search=search)
    if platform:
        rows = [r for r in rows if r.get("platform") == platform]
    for r in rows:
        if r.get("reasons"):
            try:
                r["reasons"] = json.loads(r["reasons"])
            except (json.JSONDecodeError, TypeError):
                r["reasons"] = []
        else:
            r["reasons"] = []
    return rows


@app.get("/api/stats")
def get_stats():
    return db.get_stats()


class ReviewRequest(BaseModel):
    reviewed: bool = True
    note: str = ""



@app.post("/api/videos/{video_id}/retry")
def retry_video(video_id: str):
    """Сбрасывает статус видео с error обратно в discovered для повторной обработки."""
    found = db.retry_video(video_id)
    if not found:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Видео не найдено")
    ws_manager.push_event("video_status", {"video_id": video_id, "status": "discovered"})
    return {"ok": True}


@app.post("/api/videos/{video_id}/review")
def review_video(video_id: str, req: ReviewRequest):
    db.set_reviewed(video_id, req.reviewed, req.note)
    ws_manager.push_event("video_reviewed", {"video_id": video_id, "reviewed": req.reviewed})
    return {"ok": True}


# ---------- Административные эндпоинты ----------

class CleanupRequest(BaseModel):
    days: int = 3


@app.post("/api/admin/cleanup")
def cleanup(req: CleanupRequest):
    """Удаляет записи о видео старше N дней со статусом done/error."""
    deleted = db.cleanup_old_videos(days=req.days)
    return {"ok": True, "deleted": deleted, "message": f"Удалено записей: {deleted}"}


@app.post("/api/admin/reset-db")
def reset_database():
    """Полный сброс БД — удаляет все видео и результаты анализа."""
    db.reset_db()
    return {"ok": True, "message": "База данных очищена."}


# ---------- WebSocket ----------

@app.websocket("/ws/live")
async def websocket_endpoint(websocket: WebSocket):
    await ws_manager.connect(websocket)
    try:
        while True:
            # Канал в основном на отправку (server -> client); входящие сообщения
            # не используются, но нужно слушать, чтобы вовремя поймать disconnect.
            await websocket.receive_text()
    except WebSocketDisconnect:
        ws_manager.disconnect(websocket)


# ---------- Фронтенд ----------

@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=7860)