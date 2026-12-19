"""Хранит общий переключатель уведомлений NutriClick в постоянном Docker-томе.

Настройки бота сохраняют список Telegram ID с выключенными уведомлениями.
Отправители читают снимок из памяти, а запись заменяет JSON целиком.
"""

from __future__ import annotations

import json
import threading

from app_logging import LOG_DIR

_SETTINGS_PATH = LOG_DIR / "notification_settings.json"
_write_lock = threading.Lock()


# Загружает сохранённые отключения при старте бота.
def _load_muted_users() -> frozenset[int]:
    try:
        return frozenset(json.loads(_SETTINGS_PATH.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return frozenset()


_muted_users = _load_muted_users()


# Возвращает текущий статус для меню и проверок перед отправкой уведомлений.
def notifications_enabled(user_id: int) -> bool:
    return user_id not in _muted_users


# Сохраняет выбор из настроек до обновления снимка, общего для фоновых задач.
def set_notifications_enabled(user_id: int, enabled: bool) -> None:
    global _muted_users

    with _write_lock:
        if notifications_enabled(user_id) == enabled:
            return
        updated = _muted_users - {user_id} if enabled else _muted_users | {user_id}
        _SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        temp_path = _SETTINGS_PATH.with_suffix(".tmp")
        temp_path.write_text(json.dumps(sorted(updated)), encoding="utf-8")
        temp_path.replace(_SETTINGS_PATH)
        _muted_users = updated
