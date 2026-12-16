"""Приватный журнал NutriClick: обновления Telegram, ответы бота и JPEG.

Данные лежат в SQLite в томе logs. Middleware связывает события одного
обновления, а локальный просмотр открывает эту цепочку по ссылке из письма.
"""

from __future__ import annotations

import asyncio
import base64
import calendar
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from typing import Any

from aiohttp import web
from aiogram.types import BufferedInputFile, Message, Update

logger = logging.getLogger(__name__)
LOG_DIR = Path(__file__).resolve().parent / "logs" / "interactions"
VIEW_PORT = 18765
TRACE_PATTERN = re.compile(r"[a-z0-9-]{1,80}")
VIEW_AUTH = web.AppKey("journal_auth", bytes)
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff"}


@dataclass
class Interaction:
    trace_id: str
    photos: set[str] = field(default_factory=set)


_interaction: ContextVar[Interaction | None] = ContextVar("interaction", default=None)
_bot_version: str | None = None
_viewer_available = False


# Создаёт общий идентификатор для обработчика update и его исходящих запросов.
@contextmanager
def interaction_scope(trace_id: str):
    current = Interaction(trace_id)
    token = _interaction.set(current)
    try:
        yield current
    finally:
        _interaction.reset(token)


# Возвращает стабильный ключ update, в том числе для глобального обработчика ошибок.
def update_trace(bot_id: int, update: Update) -> str:
    return f"tg-{bot_id}-{update.update_id}"


# Вычисляет начало доступного периода: ровно три календарных месяца назад в UTC.
def retention_cutoff(now: datetime | None = None) -> float:
    now = now or datetime.now(timezone.utc)
    year, month = divmod(now.year * 12 + now.month - 1 - 3, 12)
    day = min(now.day, calendar.monthrange(year, month + 1)[1])
    return now.replace(year=year, month=month + 1, day=day).timestamp()


# Открывает отдельное соединение SQLite для потока вызова.
def _connect() -> sqlite3.Connection:
    connection = sqlite3.connect(LOG_DIR / "events.sqlite3", timeout=5)
    connection.execute("PRAGMA secure_delete = ON")
    return connection


# Удаляет просроченные события и JPEG; SQLite повторно использует освобождённые страницы.
def purge_expired() -> int:
    with closing(_connect()) as connection, connection:
        return connection.execute(
            "DELETE FROM events WHERE created_at < ?", (retention_cutoff(),)
        ).rowcount


# Преобразует Telegram-вложения и прочие специальные значения для JSON-журнала.
def _json_value(value: Any) -> Any:
    if isinstance(value, BufferedInputFile):
        data = {"filename": value.filename, "size": len(value.data)}
        if (value.filename or "").lower().endswith(".txt"):
            data["text"] = value.data.decode("utf-8", errors="replace")
        return data
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


# Пишет событие синхронно; вызовы из middleware передаются в отдельный поток.
def record_event(
    kind: str,
    data: dict[str, Any],
    *,
    trace_id: str | None = None,
    photo: bytes | None = None,
) -> int | None:
    if _bot_version is None:
        return None
    current = _interaction.get()
    trace_id = trace_id or (current.trace_id if current else uuid.uuid4().hex)
    try:
        payload = json.dumps(data, ensure_ascii=False, default=_json_value)
        with closing(_connect()) as connection, connection:
            cursor = connection.execute(
                "INSERT INTO events(trace_id, created_at, kind, payload, photo) VALUES (?, ?, ?, ?, ?)",
                (trace_id, time.time(), kind, payload, photo),
            )
            return cursor.lastrowid
    except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
        logger.error("Журнал взаимодействий: запись %s не сохранена (%s)", kind, type(exc).__name__)
        return None


# Кладёт в журнал точную копию JPEG после подготовки для моделей.
def archive_photo(path: Path, file_id: str) -> None:
    current = _interaction.get()
    if _bot_version is None or (current and file_id in current.photos):
        return
    try:
        data = path.read_bytes()
    except OSError as exc:
        logger.error("Журнал взаимодействий: JPEG не прочитан (%s)", type(exc).__name__)
        return
    if record_event("telegram.photo", {"file_id": file_id, "bytes": len(data)}, photo=data):
        if current:
            current.photos.add(file_id)


# Находит изображение верхнего уровня в обновлении, включая фото как документ.
def _image_file_id(event: Update) -> str | None:
    message = event.event
    if not isinstance(message, Message):
        return None
    if message.photo:
        return message.photo[-1].file_id
    document = message.document
    if document and (
        (document.mime_type or "").startswith("image/")
        or Path(document.file_name or "").suffix.lower() in IMAGE_SUFFIXES
    ):
        return document.file_id
    return None


