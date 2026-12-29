"""Поиск изменений в расписании: сравнивает его с тем, что бот видел раньше."""
import datetime
import html

from config import MAX_LOOKAHEAD_DAYS, log
from ruz import get_day_lessons, local_now, local_today
from storage import load_snapshot, save_snapshot

ADDED, REMOVED, CHANGED = "added", "removed", "changed"


def normalize(lesson):
    """Оставляет от пары только то, изменение чего важно."""
    rooms = []
    for room in lesson.get("auditories") or []:
        building = (room.get("building") or {}).get("name")
        rooms.append(", ".join(filter(None, [building, f"ауд. {room.get('name') or '-'}"])))
    return {
        "start": lesson.get("time_start") or "",
        "end": lesson.get("time_end") or "",
        "subject": (lesson.get("subject") or "").strip(),
        "type": ((lesson.get("typeObj") or {}).get("name") or "").strip(),
        "teachers": sorted((t.get("full_name") or "").strip() for t in lesson.get("teachers") or []),
        "rooms": sorted(rooms),
    }


def normalize_day(lessons):
    return sorted((normalize(lesson) for lesson in lessons), key=lambda item: list(item.values()))


def diff_day(old, new):
    """Список изменений за день: (вид, было, стало)."""
    old, new = list(old), list(new)
    for lesson in list(old):  # одинаковые пары вычёркиваем
        if lesson in new:
            old.remove(lesson)
            new.remove(lesson)

    # Остальные сопоставляем: от самого точного совпадения к менее точному.
    # Преподаватель и аудитория важны, когда в одно время занимаются подгруппы.
    changes = []
    for keys in (("subject", "type", "start", "teachers"), ("subject", "type", "start", "rooms"),
                 ("subject", "type", "start"), ("subject", "type", "teachers"), ("subject", "type"),
                 ("subject", "start")):
        for before in list(old):
            after = next((item for item in new if all(item[k] == before[k] for k in keys)), None)
            if after:
                old.remove(before)
                new.remove(after)
                changes.append((CHANGED, before, after))

    changes += [(REMOVED, lesson, None) for lesson in old]
    changes += [(ADDED, None, lesson) for lesson in new]
    return sorted(changes, key=lambda change: (change[1] or change[2])["start"])


class ChangeTracker:
    """Помнит расписание на ближайшие дни и находит в нём изменения.

    Изменение считается настоящим, только если его видно в двух проверках
    подряд: сайт иногда на время отдаёт пустой день."""

    def __init__(self):
        self._unconfirmed = {}  # {дата: новое расписание, увиденное один раз}

    @property
    def has_unconfirmed(self):
        return bool(self._unconfirmed)

    def check(self):
        """Подтверждённые изменения: {дата: (было, стало)}. Сохраняет их commit()."""
        today = local_today()
        known = {day: lessons for day, lessons in load_snapshot().items() if day >= today.isoformat()}
        confirmed = {}

        for offset in range(MAX_LOOKAHEAD_DAYS + 1):
            day = today + datetime.timedelta(days=offset)
            lessons = get_day_lessons(day)
            if lessons is None:
                log.warning("Проверка изменений прервана: РУЗ недоступен")
                return {}
            key, current = day.isoformat(), normalize_day(lessons)
            if key not in known:
                known[key] = current  # день впервые попал в поле зрения, сравнивать не с чем
            elif known[key] == current:
                self._unconfirmed.pop(key, None)
            elif self._unconfirmed.get(key) == current:
                confirmed[day] = (known[key], current)
            else:
                self._unconfirmed[key] = current

        self._unconfirmed = {day: item for day, item in self._unconfirmed.items() if day in known}
        save_snapshot(known)
        return confirmed

    def commit(self, confirmed):
        """Запоминает изменения, о которых уже сообщили."""
        known = load_snapshot()
        for day, (_, current) in confirmed.items():
            known[day.isoformat()] = current
            self._unconfirmed.pop(day.isoformat(), None)
        save_snapshot(known)


def _describe(kind, before, after):
    lesson = after or before
    title = f"{lesson['start']}-{lesson['end']} <b>{html.escape(lesson['subject'])}</b>"
    if lesson["type"]:
        title += f" ({html.escape(lesson['type'])})"
    rooms = html.escape("; ".join(lesson["rooms"]))

    if kind == ADDED:
        return f"➕ {title}" + (f"\n    {rooms}" if rooms else "")
    if kind == REMOVED:
        return f"❌ {title}"

    lines = [f"✏️ {title}"]
    if (before["start"], before["end"]) != (after["start"], after["end"]):
        lines.append(f"    время: было {before['start']}-{before['end']}")
    if before["type"] != after["type"]:
        lines.append(f"    тип: {html.escape(before['type'] or 'не указан')} → {html.escape(after['type'] or 'не указан')}")
    for field, name in (("rooms", "место"), ("teachers", "преподаватель")):
        if before[field] != after[field]:
            old_value, new_value = ("; ".join(item[field]) or "не указано" for item in (before, after))
            lines.append(f"    {name}: {html.escape(old_value)} → {html.escape(new_value)}")
    return "\n".join(lines)


def format_changes(confirmed, format_date, limit=3500):
    """Сообщение об изменениях, либо None, если сообщать не о чем."""
    now = local_now()
    blocks, hidden, size = [], 0, 0
    for day, (before, after) in sorted(confirmed.items()):
        if day < now.date():
            continue
        if day == now.date():  # начавшиеся пары уже никому не интересны
            before, after = (
                [item for item in lessons if item["start"] > now.strftime("%H:%M")]
                for lessons in (before, after)
            )
        lines = []
        for change in diff_day(before, after):
            line = _describe(*change)
            if size + len(line) > limit:
                hidden += 1
                continue
            size += len(line)
            lines.append(line)
        if lines:
            blocks.append(f"<b>{format_date(day)}</b>\n" + "\n".join(lines))
    if not blocks:
        return None
    if hidden:
        blocks.append(f"…и ещё изменений: {hidden}. Всё расписание: /week")
    return "🔔 <b>Изменения в расписании</b>\n\n" + "\n\n".join(blocks)
