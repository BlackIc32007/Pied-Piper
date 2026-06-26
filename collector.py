"""
Сборщик видео с TikTok.

ВАЖНО про техническую реальность (не скрываем это от себя и от жюри):
- Официального TikTok Research API у нас нет (нужен грант/одобрение).
- Поиск по хэштегу через встроенный экстрактор yt-dlp ("tiktok:tag")
  на текущий момент нестабилен/помечен библиотекой как broken.
- Поэтому используем двухступенчатый подход:
    1) DISCOVERY: лёгкий HTTP-запрос к публичной странице хэштега/автора,
       парсинг встроенного JSON (__UNIVERSAL_DATA_FOR_REHYDRATION__) для
       получения списка video_id без скачивания самого видео.
    2) DOWNLOAD: скачивание уже известного видео по прямой ссылке через
       yt-dlp — это стабильная, основная функциональность библиотеки.
- Если DISCOVERY ломается (TikTok меняет вёрстку/блокирует IP) — это
  единственная точка отказа, и она изолирована в одной функции
  (discover_by_hashtag), что упрощает экстренный фикс во время хакатона.
- MANUAL FALLBACK: discover_manual_urls() позволяет на демо подмешать
  заранее подготовленный список конкретных ссылок, если live-скрейпинг
  откажет прямо на сцене (нестабильный wifi, бан IP и т.п.).

Исправления по сравнению с оригиналом:
- download_video теперь удаляет частичные файлы при ошибке скачивания,
  чтобы битые артефакты не накапливались в downloads/.
- Тайм-аут subprocess вынесен в константу DOWNLOAD_TIMEOUT_SEC.
"""
import json
import os
import re
import logging
import subprocess
from pathlib import Path

import requests
from dotenv import load_dotenv

import database as db
from ws_manager import manager as ws_manager

load_dotenv()

logger = logging.getLogger("collector")

DOWNLOAD_DIR = Path(__file__).parent / "downloads"
DOWNLOAD_DIR.mkdir(exist_ok=True)

DOWNLOAD_TIMEOUT_SEC = 120
PLAYWRIGHT_TIMEOUT_SEC = 60
MIN_VALID_VIDEO_DURATION_SEC = 3.0
DISCOVERY_TIMEOUT_SEC = 60

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
}

REQUEST_TIMEOUT = 10


def _discover_via_ytdlp(url: str, platform_prefix: str, max_items: int) -> list[dict]:
    """
    Фолбэк discovery через yt-dlp --flat-playlist когда requests-парсинг
    не даёт результата (TikTok заблокировал IP / показал капчу).

    Аналог _run_discovery_ytdlp из collector_instagram.py, но для TikTok.
    Возвращает [] при любой ошибке — не роняет поллинг-цикл.
    """
    cmd = [
        "yt-dlp",
        url,
        "--flat-playlist",
        "-J",
        "--no-warnings",
        "--playlist-end", str(max_items),
    ]
    cookies_file = os.getenv("YTDLP_COOKIES_FILE")
    if cookies_file and os.path.exists(cookies_file):
        cmd += ["--cookies", cookies_file]

    cookies_browser = os.getenv("YTDLP_COOKIES_BROWSER")
    if cookies_browser and not cookies_file:
        cmd += ["--cookies-from-browser", cookies_browser]

    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=DISCOVERY_TIMEOUT_SEC
        )
    except Exception as e:
        logger.warning(f"yt-dlp discovery не выполнился для {url}: {e}")
        return []

    if result.returncode != 0:
        logger.warning(
            f"yt-dlp discovery упал для {url}. "
            f"STDERR: {result.stderr.strip()[:300]}"
        )
        return []

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        logger.warning(f"yt-dlp discovery: не удалось разобрать JSON для {url}: {e}")
        return []

    entries = data.get("entries") or []
    results = []
    for entry in entries[:max_items]:
        try:
            entry_url = entry.get("url") or entry.get("webpage_url") or ""
            video_id_raw = entry.get("id") or ""
            # TikTok video id — числовой, ищем в URL или берём из entry
            m = re.search(r"/video/(\d+)", entry_url)
            raw_id = m.group(1) if m else video_id_raw
            if not raw_id:
                continue
            author = entry.get("uploader") or entry.get("uploader_id") or "unknown"
            # Нормализуем автора: убираем @ если есть
            author = author.lstrip("@")
            caption = entry.get("description") or entry.get("title") or ""
            video_url = (
                f"https://www.tiktok.com/@{author}/video/{raw_id}"
                if author != "unknown"
                else entry_url
            )
            results.append({
                "video_id": f"{platform_prefix}_{raw_id}",
                "url": video_url,
                "author": author,
                "caption": caption,
            })
        except (KeyError, TypeError):
            continue

    if results:
        logger.info(f"yt-dlp discovery нашёл {len(results)} видео для {url}")
    return results