# Записывает все полученные update до фильтров и сохраняет фото, если обработчик
# сам не скачал его для распознавания (например, в режиме поддержки).
class IncomingJournal:
    # Принимает существующую функцию скачивания и подготовки фото.
    def __init__(self, download_photo):
        self.download_photo = download_photo

    # Оборачивает диспетчеризацию одного обновления.
    async def __call__(self, handler, event: Update, data: dict[str, Any]):
        bot = data["bot"]
        with interaction_scope(update_trace(bot.id, event)) as current:
            await asyncio.to_thread(
                record_event, "telegram.in", event.model_dump(mode="json", exclude_none=True)
            )
            try:
                return await handler(event, data)
            finally:
                try:
                    file_id = _image_file_id(event)
                    if file_id and file_id not in current.photos:
                        path = await self.download_photo(bot, file_id)
                        path.unlink(missing_ok=True)
                except Exception as exc:
                    await asyncio.to_thread(
                        record_event, "telegram.photo_error", {"error": type(exc).__name__}
                    )


# Записывает ответы, правки, кнопки и другие действия бота в Telegram, включая фоновые.
async def outgoing_journal(make_request, bot, method):
    name = method.__api_method__
    if name in {"getUpdates", "getMe", "getFile", "close", "logOut"}:
        return await make_request(bot, method)
    event = {"method": name, "request": method.model_dump(exclude_none=True)}
    try:
        response = await make_request(bot, method)
    except Exception as exc:
        event["error"] = type(exc).__name__
        await asyncio.to_thread(record_event, "telegram.out_error", event)
        raise
    event["message_id"] = getattr(response, "message_id", None)
    await asyncio.to_thread(record_event, "telegram.out", event)
    return response


# Сохраняет ошибку и возвращает ссылку на её цепочку и краткую сводку попыток.
def error_reference(message: str) -> tuple[str | None, str]:
    if _bot_version is None:
        return None, ""
    current = _interaction.get()
    trace = current.trace_id if current else uuid.uuid4().hex
    entry = record_event("error", {"message": message, "version": _bot_version}, trace_id=trace)
    if entry is None:
        return None, ""
    with closing(_connect()) as connection:
        rows = connection.execute(
            "SELECT payload FROM events WHERE trace_id = ? AND kind = 'model.attempt' ORDER BY id",
            (trace,),
        ).fetchall()
    attempts = [json.loads(row[0]) for row in rows]
    lines = [f"Версия бота: {_bot_version}", f"Цепочка журнала: {trace}"]
    lines.extend(
        f"{item['model']}: {item['result']} ({item['seconds']:.2f} с)" for item in attempts
    )
    link = f"http://127.0.0.1:{VIEW_PORT}/interaction/{trace}#event-{entry}" if _viewer_available else None
    return link, "\n".join(lines)


