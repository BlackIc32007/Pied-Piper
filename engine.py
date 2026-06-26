"""
Движок анализа видео: Whisper (транскрипция) + Gemini (мультимодальный анализ).

Изменения по сравнению с оригиналом:
- Whisper загружается лениво при первом вызове, а не при импорте модуля.
  Это устраняет задержку старта сервера в 10-30 сек и падение при нехватке памяти.
- Gemini-клиент создаётся один раз при импорте, но с явной проверкой ключа.
- analyze_with_gemini проверяет клиент и сразу возвращает ошибку, если Whisper
  уже отработал вхолостую из-за отсутствия ключа.
"""
import logging
import os
import subprocess
import cv2
import json
from pathlib import Path

import whisper
from google import genai
from google.genai import types
from pydantic import BaseModel
from PIL import Image
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("engine")

# ---------- Gemini клиент ----------

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
client = None
if GEMINI_API_KEY:
    client = genai.Client(api_key=GEMINI_API_KEY)
else:
    logger.warning("GEMINI_API_KEY не найден — анализ через Gemini недоступен.")


# ---------- Ленивая загрузка Whisper ----------

_whisper_model = None


def _get_whisper():
    """Загружает модель Whisper один раз при первом обращении."""
    global _whisper_model
    if _whisper_model is None:
        logger.info("Загрузка модели Whisper (base)...")
        _whisper_model = whisper.load_model("base")
        logger.info("Модель Whisper загружена.")
    return _whisper_model


# ---------- Схема ответа Gemini ----------

class AnalysisResult(BaseModel):
    risk_score: int
    verdict: str
    reasons: list[str]
    summary: str


# ---------- Вспомогательные функции ----------

def extract_audio(video_path: str, output_audio_path: str = "temp_audio.mp3") -> str:
    """Извлекает аудиодорожку из видео с помощью FFmpeg."""
    if os.path.exists(output_audio_path):
        os.remove(output_audio_path)

    command = [
        "ffmpeg", "-i", video_path,
        "-q:a", "0", "-map", "a",
        output_audio_path, "-y",
    ]
    try:
        subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
        return output_audio_path
    except subprocess.CalledProcessError:
        logger.warning(f"Не удалось извлечь аудио из {video_path}")
        return ""


MAX_FRAMES = 10  # максимум кадров для Gemini — баланс качества и скорости

THUMBNAILS_DIR = Path(__file__).parent / "static" / "thumbnails"
THUMBNAILS_DIR.mkdir(parents=True, exist_ok=True)


def extract_thumbnail(video_path: str, video_id: str, thumb_size: tuple = (320, 180)) -> str | None:
    """
    Сохраняет превью из середины видео в static/thumbnails/<video_id>.jpg.
    Возвращает относительный URL /static/thumbnails/<video_id>.jpg или None при ошибке.
    Берём кадр из середины, а не первый — первый часто чёрный (fade-in).
    """
    out_path = THUMBNAILS_DIR / f"{video_id}.jpg"
    if out_path.exists():
        return f"/static/thumbnails/{video_id}.jpg"
    try:
        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            return None
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 1
        # Берём кадр на 20% длины — достаточно далеко от чёрного начала
        cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, int(total * 0.20)))
        ret, frame = cap.read()
        cap.release()
        if not ret:
            return None
        img = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
        img.thumbnail(thumb_size, Image.LANCZOS)
        img.save(str(out_path), "JPEG", quality=75)
        return f"/static/thumbnails/{video_id}.jpg"
    except Exception as e:
        logger.warning(f"Не удалось создать превью для {video_id}: {e}")
        return None


def _get_video_duration(video_path: str) -> float | None:
    """Возвращает длительность видео в секундах через OpenCV."""
    try:
        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            return None
        fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        total_frames = cap.get(cv2.CAP_PROP_FRAME_COUNT)
        cap.release()
        if total_frames > 0 and fps > 0:
            return total_frames / fps
    except Exception:
        pass
    return None