def discover_by_hashtag(hashtag: str, max_items: int = 15) -> list[dict]:
    """
    Возвращает список {video_id, url, author, caption} для заданного хэштега,
    парся встроенный JSON со страницы тега TikTok.

    Это "хрупкая" функция — TikTok может изменить структуру страницы в любой
    момент. Если парсинг не удаётся, возвращаем пустой список, а не роняем
    весь сборщик.
    """
    hashtag = hashtag.lstrip("#").strip()
    url = f"https://www.tiktok.com/tag/{hashtag}"
    results = []
    try:
        resp = requests.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
    except requests.RequestException as e:
        logger.warning(f"Не удалось загрузить страницу хэштега #{hashtag}: {e}")
        return results

    match = re.search(
        r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>',
        resp.text, re.DOTALL,
    )
    if not match:
        logger.warning(
            f"Структура страницы #{hashtag} не распознана "
            f"(возможно, TikTok изменил вёрстку или показал капчу). "
            f"Пробуем yt-dlp discovery как фолбэк."
        )
        return _discover_via_ytdlp(
            f"https://www.tiktok.com/tag/{hashtag}", "tiktok", max_items
        )

    try:
        data = json.loads(match.group(1))
        item_list = _extract_item_list(data)
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        logger.warning(f"Не удалось разобрать JSON страницы #{hashtag}: {e}. Пробуем yt-dlp discovery.")
        return _discover_via_ytdlp(
            f"https://www.tiktok.com/tag/{hashtag}", "tiktok", max_items
        )

    for item in item_list[:max_items]:
        try:
            video_id = item["id"]
            author = item.get("author", {}).get("uniqueId", "unknown")
            caption = item.get("desc", "")
            video_url = f"https://www.tiktok.com/@{author}/video/{video_id}"
            results.append({
                "video_id": f"tiktok_{video_id}",
                "url": video_url,
                "author": author,
                "caption": caption,
            })
        except (KeyError, TypeError):
            continue

    return results


def _extract_item_list(data: dict) -> list[dict]:
    """Ищет список видео-айтемов в разных возможных местах структуры JSON TikTok."""
    candidates = [
        ["__DEFAULT_SCOPE__", "webapp.challenge-detail", "itemList"],
        ["__DEFAULT_SCOPE__", "webapp.hashtag-detail", "itemList"],
        ["__DEFAULT_SCOPE__", "webapp.video-list", "itemList"],
    ]
    for path in candidates:
        node = data
        try:
            for key in path:
                node = node[key]
            if isinstance(node, list) and node:
                return node
        except (KeyError, TypeError):
            continue
    return []


def discover_by_account(username: str, max_items: int = 15) -> list[dict]:
    """Аналог discover_by_hashtag, но для страницы конкретного аккаунта."""
    username = username.lstrip("@").strip()
    url = f"https://www.tiktok.com/@{username}"
    results = []
    try:
        resp = requests.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
    except requests.RequestException as e:
        logger.warning(f"Не удалось загрузить страницу аккаунта @{username}: {e}")
        return results

    match = re.search(
        r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>',
        resp.text, re.DOTALL,
    )
    if not match:
        logger.warning(f"Структура страницы @{username} не распознана. Пробуем yt-dlp discovery.")
        return _discover_via_ytdlp(
            f"https://www.tiktok.com/@{username}", "tiktok", max_items
        )

    try:
        data = json.loads(match.group(1))
        item_list = _extract_item_list(data)
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        logger.warning(f"Не удалось разобрать JSON страницы @{username}: {e}. Пробуем yt-dlp discovery.")
        return _discover_via_ytdlp(
            f"https://www.tiktok.com/@{username}", "tiktok", max_items
        )

    for item in item_list[:max_items]:
        try:
            video_id = item["id"]
            caption = item.get("desc", "")
            video_url = f"https://www.tiktok.com/@{username}/video/{video_id}"
            results.append({
                "video_id": f"tiktok_{video_id}",
                "url": video_url,
                "author": username,
                "caption": caption,
            })
        except (KeyError, TypeError):
            continue

    return results