# Проверяет пароль просмотра. Сервер слушает только loopback и доступен через SSH.
@web.middleware
async def _require_password(request: web.Request, handler):
    supplied = request.headers.get("Authorization", "").encode("utf-8")
    if not hmac.compare_digest(supplied, request.app[VIEW_AUTH]):
        raise web.HTTPUnauthorized(headers={"WWW-Authenticate": 'Basic realm="NutriClick logs"'})
    response = await handler(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = "default-src 'none'; img-src 'self'"
    return response


# Читает цепочку событий или отдельное фото, исключая просроченные записи.
def _read_trace(trace: str, photo_id: int | None = None):
    with closing(_connect()) as connection:
        if photo_id is not None:
            return connection.execute(
                "SELECT photo FROM events WHERE trace_id = ? AND id = ? AND created_at >= ?",
                (trace, photo_id, retention_cutoff()),
            ).fetchone()
        return connection.execute(
            "SELECT id, created_at, kind, payload, photo IS NOT NULL FROM events "
            "WHERE trace_id = ? AND created_at >= ? ORDER BY id",
            (trace, retention_cutoff()),
        ).fetchall()


# Возвращает последние цепочки для просмотра взаимодействий без письма об ошибке.
def _recent_traces():
    with closing(_connect()) as connection:
        return connection.execute(
            "SELECT trace_id, MAX(created_at), COUNT(*) FROM events WHERE created_at >= ? "
            "GROUP BY trace_id ORDER BY MAX(id) DESC LIMIT 100",
            (retention_cutoff(),),
        ).fetchall()


# Показывает список недавних цепочек в закрытом просмотрщике.
async def _show_recent(request: web.Request) -> web.Response:
    rows = await asyncio.to_thread(_recent_traces)
    items = []
    for trace, created, count in rows:
        stamp = datetime.fromtimestamp(created, timezone.utc).isoformat(timespec="seconds")
        trace = escape(trace)
        items.append(f'<li><a href="/interaction/{trace}">{trace}</a> | {stamp} | {count}</li>')
    return web.Response(
        text='<!doctype html><meta charset="utf-8"><title>NutriClick logs</title>'
        '<h1>Последние взаимодействия</h1><ul>' + "".join(items) + "</ul>",
        content_type="text/html",
    )


# Показывает события цепочки и ссылки на подготовленные JPEG.
async def _show_trace(request: web.Request) -> web.Response:
    trace = request.match_info["trace"]
    if not TRACE_PATTERN.fullmatch(trace):
        raise web.HTTPNotFound()
    rows = await asyncio.to_thread(_read_trace, trace)
    if not rows:
        raise web.HTTPNotFound()
    sections = []
    for row_id, created, kind, payload, has_photo in rows:
        stamp = datetime.fromtimestamp(created, timezone.utc).isoformat(timespec="seconds")
        formatted = json.dumps(json.loads(payload), ensure_ascii=False, indent=2)
        photo_link = f'<p><a href="/interaction/{trace}/photo/{row_id}">JPEG</a></p>' if has_photo else ""
        sections.append(
            f'<section id="event-{row_id}"><h2>{stamp} {escape(kind)}</h2>'
            f'<pre>{escape(formatted)}</pre>{photo_link}</section>'
        )
    return web.Response(
        text=f'<!doctype html><meta charset="utf-8"><title>NutriClick logs</title>'
        f'<p><a href="/">Последние взаимодействия</a></p><h1>{trace}</h1>'
        + "".join(sections),
        content_type="text/html",
    )


# Отдаёт JPEG из той же приватной цепочки.
async def _show_photo(request: web.Request) -> web.Response:
    trace = request.match_info["trace"]
    photo_id = request.match_info["id"]
    if not TRACE_PATTERN.fullmatch(trace) or not re.fullmatch(r"[0-9]{1,18}", photo_id):
        raise web.HTTPNotFound()
    row = await asyncio.to_thread(_read_trace, trace, int(photo_id))
    if not row or row[0] is None:
        raise web.HTTPNotFound()
    return web.Response(body=row[0], content_type="image/jpeg")


# Готовит SQLite и пароль локального просмотрщика, сохраняя их в томе logs.
def _initialize() -> bytes:
    LOG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    password_file = LOG_DIR / "viewer-password"
    try:
        fd = os.open(password_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "w", encoding="ascii") as output:
            output.write(secrets.token_urlsafe(32) + "\n")
    password = password_file.read_text(encoding="ascii").strip()
    if not password:
        raise RuntimeError("Пустой пароль журнала взаимодействий")
    with closing(_connect()) as connection, connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, trace_id TEXT NOT NULL,
                created_at REAL NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL, photo BLOB
            );
            CREATE INDEX IF NOT EXISTS events_trace ON events(trace_id, id);
            CREATE INDEX IF NOT EXISTS events_created ON events(created_at);
            """
        )
    purge_expired()
    return b"Basic " + base64.b64encode(f"nutriclick:{password}".encode("ascii"))


# Запускает локальный просмотрщик из main и возвращает ресурс для остановки.
async def start_journal(version: str) -> web.AppRunner:
    global _bot_version, _viewer_available
    auth = await asyncio.to_thread(_initialize)
    app = web.Application(middlewares=[_require_password])
    app[VIEW_AUTH] = auth
    app.add_routes([
        web.get("/", _show_recent),
        web.get("/interaction/{trace}", _show_trace),
        web.get("/interaction/{trace}/photo/{id}", _show_photo),
    ])
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", VIEW_PORT).start()
    except OSError as exc:
        _viewer_available = False
        logger.error("Просмотр журнала недоступен на 127.0.0.1:%s (%s). Запись в SQLite продолжается", VIEW_PORT, exc)
    else:
        _viewer_available = True
    _bot_version = version
    return runner


# Удаляет старые записи раз в час в фоновом цикле бота.
async def journal_cleanup_loop() -> None:
    while True:
        await asyncio.sleep(3600)
        try:
            count = await asyncio.to_thread(purge_expired)
            if count:
                logger.info("Журнал взаимодействий: удалено записей %s", count)
        except sqlite3.Error as exc:
            logger.error("Журнал взаимодействий: очистка не удалась (%s)", type(exc).__name__)
