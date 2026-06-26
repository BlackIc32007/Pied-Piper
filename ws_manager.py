"""
Менеджер WebSocket-соединений для push-обновлений дашборда в реальном времени.

Работает из любого потока (в т.ч. фоновых collector/worker потоков, которые
не являются частью asyncio event loop FastAPI) через thread-safe очередь:
фоновые потоки кладут события в очередь синхронно, а отдельная asyncio-задача
в основном event loop'е разбирает очередь и рассылает события всем клиентам.

Исправления по сравнению с оригиналом:
- Очередь ограничена (maxsize=500): при переполнении старые события
  вытесняются, чтобы не допустить неограниченного роста памяти.
- Мёртвые соединения удаляются атомарно за один проход без вложенных циклов.
"""
import asyncio
import json
import logging
import queue
from typing import Any

from fastapi import WebSocket

logger = logging.getLogger("ws_manager")

_QUEUE_MAX = 500  # максимум событий в буфере; при переполнении самое старое дропается


class ConnectionManager:
    def __init__(self):
        self.active_connections: list[WebSocket] = []
        # thread-safe очередь — мост между синхронными фоновыми потоками
        # и асинхронным миром FastAPI/WebSocket.
        self._outbox: queue.Queue[dict] = queue.Queue(maxsize=_QUEUE_MAX)

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)
        logger.debug(f"WS подключён. Активных соединений: {len(self.active_connections)}")

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)
            logger.debug(f"WS отключён. Активных соединений: {len(self.active_connections)}")

    def push_event(self, event_type: str, payload: dict[str, Any]):
        """
        Синхронный метод — вызывается из фоновых потоков collector/worker.
        Кладёт событие в очередь без блокировки. При переполнении вытесняет
        самое старое событие (дропает его), чтобы не замораживать воркер.
        """
        event = {"type": event_type, "payload": payload}
        try:
            self._outbox.put_nowait(event)
        except queue.Full:
            try:
                self._outbox.get_nowait()  # освобождаем место, дропая старое
            except queue.Empty:
                pass
            try:
                self._outbox.put_nowait(event)
            except queue.Full:
                logger.warning(f"WS-очередь переполнена, событие {event_type} потеряно.")

    async def broadcaster_loop(self):
        """
        Фоновая asyncio-задача (запускается на старте приложения):
        вычитывает события из синхронной очереди и рассылает по всем
        открытым WebSocket-соединениям.
        """
        while True:
            try:
                event = self._outbox.get_nowait()
            except queue.Empty:
                await asyncio.sleep(0.3)
                continue

            if not self.active_connections:
                continue

            message = json.dumps(event, ensure_ascii=False)
            dead: list[WebSocket] = []

            for ws in list(self.active_connections):
                try:
                    await ws.send_text(message)
                except Exception:
                    dead.append(ws)

            for ws in dead:
                self.disconnect(ws)


manager = ConnectionManager()