def discover_manual_urls(urls: list[str]) -> list[dict]:
    """
    Аварийный/демонстрационный режим: список готовых ссылок на видео,
    которые точно скачаются через yt-dlp, без зависимости от парсинга
    страницы хэштега.
    """
    results = []
    for url in urls:
        m = re.search(r"/video/(\d+)", url)
        video_id = f"tiktok_{m.group(1)}" if m else f"tiktok_manual_{abs(hash(url))}"
        results.append({
            "video_id": video_id,
            "url": url,
            "author": "manual",
            "caption": "",
        })
    return results


def _run_ytdlp(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=DOWNLOAD_TIMEOUT_SEC,
    )


def _classify_failure(stderr: str) -> str:
    """
    Различает причины отказа, чтобы не сваливать всё в один RuntimeError.
    "Требуется логин" и "временная поломка экстрактора" требуют разной
    реакции (обновить куки vs просто повторить позже).
    """
    lowered = stderr.lower()
    if "log in for access" in lowered or "login required" in lowered:
        return "login_required"
    if "universal data for rehydration" in lowered:
        return "extractor_or_session_invalid"
    if "private" in lowered and "account" in lowered:
        return "private_account"
    if "captcha" in lowered:
        return "captcha"
    return "unknown"


def _cleanup_partial(video_id: str) -> None:
    for partial in DOWNLOAD_DIR.glob(f"{video_id}.*"):
        try:
            partial.unlink()
            logger.debug(f"Удалён частичный файл: {partial}")
        except Exception:
            pass


class DownloadFailedError(RuntimeError):
    def __init__(self, reason: str, message: str):
        self.reason = reason  # машиночитаемая категория, см. _classify_failure
        super().__init__(message)


def _extract_play_addr_from_page(page) -> str | None:
    """
    Достаёт прямую ссылку на видео (playAddr) из JSON, который TikTok сам
    встраивает в страницу (__UNIVERSAL_DATA_FOR_REHYDRATION__ или, в более
    старых раскладках, SIGI_STATE). Это надёжнее перехвата сетевых запросов:
    TikTok грузит видео множеством мелких range-чанков, и угадывать "какой
    из них полный файл" по content-length ненадёжно — а playAddr в JSON
    указывает прямо на полный поток одной ссылкой.

    Пробуем несколько путей по структуре, т.к. TikTok периодически меняет
    раскладку самого JSON-блока (см. yt-dlp issue историю с тем же полем).
    """
    js = """
    () => {
        const tryParse = (id) => {
            const el = document.getElementById(id);
            if (!el) return null;
            try { return JSON.parse(el.textContent); } catch (e) { return null; }
        };

        const universal = tryParse('__UNIVERSAL_DATA_FOR_REHYDRATION__');
        if (universal) {
            const scope = universal['__DEFAULT_SCOPE__'] || {};
            const detail = scope['webapp.video-detail'];
            if (detail) {
                const item = detail?.itemInfo?.itemStruct;
                const addr = item?.video?.playAddr;
                if (addr) return addr;
            }
        }

        const sigi = tryParse('SIGI_STATE');
        if (sigi) {
            const itemModule = sigi.ItemModule || {};
            for (const key in itemModule) {
                const addr = itemModule[key]?.video?.playAddr;
                if (addr) return addr;
            }
        }

        // Запасной путь: ищем глобальную переменную, если она есть
        if (window.SIGI_STATE) {
            const itemModule = window.SIGI_STATE.ItemModule || {};
            for (const key in itemModule) {
                const addr = itemModule[key]?.video?.playAddr;
                if (addr) return addr;
            }
        }

        return null;
    }
    """
    try:
        return page.evaluate(js)
    except Exception as e:
        logger.debug(f"Не удалось извлечь playAddr из DOM: {e}")
        return None


