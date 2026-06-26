"""
Модуль работы с базой данных (SQLite).

Хранит две сущности:
- videos: метаданные найденных видео + статус обработки (очередь)
- analysis: результаты анализа (risk_score, verdict, reasons, summary, transcript)

SQLite выбран осознанно для хакатона: не нужен отдельный сервер БД,
файл базы переносится вместе с проектом, при этом полноценный SQL
для сортировки/фильтрации по risk_score в дашборде.
"""
import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

DB_PATH = Path(__file__).parent / "data" / "antiscam.db"

# SQLite-соединения нельзя свободно шарить между потоками без аккуратности.
# Используем per-thread соединения через threading.local + WAL-режим,
# чтобы Collector-поток и UI-поток дашборда могли читать/писать параллельно.
_local = threading.local()


def _get_conn() -> sqlite3.Connection:
    if not hasattr(_local, "conn"):
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(DB_PATH, timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL;")  # позволяет читать во время записи
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.row_factory = sqlite3.Row
        _local.conn = conn
    return _local.conn


def close_thread_conn():
    """Явно закрывает соединение текущего потока. Вызывать при завершении потока."""
    if hasattr(_local, "conn"):
        try:
            _local.conn.close()
        except Exception:
            pass
        del _local.conn


@contextmanager
def get_cursor():
    conn = _get_conn()
    cur = conn.cursor()
    try:
        yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


def init_db():
    """Создаёт таблицы, если их ещё нет. Вызывается один раз при старте приложения."""
    with get_cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS videos (
                id TEXT PRIMARY KEY,           -- platform_videoid, напр. "tiktok_7484770567388695826"
                platform TEXT NOT NULL,        -- 'tiktok' | 'instagram' | 'manual'
                url TEXT NOT NULL,
                source_query TEXT,             -- хэштег/аккаунт, по которому найдено
                author TEXT,
                caption TEXT,
                local_path TEXT,               -- путь к скачанному файлу (NULL после обработки)
                thumbnail_url TEXT,            -- URL превью /static/thumbnails/<id>.jpg
                status TEXT NOT NULL DEFAULT 'discovered',
                    -- discovered -> downloading -> downloaded -> analyzing -> done -> error
                error_message TEXT,
                discovered_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS analysis (
                video_id TEXT PRIMARY KEY REFERENCES videos(id) ON DELETE CASCADE,
                risk_score INTEGER,
                verdict TEXT,
                reasons TEXT,          -- JSON-список строк
                summary TEXT,
                transcript TEXT,
                analyzed_at TEXT NOT NULL,
                reviewed INTEGER NOT NULL DEFAULT 0,   -- помечено модератором как просмотрено
                reviewer_note TEXT
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_analysis_score ON analysis(risk_score DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_videos_status ON videos(status)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_videos_discovered ON videos(discovered_at)")

    # Миграция: добавляем thumbnail_url если его ещё нет (для существующих БД)
    with get_cursor() as cur:
        cols = [row[1] for row in cur.execute("PRAGMA table_info(videos)").fetchall()]
        if "thumbnail_url" not in cols:
            cur.execute("ALTER TABLE videos ADD COLUMN thumbnail_url TEXT")

    # Сбрасываем статусы "застрявших" видео после возможного краша
    reset_stuck_statuses()


def now() -> str:
    return datetime.utcnow().isoformat()


def reset_stuck_statuses():
    """
    При старте сервера сбрасывает видео, застрявшие в промежуточных статусах
    из-за аварийного завершения предыдущего процесса.
    """
    with get_cursor() as cur:
        cur.execute("""
            UPDATE videos SET status = 'discovered', error_message = NULL, updated_at = ?
            WHERE status IN ('downloading', 'analyzing', 'downloaded')
        """, (now(),))
        count = cur.rowcount
    if count:
        import logging
        logging.getLogger("database").warning(
            f"Сброшено {count} видео из застрявшего статуса -> discovered"
        )


# ---------- Операции с videos ----------

def upsert_discovered_video(video_id: str, platform: str, url: str, source_query: str,
                             author: str = "", caption: str = "") -> bool:
    """
    Добавляет новое видео в очередь, если его ещё нет.
    Возвращает True, если видео новое (только что добавлено), False — если уже было известно.
    Это и есть точка дедупликации для near real-time поллинга.
    """
    with get_cursor() as cur:
        cur.execute("SELECT 1 FROM videos WHERE id = ?", (video_id,))
        if cur.fetchone():
            return False
        cur.execute("""
            INSERT INTO videos (id, platform, url, source_query, author, caption,
                                 status, discovered_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 'discovered', ?, ?)
        """, (video_id, platform, url, source_query, author, caption, now(), now()))
        return True


def update_video_status(video_id: str, status: str, local_path: str = None,
                         error_message: str = None):
    with get_cursor() as cur:
        cur.execute("""
            UPDATE videos
            SET status = ?, local_path = COALESCE(?, local_path),
                error_message = ?, updated_at = ?
            WHERE id = ?
        """, (status, local_path, error_message, now(), video_id))


def save_thumbnail(video_id: str, thumbnail_url: str):
    """Сохраняет URL превью в БД."""
    with get_cursor() as cur:
        cur.execute(
            "UPDATE videos SET thumbnail_url = ? WHERE id = ?",
            (thumbnail_url, video_id),
        )


def clear_local_path(video_id: str):
    """Обнуляет путь к файлу после его удаления с диска."""
    with get_cursor() as cur:
        cur.execute(
            "UPDATE videos SET local_path = NULL, updated_at = ? WHERE id = ?",
            (now(), video_id),
        )


def get_queue(status: str, limit: int = 10) -> list[sqlite3.Row]:
    """Видео с заданным статусом, для воркера, который забирает следующее задание."""
    with get_cursor() as cur:
        cur.execute("""
            SELECT * FROM videos WHERE status = ?
            ORDER BY discovered_at ASC LIMIT ?
        """, (status, limit))
        return cur.fetchall()


# ---------- Операции с analysis ----------

def save_analysis(video_id: str, risk_score: int, verdict: str, reasons: list[str],
                   summary: str, transcript: str):
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO analysis (video_id, risk_score, verdict, reasons, summary, transcript, analyzed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(video_id) DO UPDATE SET
                risk_score=excluded.risk_score, verdict=excluded.verdict,
                reasons=excluded.reasons, summary=excluded.summary,
                transcript=excluded.transcript, analyzed_at=excluded.analyzed_at
        """, (video_id, risk_score, verdict, json.dumps(reasons, ensure_ascii=False),
              summary, transcript, now()))


def set_reviewed(video_id: str, reviewed: bool, note: str = ""):
    with get_cursor() as cur:
        cur.execute("""
            UPDATE analysis SET reviewed = ?, reviewer_note = ? WHERE video_id = ?
        """, (1 if reviewed else 0, note, video_id))


def get_dashboard_rows(min_score: int = 0, only_unreviewed: bool = False,
                        limit: int = 200, search: str = "") -> list[dict]:
    """
    Основная выборка для дашборда: видео + их анализ, отсортированные по риску.
    Видео без анализа (ещё в очереди) тоже включаются, чтобы видеть прогресс пайплайна.
    """
    query = """
        SELECT v.id, v.platform, v.url, v.source_query, v.author, v.caption,
               v.status, v.discovered_at, v.thumbnail_url,
               a.risk_score, a.verdict, a.reasons, a.summary, a.transcript,
               a.reviewed, a.reviewer_note
        FROM videos v
        LEFT JOIN analysis a ON v.id = a.video_id
        WHERE (a.risk_score IS NULL OR a.risk_score >= ?)
    """
    params: list = [min_score]
    if only_unreviewed:
        query += " AND COALESCE(a.reviewed, 0) = 0"
    if search:
        query += " AND (LOWER(a.transcript) LIKE ? OR LOWER(v.author) LIKE ? OR LOWER(v.caption) LIKE ?)"
        like = f"%{search.lower()}%"
        params.extend([like, like, like])
    query += " ORDER BY a.risk_score DESC NULLS LAST, v.discovered_at DESC LIMIT ?"
    params.append(limit)

    with get_cursor() as cur:
        cur.execute(query, params)
        return [dict(row) for row in cur.fetchall()]


def get_stats() -> dict:
    with get_cursor() as cur:
        # Обработано — только успешно завершённые
        cur.execute("SELECT COUNT(*) AS c FROM videos WHERE status = 'done'")
        total = cur.fetchone()["c"]
        # В обработке — всё что не done и не error
        cur.execute("SELECT COUNT(*) AS c FROM videos WHERE status NOT IN ('done', 'error')")
        in_progress = cur.fetchone()["c"]
        # Высокий риск — только успешно проанализированные
        cur.execute("SELECT COUNT(*) AS c FROM analysis WHERE risk_score >= 70")
        high_risk = cur.fetchone()["c"]
        # Ошибки
        cur.execute("SELECT COUNT(*) AS c FROM videos WHERE status = 'error'")
        errors = cur.fetchone()["c"]
        return {"total": total, "in_progress": in_progress, "high_risk": high_risk, "errors": errors}


def cleanup_old_videos(days: int = 3) -> int:
    """
    Удаляет записи о видео (и связанный анализ через CASCADE) старше N дней
    со статусом 'done' или 'error'. Возвращает количество удалённых записей.
    Незавершённые видео не трогает.
    """
    with get_cursor() as cur:
        cur.execute("""
            DELETE FROM videos
            WHERE status IN ('done', 'error')
              AND discovered_at < datetime('now', ? || ' days')
        """, (f"-{days}",))
        return cur.rowcount


def reset_db():
    """Полный сброс БД: удаляет все записи. Используется только вручную/в тестах."""
    with get_cursor() as cur:
        cur.execute("DELETE FROM analysis")
        cur.execute("DELETE FROM videos")


def retry_video(video_id: str) -> bool:
    """
    Сбрасывает статус видео с 'error' обратно в 'discovered', чтобы воркер
    мог обработать его снова. Удаляет предыдущий результат анализа если был.
    Возвращает True если видео найдено и сброшено, False если не найдено.
    """
    with get_cursor() as cur:
        cur.execute("SELECT status FROM videos WHERE id = ?", (video_id,))
        row = cur.fetchone()
        if not row:
            return False
        cur.execute("DELETE FROM analysis WHERE video_id = ?", (video_id,))
        cur.execute("""
            UPDATE videos
            SET status = 'discovered', error_message = NULL,
                local_path = NULL, updated_at = ?
            WHERE id = ?
        """, (now(), video_id))
        return True