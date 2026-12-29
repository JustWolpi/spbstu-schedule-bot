"""Загрузка расписания с сайта РУЗ СПбПУ."""
import datetime
import json
import re
import time

import requests

from config import MAX_LOOKAHEAD_DAYS, RUZ_BASE_URL, RUZ_FACULTY_ID, RUZ_GROUP_ID, TIMEZONE, log

# Сколько секунд помнить скачанную неделю, чтобы не дёргать сайт при листании дней
WEEK_CACHE_TTL_SECONDS = 300

_STATE_RE = re.compile(r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\});\s*</script>", re.DOTALL)
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
}
_week_cache = {}  # (год, неделя) -> (время загрузки, данные)


class RuzUnavailable(Exception):
    """Сайт не ответил или прислал не то, что мы умеем разбирать."""


def local_now():
    return datetime.datetime.now(TIMEZONE)


def local_today():
    return local_now().date()


def date_url(d):
    return f"{RUZ_BASE_URL}/faculty/{RUZ_FACULTY_ID}/groups/{RUZ_GROUP_ID}?date={d.year}-{d.month}-{d.day}"


def teacher_url(teacher_id):
    return f"{RUZ_BASE_URL}/teachers/{teacher_id}"


def place_url(building_id, auditory_id):
    return f"{RUZ_BASE_URL}/places/{building_id}/{auditory_id}"


def _fetch_week_state(any_date_in_week):
    """JSON из window.__INITIAL_STATE__ для недели, либо None при ошибке."""
    week_key = tuple(any_date_in_week.isocalendar())[:2]
    cached = _week_cache.get(week_key)
    if cached and time.time() - cached[0] < WEEK_CACHE_TTL_SECONDS:
        return cached[1]

    try:
        response = requests.get(date_url(any_date_in_week), headers=_HEADERS, timeout=10)
        response.raise_for_status()
        state = json.loads(_STATE_RE.search(response.text).group(1))
    except (requests.RequestException, AttributeError, ValueError) as e:
        log.warning("РУЗ: не удалось загрузить неделю с %s: %s", any_date_in_week, e)
        return None

    _week_cache[week_key] = (time.time(), state)
    return state


def get_day_lessons(target_date):
    """Пары на дату (возможно, пустой список), либо None, если сайт недоступен."""
    state = _fetch_week_state(target_date)
    if state is None:
        return None

    # Когда пар нет, сайт может отдать [] или null вместо словаря
    data = (state.get("lessons") or {}).get("data")
    week_days = (data.get(RUZ_GROUP_ID) if isinstance(data, dict) else None) or []
    for day in week_days:
        if day.get("date") == target_date.isoformat():
            return sorted(day.get("lessons") or [], key=lambda l: l.get("time_start") or "")
    return []


def find_next_lesson_day(start_date, max_days=MAX_LOOKAHEAD_DAYS):
    """Ближайший день с парами начиная с start_date: (дата, пары) или (None, None).

    Бросает RuzUnavailable, если какой-то день проверить не удалось: иначе можно
    принять сбой сайта за отсутствие пар и объявить не тот день."""
    for offset in range(max_days + 1):
        day = start_date + datetime.timedelta(days=offset)
        lessons = get_day_lessons(day)
        if lessons is None:
            raise RuzUnavailable(f"не загрузилось расписание на {day}")
        if lessons:
            return day, lessons
    return None, None