def _download_via_playwright_sync(url: str, video_id: str, cookies_file: str | None) -> str:
    """
    Синхронная реализация Playwright-fallback. Запускается в отдельном
    процессе через download_video_via_playwright (multiprocessing), НЕ
    напрямую в threading.Thread внутри uvicorn/asyncio — Playwright sync API
    несовместим с уже работающим event loop в том же потоке.

    СТРАТЕГИЯ (в порядке приоритета):
      1. ОСНОВНОЙ ПУТЬ: открыть видео headless Chromium, дождаться полной
         отрисовки, достать playAddr напрямую из встроенного в страницу JSON
         (__UNIVERSAL_DATA_FOR_REHYDRATION__ / SIGI_STATE) — это та же
         структура, которую не смог получить yt-dlp через curl_cffi, но
         реальный браузер её рендерит и она лежит в DOM целиком.
      2. ЗАПАСНОЙ ПУТЬ: если playAddr не найден (TikTok сменил раскладку
         JSON) — перехватываем сетевые запросы к видео-CDN и выбираем среди
         НЕ-range запросов кандидата с максимальным content-length. Это
         менее надёжно: TikTok часто грузит видео мелкими range-чанками, и
         "самый большой пойманный чанк" может всё равно быть неполным —
         поэтому после скачивания длительность проверяется через ffprobe.
    """
    from playwright.sync_api import sync_playwright

    output_path = DOWNLOAD_DIR / f"{video_id}.mp4"
    captured_urls: list[dict] = []

    video_url_pattern = re.compile(
        r"(tiktokcdn|tiktokv|muscdn)[^\"']*\.(mp4)[^\"']*", re.IGNORECASE
    )

    def handle_response(response):
        req_url = response.url
        content_type = response.headers.get("content-type", "")
        if "video" not in content_type and not video_url_pattern.search(req_url):
            return
        try:
            content_length = int(response.headers.get("content-length", "0"))
        except ValueError:
            content_length = 0
        is_range_request = "range" in response.request.headers
        captured_urls.append({
            "url": req_url,
            "content_length": content_length,
            "is_range": is_range_request,
        })

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=HEADERS["User-Agent"],
            viewport={"width": 1280, "height": 800},
        )

        if cookies_file and os.path.exists(cookies_file):
            try:
                cookies = _load_cookies_txt_for_playwright(cookies_file)
                if cookies:
                    context.add_cookies(cookies)
            except Exception as e:
                logger.warning(f"Не удалось загрузить куки для Playwright: {e}")

        page = context.new_page()
        page.on("response", handle_response)

        try:
            page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            page.wait_for_timeout(3_000)  # даём JSON в DOM полностью прогрузиться

            play_addr = _extract_play_addr_from_page(page)

            chosen_url = None
            source = None

            if play_addr:
                chosen_url = play_addr
                source = "dom_json"
            else:
                logger.warning(
                    f"{video_id}: playAddr не найден в DOM, переключаемся на "
                    f"перехват сети (менее надёжный запасной путь)"
                )
                try:
                    page.locator("video").first.evaluate(
                        "el => { el.muted = true; el.play(); }", timeout=5_000
                    )
                except Exception:
                    pass
                page.wait_for_timeout(8_000)

                if not captured_urls:
                    try:
                        page.mouse.click(640, 400)
                    except Exception:
                        pass
                    page.wait_for_timeout(5_000)

                if not captured_urls:
                    raise RuntimeError(
                        "Ни playAddr из DOM, ни перехват сети не дали URL видео"
                    )

                full_requests = [c for c in captured_urls if not c["is_range"]]
                pool = full_requests if full_requests else captured_urls
                best = max(pool, key=lambda c: c["content_length"])
                if not full_requests:
                    logger.warning(
                        f"{video_id}: все перехваченные запросы — range-чанки. "
                        f"Берём наибольший ({best['content_length']} байт), "
                        f"итоговая длительность будет проверена после скачивания."
                    )
                chosen_url = best["url"]
                source = "network_intercept"

            video_response = context.request.get(
                chosen_url,
                headers={"referer": "https://www.tiktok.com/"},
                timeout=30_000,
            )
            if video_response.status not in (200, 206):
                raise RuntimeError(
                    f"Скачивание URL ({source}) вернуло статус {video_response.status}"
                )

            output_path.write_bytes(video_response.body())
            logger.info(f"{video_id}: скачано через источник '{source}'")
        finally:
            context.close()
            browser.close()

    if not output_path.exists() or output_path.stat().st_size == 0:
        raise RuntimeError("Playwright-fallback завершился, но файл пуст или отсутствует")

    duration = _probe_duration_seconds(str(output_path))
    if duration is not None and duration < MIN_VALID_VIDEO_DURATION_SEC:
        output_path.unlink(missing_ok=True)
        raise RuntimeError(
            f"Скачанный файл подозрительно короткий ({duration:.1f}с) — "
            f"вероятно, перехвачен превью-сегмент, а не полное видео"
        )

    return str(output_path)


