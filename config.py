"""Настройки бота (читаются из .env) и логирование."""
import datetime
import logging
import os
import re
import sys
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import telebot
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env", interpolate=False)


def env(name, default=None):
    """Значение из .env. Без default настройка обязательна."""
    value = os.environ.get(name, "").strip()
    if value:
        return value
    if default is None:
        sys.exit(f"Не задана настройка {name}. Скопируй .env.example в .env и заполни его.")
    return default


def env_int(name, default=None):
    value = env(name, None if default is None else str(default))
    try:
        return int(value)
    except ValueError:
        sys.exit(f"Настройка {name} должна быть целым числом, а сейчас: {value!r}")


def env_time(name, default):
    value = env(name, default)
    try:
        return datetime.datetime.strptime(value, "%H:%M").time()
    except ValueError:
        sys.exit(f"Настройка {name} должна быть временем вида 17:50, а сейчас: {value!r}")


# --- Telegram ---
TELEGRAM_TOKEN = env("TELEGRAM_BOT_TOKEN")
# Кому в личке с ботом доступно редактирование P.s.
ADMIN_ID = env_int("ADMIN_ID")
# Основная группа. ID чата и темы покажет команда /chatid.
SCHEDULE_CHAT_ID = env("SCHEDULE_CHAT_ID")
SCHEDULE_MESSAGE_THREAD_ID = env_int("SCHEDULE_THREAD_ID", 0) or None

# --- РУЗ СПбПУ: числа из ссылки ruz.spbstu.ru/faculty/<FACULTY>/groups/<GROUP> ---
RUZ_BASE_URL = "https://ruz.spbstu.ru"
RUZ_FACULTY_ID = env("RUZ_FACULTY_ID")
RUZ_GROUP_ID = env("RUZ_GROUP_ID")

# --- Стикер-реакция на слово (необязательно) ---
STICKER_SET_NAME = env("STICKER_SET_NAME", "")
STICKER_INDEX = env_int("STICKER_INDEX", 0)  # номер стикера в паке, с нуля
_trigger = env("STICKER_TRIGGER", "")
try:
    # Начало слова, ловится с любым окончанием и в любом регистре
    STICKER_TRIGGER_RE = (
        re.compile(rf"(?<!\w)(?:{_trigger})\w*", re.IGNORECASE)
        if _trigger and STICKER_SET_NAME else None
    )
except re.error as e:
    sys.exit(f"Ошибка в STICKER_TRIGGER: {e}")

# --- Время ---
# Сервер может стоять где угодно, а «сегодня» и «завтра» считаем по этому поясу.
_timezone = env("TIMEZONE", "Europe/Moscow")
try:
    TIMEZONE = ZoneInfo(_timezone)
except (ZoneInfoNotFoundError, ValueError):
    sys.exit(f"Неизвестный часовой пояс TIMEZONE={_timezone}. На Windows поможет: pip install tzdata")

# Когда отправлять расписание, если сегодня нет пар
FALLBACK_SEND_TIME = env_time("FALLBACK_SEND_TIME", "17:50")
# В это время бот пишет сам только без звука
QUIET_FROM = env_time("QUIET_FROM", "23:00")
QUIET_TO = env_time("QUIET_TO", "08:00")
# Сколько дней вперёд искать пары и следить за изменениями
MAX_LOOKAHEAD_DAYS = env_int("MAX_LOOKAHEAD_DAYS", 10)
# Как часто проверять, не появился ли более близкий день с парами
RECHECK_HOURS = env_int("RECHECK_HOURS", 5)
# Как часто искать изменения в расписании. 0 выключает уведомления
CHANGE_CHECK_MINUTES = env_int("CHANGE_CHECK_MINUTES", 30)
# Через сколько дней после даты удалять её P.s.
PS_KEEP_DAYS = env_int("PS_KEEP_DAYS", 14)


class _HideTokens(logging.Formatter):
    """Убирает токен бота из логов: он бывает в тексте сетевых ошибок."""

    _token = re.compile(r"\d{6,}:[\w-]{30,}")

    def format(self, record):
        return self._token.sub("<token>", super().format(record))


log = logging.getLogger("schedule_bot")


def setup_logging():
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_HideTokens("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    telebot.logger.handlers.clear()  # пусть пишет через общий обработчик