def extract_frames(video_path: str, max_frames: int = MAX_FRAMES) -> list:
    """
    Извлекает равномерно распределённые кадры из видео.
    Интервал выбирается адаптивно по длительности видео,
    чтобы всегда получать не более max_frames кадров.

    Например: видео 30с → 1 кадр каждые 3с (10 кадров).
              видео 180с → 1 кадр каждые 18с (10 кадров).
    """
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        logger.warning(f"Не удалось открыть видеофайл: {video_path}")
        return []

    fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 0
    duration = total_frames / fps if fps > 0 else 0

    # Адаптивный интервал: делим длительность на max_frames
    interval_sec = max(1.0, duration / max_frames) if duration > 0 else 3.0
    frame_interval = max(1, int(fps * interval_sec))

    logger.info(
        f"Видео {duration:.1f}с, fps={fps:.1f} — "
        f"интервал кадров {interval_sec:.1f}с (каждый {frame_interval}-й кадр)"
    )

    frames = []
    frame_count = 0

    while True:
        ret, frame = cap.read()
        if not ret:
            break
        if frame_count % frame_interval == 0:
            rgb_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            frames.append(Image.fromarray(rgb_frame))
            if len(frames) >= max_frames:
                break
        frame_count += 1

    cap.release()
    return frames


def analyze_with_gemini(frames: list, transcript_text: str) -> dict:
    """Отправляет кадры и транскрипт в Gemini, возвращает структурированный результат."""
    if not client:
        return {
            "risk_score": -1,
            "verdict": "Ошибка конфигурации",
            "reasons": ["GEMINI_API_KEY не задан в переменных окружения."],
            "summary": "Настройте GEMINI_API_KEY в файле .env для работы анализа.",
        }

    prompt = f"""
    Проанализируй предоставленные кадры видео и расшифровку аудиодорожки.
    Определи наличие следующих признаков мошенничества:
    1. Признаки онлайн-казино, ставок, азартных игр.
    2. Обещания лёгкого, быстрого или гарантированного дохода (например, "вложи 100$ — получи 1000$").
    3. Призывы к регистрации по реферальным ссылкам, "прогревы" аудитории.
    4. Признаки финансовых пирамид (сетевой маркетинг со взносами, матрицы).

    Отвечай на русском языке.

    Расшифровка аудиодорожки:
    "{transcript_text}"
    """

    contents = [prompt] + frames

    try:
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=contents,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=AnalysisResult,
            ),
        )
        return json.loads(response.text)
    except Exception as e:
        logger.error(f"Ошибка при обращении к Gemini API: {e}")
        return {
            "risk_score": -1,
            "verdict": "Ошибка анализа",
            "reasons": [f"Не удалось обработать запрос: {e}"],
            "summary": f"Ошибка Gemini API: {e}",
        }


# ---------- Основной пайплайн ----------

def process_video_pipeline(video_path: str) -> dict:
    """
    Полный конвейер анализа видео:
      1. Извлечь аудио → транскрибировать Whisper
      2. Нарезать кадры (адаптивный интервал, макс. MAX_FRAMES штук)
      3. Отправить в Gemini → получить risk_score / verdict / reasons / summary
    """
    logger.info(f"Начало обработки: {video_path}")

    # 1. Аудио + транскрипция (Whisper)
    transcript = ""
    if not client:
        logger.warning("Gemini не настроен — пропускаем транскрипцию Whisper.")
    else:
        audio_path = extract_audio(video_path)
        if audio_path and os.path.exists(audio_path):
            logger.info("Транскрипция через Whisper...")
            try:
                result = _get_whisper().transcribe(audio_path, language="ru")
                transcript = result.get("text", "")
            except Exception as e:
                logger.error(f"Ошибка транскрипции Whisper: {e}")
            finally:
                try:
                    os.remove(audio_path)
                except Exception:
                    pass
        else:
            logger.info("Аудиодорожка отсутствует — только кадры.")

    # 2. Кадры — адаптивный интервал, не более MAX_FRAMES штук
    logger.info("Нарезка кадров...")
    frames = extract_frames(video_path, max_frames=MAX_FRAMES)
    logger.info(f"Извлечено кадров: {len(frames)}")

    if not frames and not transcript:
        return {
            "risk_score": 0,
            "verdict": "Ошибка",
            "reasons": ["Не удалось получить данные из видео (нет кадров и аудио)."],
            "summary": "Пустой входной поток.",
            "transcript": "",
        }

    # 3. Gemini
    logger.info("Отправка данных в Gemini...")
    analysis = analyze_with_gemini(frames, transcript)
    analysis["transcript"] = transcript if transcript else "[Речь не обнаружена]"

    return analysis