def _probe_duration_seconds(file_path: str) -> float | None:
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


def _download_tikwm(url: str, output_path: str) -> str:
    """
    Фолбэк для TikTok: публичный сервис tikwm.com.
    Отдаёт mp4 без водяного знака без авторизации.
    Аналог фолбэка из fraud_scanner/downloader.py.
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


def _load_cookies_txt_for_playwright(cookies_file: str) -> list[dict]:
    """
    Конвертирует Netscape-формат cookies.txt (тот же файл, что используется
    для yt-dlp --cookies) в формат, понятный Playwright context.add_cookies().
    """
    cookies = []
    with open(cookies_file, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) != 7:
                continue
            domain, _flag, path, secure, expiry, name, value = parts
            try:
                expires = float(expiry)
            except ValueError:
                expires = -1
            cookies.append({
                "name": name,
                "value": value,
                "domain": domain,
                "path": path,
                "secure": secure.upper() == "TRUE",
                "expires": expires,
            })
    return cookies


def download_video_via_playwright(url: str, video_id: str) -> str:
    """
    Запускает Playwright-fallback в отдельном процессе (через
    multiprocessing), чтобы избежать конфликта sync_playwright с event loop
    uvicorn/asyncio при вызове из фонового потока.
    """
    import multiprocessing

    cookies_file = os.getenv("YTDLP_COOKIES_FILE")
    queue: multiprocessing.Queue = multiprocessing.Queue()

    def _target(q, url_, video_id_, cookies_file_):
        try:
            path = _download_via_playwright_sync(url_, video_id_, cookies_file_)
            q.put(("ok", path))
        except Exception as e:
            q.put(("error", str(e)))

    proc = multiprocessing.Process(
        target=_target, args=(queue, url, video_id, cookies_file)
    )
    proc.start()
    proc.join(timeout=PLAYWRIGHT_TIMEOUT_SEC)

    if proc.is_alive():
        proc.terminate()
        proc.join()
        raise DownloadFailedError(
            "playwright_timeout",
            f"Playwright-fallback превысил тайм-аут {PLAYWRIGHT_TIMEOUT_SEC}с для {video_id}",
        )

    if queue.empty():
        raise DownloadFailedError(
            "playwright_crashed",
            f"Playwright-процесс завершился без результата для {video_id} "
            f"(код выхода: {proc.exitcode})",
        )

    status, payload = queue.get()
    if status == "ok":
        logger.info(f"Playwright-fallback успешно скачал {video_id}")
        return payload

    raise DownloadFailedError("playwright_failed", payload)


def download_video(url: str, video_id: str) -> str:
    """
    Скачивает видео по прямой ссылке через yt-dlp.

    ВАЖНО: вызывается через subprocess (внешний процесс `yt-dlp`), а не
    через Python API (yt_dlp.YoutubeDL). Это сознательное решение: при
    вызове из фонового threading.Thread внутри asyncio/uvicorn-процесса
    у yt-dlp есть известный баг — browser impersonation (curl_cffi),
    необходимый для обхода защиты TikTok, не детектируется корректно
    (см. yt-dlp issue #15073). Запуск через subprocess полностью
    воспроизводит то самое "консольное" окружение, в котором impersonation
    работает надёжно.

    СТРАТЕГИЯ ПОПЫТОК (важно для надёжности на хакатоне):
    TikTok иногда требует РЕАЛЬНУЮ залогиненную сессию для второго запроса
    страницы после JS-challenge — анонимная сессия curl_cffi его не проходит,
    даже если видео прекрасно открывается в инкогнито-браузере. Поэтому:
      Попытка 1: cookies из браузера (если задан YTDLP_COOKIES_BROWSER)
                 + --impersonate chrome
      Попытка 2 (только если попытка 1 упала с "universal data for
                 rehydration" и куки ЕЩЁ не использовались): добавляем
                 куки из файла YTDLP_COOKIES_FILE, если он задан
      Между попытками — пауза, чтобы не повторять идентичный fingerprint
      мгновенно (см. DOWNLOAD_RETRY_DELAY_SEC).

    Бросает DownloadFailedError с полем .reason для UI/логов:
      login_required / extractor_or_session_invalid / private_account /
      captcha / unknown
    """
    output_template = str(DOWNLOAD_DIR / f"{video_id}.%(ext)s")

    base_cmd = [
        "yt-dlp",
        url,
        "-o", output_template,
        "-f", "mp4/best",
        "--no-warnings",
        "--no-progress",
        "--retries", "3",
    ]

    if os.getenv("YTDLP_IMPERSONATE", "1") == "1":
        base_cmd += ["--impersonate", "chrome"]

    attempts: list[list[str]] = []

    cookies_browser = os.getenv("YTDLP_COOKIES_BROWSER")
    cookies_file = os.getenv("YTDLP_COOKIES_FILE")

    # Попытка 1: куки из браузера, если заданы
    cmd1 = list(base_cmd)
    if cookies_browser:
        cmd1 += ["--cookies-from-browser", cookies_browser]
    attempts.append(cmd1)

    # Попытка 2: куки из экспортированного файла (часто надёжнее, чем
    # --cookies-from-browser, т.к. живой Firefox может держать сессионные
    # куки заблокированными или отдавать их в усечённом виде)
    if cookies_file and os.path.exists(cookies_file):
        cmd2 = list(base_cmd)
        cmd2 += ["--cookies", cookies_file]
        attempts.append(cmd2)

    last_result = None
    last_reason = "unknown"

    for i, cmd in enumerate(attempts):
        result = _run_ytdlp(cmd)
        if result.returncode == 0:
            matches = list(DOWNLOAD_DIR.glob(f"{video_id}.*"))
            if matches:
                return str(matches[0])
            # returncode == 0, но файла нет — считаем отказом и пробуем дальше
            last_reason = "unknown"
            last_result = result
            continue

        error_msg = result.stderr.strip()[:500]
        reason = _classify_failure(error_msg)
        last_reason = reason
        last_result = result
        _cleanup_partial(video_id)

        logger.warning(
            f"Попытка {i + 1}/{len(attempts)} не удалась для {video_id} "
            f"(причина: {reason}). STDERR: {error_msg}"
        )

        # Если это не проблема сессии/логина — повторять с другими куками
        # бессмысленно, выходим сразу
        if reason not in ("extractor_or_session_invalid", "login_required"):
            break

    # --- УРОВЕНЬ 3: tikwm-фолбэк (только TikTok, без паузы и Playwright) ---
    # Аналог fraud_scanner/downloader.py: быстрый публичный API без авторизации.
    platform = "tiktok" if "tiktok.com" in url.lower() else "other"
    if platform == "tiktok":
        tikwm_output = str(DOWNLOAD_DIR / f"{video_id}.mp4")
        try:
            final_path = _download_tikwm(url, tikwm_output)
            if os.path.exists(final_path) and os.path.getsize(final_path) > 1024:
                logger.info(f"tikwm-фолбэк успешно скачал {video_id}")
                return final_path
        except Exception as e:
            logger.warning(f"tikwm-фолбэк не удался для {video_id}: {e}")

    error_msg = (last_result.stderr.strip()[:500] if last_result else "нет деталей")
    logger.error(
        f"Скачивание не удалось для {video_id} после {len(attempts)} попыток "
        f"yt-dlp + tikwm. Финальная причина: {last_reason}. "
        f"STDERR: {error_msg}"
    )
    raise DownloadFailedError(
        last_reason,
        f"Все методы скачивания исчерпаны ({last_reason}): {error_msg}",
    )


def poll_sources(hashtags: list[str], accounts: list[str],
                  manual_urls: list[str] = None) -> int:
    """
    Один проход поллинга: обходит все источники, добавляет новые видео в БД
    со статусом 'discovered'. Возвращает количество вновь найденных видео.
    """
    found_items = []

    for tag in hashtags:
        try:
            found_items.extend(
                [{**item, "source_query": f"#{tag}"} for item in discover_by_hashtag(tag)]
            )
        except Exception as e:
            logger.error(f"Ошибка при опросе хэштега #{tag}: {e}")

    for acc in accounts:
        try:
            found_items.extend(
                [{**item, "source_query": f"@{acc}"} for item in discover_by_account(acc)]
            )
        except Exception as e:
            logger.error(f"Ошибка при опросе аккаунта @{acc}: {e}")

    if manual_urls:
        found_items.extend(
            [{**item, "source_query": "manual"} for item in discover_manual_urls(manual_urls)]
        )

    new_count = 0
    for item in found_items:
        is_new = db.upsert_discovered_video(
            video_id=item["video_id"],
            platform="tiktok",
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
                logger.debug(f"Не удалось отправить WS-событие discovery: {e}")

    return new_count