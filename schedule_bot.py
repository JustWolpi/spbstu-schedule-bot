"""Telegram-бот с расписанием группы СПбПУ: показывает пары и сам присылает ближайший день."""
import datetime
import html
import re
import threading
import time

import telebot
from telebot.types import BotCommand, BotCommandScopeChat, InlineKeyboardButton, InlineKeyboardMarkup

from changes import ChangeTracker, format_changes
from config import (ADMIN_ID, CHANGE_CHECK_MINUTES, FALLBACK_SEND_TIME, MAX_LOOKAHEAD_DAYS, PS_KEEP_DAYS,
                    QUIET_FROM, QUIET_TO, RECHECK_HOURS, SCHEDULE_CHAT_ID, SCHEDULE_MESSAGE_THREAD_ID,
                    STICKER_INDEX, STICKER_SET_NAME, STICKER_TRIGGER_RE, TELEGRAM_TOKEN, log,
                    setup_logging)
from ruz import (RuzUnavailable, date_url, find_next_lesson_day, get_day_lessons, local_now, local_today,
                 place_url, teacher_url)
from storage import (cleanup_ps_notes, forget_sent_post, get_last_autopost, get_ps_note, load_chats,
                     load_ps_notes, load_sent_posts, register_sent_post, remove_chat, set_autopost,
                     set_last_autopost, set_ps_note, track_chat)
from telegram_api import RetryingBot, is_temporary

# Через сколько повторить, если РУЗ или Telegram недоступен
RETRY_INTERVAL_SECONDS = 10 * 60
# Как часто уточнять время окончания сегодняшних пар
SEND_TIME_REFRESH_SECONDS = 60 * 60

telebot.apihelper.ENABLE_MIDDLEWARE = True
bot = RetryingBot(TELEGRAM_TOKEN)

_sticker_id = None  # file_id стикера, чтобы не дёргать API каждый раз
_admin_waiting_ps_date = {}  # {ADMIN_ID: дата}, для которой ждём текст P.s.


def is_admin_dm(message_or_call):
    """Проверяет, что действие выполняет именно админ (ADMIN_ID) в личке с ботом."""
    user = getattr(message_or_call, "from_user", None)
    chat = (
        message_or_call.message.chat
        if hasattr(message_or_call, "message") and message_or_call.message
        else getattr(message_or_call, "chat", None)
    )
    return (
        user is not None
        and chat is not None
        and user.id == ADMIN_ID
        and chat.id == ADMIN_ID
        and chat.type == "private"
    )


def get_target_send_time():
    """Во сколько сегодня слать расписание: после последней пары либо в FALLBACK_SEND_TIME.

    None, если сайт недоступен и время определить не удалось."""
    lessons = get_day_lessons(local_today())
    if lessons is None:
        return None
    if lessons:
        try:
            hours, minutes = map(int, lessons[-1].get("time_end").split(":"))
            return datetime.time(hours, minutes)
        except (ValueError, AttributeError):
            pass
    return FALLBACK_SEND_TIME


def get_sticker_id():
    """file_id стикера для реакции на слово, либо None, если пак недоступен."""
    global _sticker_id
    if _sticker_id is None:
        try:
            _sticker_id = bot.get_sticker_set(STICKER_SET_NAME).stickers[STICKER_INDEX].file_id
        except Exception as e:
            log.warning("Не удалось получить стикер: %s", e)
    return _sticker_id


# ------------------------------------------------------------------
# Форматирование дат и красивого расписания дня (HTML для Telegram)
# ------------------------------------------------------------------
_MONTHS_GENITIVE_SHORT = {
    1: "янв.", 2: "февр.", 3: "мар.", 4: "апр.", 5: "мая", 6: "июн.",
    7: "июл.", 8: "авг.", 9: "сент.", 10: "окт.", 11: "нояб.", 12: "дек.",
}
_WEEKDAYS_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


def format_date_human(d):
    return f"{d.day:02d} {_MONTHS_GENITIVE_SHORT[d.month]}, {_WEEKDAYS_SHORT[d.weekday()]}"


def format_lessons_html(target_date, lessons, label=None):
    """
    Строит HTML-сообщение для Telegram (parse_mode='HTML').
    Если передан label (например "Расписание на завтра" или
    "Ближайшее расписание на"), он добавляется перед датой в первой
    строке — используется для автопост-сообщений.
    Если для target_date задан P.s., он дописывается в самом низу.
    """
    date_link = f'<a href="{date_url(target_date)}">{format_date_human(target_date)}</a>'
    if label:
        lines = [f"<b>{html.escape(label)} {date_link}</b>"]
    else:
        lines = [f"<b>{date_link}</b>"]

    if not lessons:
        lines.append("Пар нет")
    else:
        for lesson in lessons:
            subj = html.escape(lesson.get("subject", "") or "")
            t_start = html.escape(lesson.get("time_start") or "")
            t_end = html.escape(lesson.get("time_end") or "")
            ltype = html.escape((lesson.get("typeObj") or {}).get("name") or "")

            groups = lesson.get("groups", []) or []
            groups_str = ", ".join(html.escape(g.get("name", "")) for g in groups if g.get("name"))

            lines.append("")
            lines.append(f"• {t_start}-{t_end} <b>{subj}</b>")
            if ltype:
                lines.append(ltype)
            if groups_str:
                lines.append(f"Группы: {groups_str}")

            for t in (lesson.get("teachers") or []):
                name = html.escape((t.get("full_name") or "").strip())
                if not name:
                    continue
                tid = t.get("id")
                lines.append(f'<a href="{teacher_url(tid)}">{name}</a>' if tid else name)

            for a in (lesson.get("auditories") or []):
                bld = a.get("building", {}) or {}
                bld_name = html.escape(bld.get("name", "-") or "-")
                addr = bld.get("address", "")
                room = html.escape(a.get("name", "-") or "-")

                place_text = bld_name
                if addr:
                    place_text += f", {html.escape(addr)}"
                place_text += f", ауд. {room}"

                bld_id, aud_id = bld.get("id"), a.get("id")
                if bld_id and aud_id:
                    lines.append(f'<a href="{place_url(bld_id, aud_id)}">{place_text}</a>')
                else:
                    lines.append(place_text)

    ps_note = get_ps_note(target_date)
    if ps_note:
        lines.append("")
        lines.append(f"P.s. {html.escape(ps_note)}")

    return "\n".join(lines)


def build_day_keyboard(target_date, chat_id=None):
    markup = InlineKeyboardMarkup()
    prev_d = target_date - datetime.timedelta(days=1)
    next_d = target_date + datetime.timedelta(days=1)
    markup.row(
        InlineKeyboardButton("◀️", callback_data=f"day:{prev_d.isoformat()}"),
        InlineKeyboardButton("Сегодня", callback_data=f"day:{local_today().isoformat()}"),
        InlineKeyboardButton("▶️", callback_data=f"day:{next_d.isoformat()}"),
    )
    # В личке с админом добавляем кнопку быстрого редактирования P.s. для этого дня
    if str(chat_id) == str(ADMIN_ID):
        markup.row(
            InlineKeyboardButton(
                "✏️ Добавить / изменить P.s.",
                callback_data=f"ps_pick:{target_date.isoformat()}",
            )
        )
    return markup


def _safe_edit_message_text(text, chat_id, message_id, **kwargs):
    """
    Как bot.edit_message_text, но не падает, если пытаемся заменить
    сообщение на точно такой же текст/клавиатуру (например, дважды
    подряд нажали одну и ту же стрелку навигации по дням) — Telegram
    в этом случае просто отвечает ошибкой, которую можно спокойно
    проигнорировать.
    """
    try:
        bot.edit_message_text(text, chat_id, message_id, **kwargs)
    except telebot.apihelper.ApiTelegramException as e:
        if "message is not modified" not in str(e):
            raise


def update_all_posts_for_date(target_date):
    """
    Обновляет все отправленные посты с расписанием на target_date.
    Возвращает число обновлённых либо None, если РУЗ недоступен.
    """
    lessons = get_day_lessons(target_date)
    if lessons is None:
        return None

    updated_count = 0
    for entry in load_sent_posts():
        if entry.get("date") != target_date.isoformat():
            continue
        chat_id, message_id = entry.get("chat_id"), entry.get("message_id")
        markup = build_day_keyboard(target_date, chat_id=chat_id) if entry.get("has_keyboard") else None
        try:
            _safe_edit_message_text(
                format_lessons_html(target_date, lessons, label=entry.get("label")),
                chat_id, message_id, parse_mode="HTML",
                reply_markup=markup, disable_web_page_preview=True,
            )
            updated_count += 1
        except Exception as e:
            log.warning("Не удалось обновить пост %s в чате %s: %s", message_id, chat_id, e)
            gone = ("message to edit not found", "chat not found", "bot was blocked", "message can't be edited")
            if any(reason in str(e).lower() for reason in gone):
                forget_sent_post(chat_id, message_id)
    return updated_count


def send_day_schedule(chat_id, target_date, message_id=None, thread_id=None):
    lessons = get_day_lessons(target_date)
    markup = build_day_keyboard(target_date, chat_id=chat_id)
    if lessons is None:
        text = f"Не удалось загрузить расписание на {format_date_human(target_date)}. Сайт РУЗ недоступен?"
        if message_id:
            _safe_edit_message_text(text, chat_id, message_id, reply_markup=markup)
        else:
            bot.send_message(chat_id, text, reply_markup=markup, message_thread_id=thread_id)
        return

    text = format_lessons_html(target_date, lessons)
    if message_id:
        _safe_edit_message_text(
            text, chat_id, message_id, parse_mode="HTML",
            reply_markup=markup, disable_web_page_preview=True,
        )
        register_sent_post(chat_id, message_id, target_date, label=None, has_keyboard=True)
    else:
        sent = bot.send_message(
            chat_id, text, parse_mode="HTML",
            reply_markup=markup, disable_web_page_preview=True,
            message_thread_id=thread_id,
        )
        register_sent_post(chat_id, sent.message_id, target_date, label=None, has_keyboard=True)


# ------------------------------------------------------------------
# Сводка на неделю
# ------------------------------------------------------------------
def week_start(d):
    return d - datetime.timedelta(days=d.weekday())


def default_week():
    """Текущая неделя, а в воскресенье уже следующая."""
    today = local_today()
    return week_start(today + datetime.timedelta(days=1)) if today.weekday() == 6 else week_start(today)


def format_week_html(monday, days):
    """days: список (дата, пары) за неделю."""
    sunday = monday + datetime.timedelta(days=6)
    lines = [f'<b><a href="{date_url(monday)}">Неделя {monday:%d.%m} – {sunday:%d.%m}</a></b>']
    for day, lessons in days:
        note = get_ps_note(day)
        if not lessons and not note:
            continue
        lines += ["", f"<b>{format_date_human(day)}</b>"]
        for lesson in lessons:
            line = f"{lesson.get('time_start') or ''}-{lesson.get('time_end') or ''} {lesson.get('subject') or ''}"
            kind = (lesson.get("typeObj") or {}).get("name")
            if kind:
                line += f" ({kind})"
            rooms = [a.get("name") for a in lesson.get("auditories") or [] if a.get("name")]
            if rooms:
                line += f", ауд. {', '.join(rooms)}"
            lines.append(html.escape(line))
        if note:
            lines.append(f"<i>P.s. {html.escape(note)}</i>")
    if len(lines) == 1:
        lines += ["", "Пар нет"]
    return "\n".join(lines)


def build_week_keyboard(monday):
    def button(text, day):
        return InlineKeyboardButton(text, callback_data=f"week:{day.isoformat()}")

    markup = InlineKeyboardMarkup()
    markup.row(
        button("◀️", monday - datetime.timedelta(days=7)),
        button("Эта неделя", week_start(local_today())),
        button("▶️", monday + datetime.timedelta(days=7)),
    )
    return markup


def send_week_schedule(chat_id, monday, message_id=None, thread_id=None):
    dates = [monday + datetime.timedelta(days=i) for i in range(7)]
    days = [(day, get_day_lessons(day)) for day in dates]
    if any(lessons is None for _, lessons in days):
        text = "Не удалось загрузить расписание на неделю: сайт РУЗ сейчас недоступен."
    else:
        text = format_week_html(monday, days)
    options = {
        "parse_mode": "HTML",
        "reply_markup": build_week_keyboard(monday),
        "disable_web_page_preview": True,
    }
    if message_id:
        _safe_edit_message_text(text, chat_id, message_id, **options)
    else:
        bot.send_message(chat_id, text, message_thread_id=thread_id, **options)


# ------------------------------------------------------------------
# Разбор даты из явного аргумента команды /day ("завтра", "04.09", ...)
# ------------------------------------------------------------------
def parse_date_argument(text):
    text = text.strip().lower()
    today = local_today()

    if text in ("сегодня", "today"):
        return today
    if text in ("завтра", "tomorrow"):
        return today + datetime.timedelta(days=1)
    if text in ("послезавтра",):
        return today + datetime.timedelta(days=2)

    for fmt in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            parsed = datetime.datetime.strptime(text, fmt)
        except ValueError:
            continue
        return parsed.date()

    # "ДД.ММ" без года — парсим отдельно с явным годом, чтобы не ловить
    # DeprecationWarning из-за неоднозначности (и корректно поддержать 29.02)
    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})", text)
    if m:
        day, month = int(m.group(1)), int(m.group(2))
        try:
            candidate = datetime.date(today.year, month, day)
        except ValueError:
            return None
        # если дата "в этом году" уже далеко в прошлом — считаем, что
        # имелся в виду следующий год (напр. "05.01" в декабре)
        if (today - candidate).days > 180:
            try:
                candidate = candidate.replace(year=candidate.year + 1)
            except ValueError:
                return None
        return candidate

    return None


# ------------------------------------------------------------------
# Разбор свободного текста в чате: "расписание", "расписание завтра",
# "расписание на завтра", "расписание на сегодня" и т.п.
#
# Специально НЕ реагируем на голые слова "завтра"/"послезавтра"/
# "сегодня" сами по себе — в общем чате их пишут по десятку разных
# поводов, не связанных с расписанием, и бот только мешал бы.
# Реагируем только если в сообщении явно есть корень "расписан*".
# ------------------------------------------------------------------
SCHEDULE_TRIGGER_RE = re.compile(r"расписан\w*", re.IGNORECASE)
_DATE_TOKEN_RE = re.compile(r"\d{1,2}\.\d{1,2}(?:\.\d{2,4})?|\d{4}-\d{2}-\d{2}")


def parse_week_free_text(text):
    """Понедельник нужной недели для «расписание на (следующую) неделю», иначе None."""
    t = text.lower()
    if not SCHEDULE_TRIGGER_RE.search(t) or not re.search(r"\bнедел", t):
        return None
    if "следующ" in t:
        return week_start(local_today()) + datetime.timedelta(days=7)
    return default_week()


def parse_schedule_free_text(text):
    """
    Возвращает date, если сообщение похоже на просьбу прислать
    расписание (есть слово "расписание"), иначе None — тогда бот
    ничего не отвечает.
    """
    t = text.strip().lower()
    if not SCHEDULE_TRIGGER_RE.search(t):
        return None

    if "послезавтра" in t:
        return local_today() + datetime.timedelta(days=2)
    if "завтра" in t:
        return local_today() + datetime.timedelta(days=1)
    if "сегодня" in t:
        return local_today()

    m = _DATE_TOKEN_RE.search(t)
    if m:
        parsed = parse_date_argument(m.group(0))
        if parsed is not None:
            return parsed

    # просто "расписание" без уточнения дня — считаем, что на сегодня
    return local_today()


# ------------------------------------------------------------------
# Автопостинг расписания и уведомления об изменениях
# ------------------------------------------------------------------
def _is_quiet_time():
    now = local_now().time()
    if QUIET_FROM <= QUIET_TO:
        return QUIET_FROM <= now < QUIET_TO
    return now >= QUIET_FROM or now < QUIET_TO


def _recipients():
    """Кому бот пишет сам: (ключ, чат, тема). Основная группа подписана всегда."""
    return [(MAIN_CHAT_AUTOPOST_KEY, SCHEDULE_CHAT_ID, SCHEDULE_MESSAGE_THREAD_ID)] + [
        (chat_id, chat_id, entry.get("thread_id"))
        for chat_id, entry in load_chats().items() if entry.get("autopost", True)
    ]


def _broadcast_to(chat_id, thread_id, text, parse_mode=None):
    """
    Отправляет сообщение от имени бота, ночью без звука.
    Возвращает Message либо None, если этому чату писать нельзя.
    При временном сбое бросает исключение: отправку стоит повторить.
    """
    options = {
        "parse_mode": parse_mode,
        "disable_web_page_preview": True,
        "disable_notification": _is_quiet_time(),
    }
    try:
        try:
            return bot.send_message(chat_id, text, message_thread_id=thread_id, **options)
        except Exception as e:
            # Тему удалили или пересоздали: пишем в общий чат, чтобы не потерять сообщение
            if thread_id is None or "message thread not found" not in str(e).lower():
                raise
            log.warning(
                "Тема %s в чате %s не найдена, пишу в общий чат. "
                "Верный ID темы покажет команда /chatid внутри неё.", thread_id, chat_id,
            )
            return bot.send_message(chat_id, text, **options)
    except Exception as e:
        log.error("Не удалось отправить в чат %s: %s", chat_id, e)
        if is_temporary(e):
            raise
        reason = str(e).lower()
        if any(text in reason for text in ("chat not found", "bot was blocked", "kicked")):
            remove_chat(chat_id)
        return None


MAIN_CHAT_AUTOPOST_KEY = "main"
NO_LESSONS = "no_lessons"  # отметка вместо даты: чат уже знает, что пар пока нет


def autopost_label(target_date):
    days_ahead = (target_date - local_today()).days
    if days_ahead == 1:
        return "Расписание на завтра"
    if days_ahead == 2:
        return "Расписание на послезавтра"
    return "Ближайшее расписание на"


def _should_send(previous, current, only_if_earlier):
    """previous и current: дата в ISO-формате, NO_LESSONS или None."""
    if previous == current:
        return False
    if not only_if_earlier:
        return True
    # Внеплановая проверка: пишем, если пары появились после «пар нет»
    # или ближайший день стал ближе. ISO-даты можно сравнивать как строки.
    if previous is None or current == NO_LESSONS:
        return False
    return previous == NO_LESSONS or current < previous


def send_autopost_schedule(only_if_earlier=False):
    """
    Рассылает ближайшее расписание по всем чатам с автопостингом.
    Возвращает False, если РУЗ или Telegram недоступен и стоит повторить позже.
    """
    try:
        target_date, lessons = find_next_lesson_day(local_today() + datetime.timedelta(days=1))
    except RuzUnavailable as e:
        log.warning("Автопост отложен: %s", e)
        return False

    if target_date is None:
        current, label, parse_mode = NO_LESSONS, None, None
        text = (
            f"В ближайшие {MAX_LOOKAHEAD_DAYS} дней пар не нашлось. "
            "Пришлю расписание, когда они появятся."
        )
    else:
        current, label, parse_mode = target_date.isoformat(), autopost_label(target_date), "HTML"
        text = format_lessons_html(target_date, lessons, label=label)

    all_sent = True
    for key, chat_id, thread_id in _recipients():
        if not _should_send(get_last_autopost(key), current, only_if_earlier):
            continue
        try:
            sent = _broadcast_to(chat_id, thread_id, text, parse_mode)
        except Exception:  # сеть подвела: остальным чатам пробуем, этому повторим позже
            all_sent = False
            continue
        if sent is None:
            continue
        set_last_autopost(key, current)  # сразу, чтобы сбой посередине не дал дублей
        if target_date is not None:
            register_sent_post(sent.chat.id, sent.message_id, target_date, label=label)
    return all_sent


class ChangeNotifier:
    """Сообщает чатам с автопостингом, что расписание изменилось."""

    def __init__(self):
        self.tracker = ChangeTracker()
        self._notified = set()  # кому уже ушло текущее сообщение, на случай повтора

    def run(self):
        """Возвращает False, если проверку стоит повторить пораньше."""
        confirmed = self.tracker.check()
        if not confirmed:
            return not self.tracker.has_unconfirmed

        text = format_changes(confirmed, format_date_human)
        if text:
            all_sent = True
            for key, chat_id, thread_id in _recipients():
                if (key, text) in self._notified:
                    continue
                try:
                    _broadcast_to(chat_id, thread_id, text, "HTML")
                    self._notified.add((key, text))
                except Exception:
                    all_sent = False
            if not all_sent:
                return False

        self.tracker.commit(confirmed)
        self._notified.clear()
        for day in confirmed:  # старые посты тоже должны показывать новое расписание
            update_all_posts_for_date(day)
        return not self.tracker.has_unconfirmed


# ------------------------------------------------------------------
# Админ-меню управления P.s. (только для ADMIN_ID в личке)
# ------------------------------------------------------------------
def _build_ps_dates_keyboard():
    today = local_today()
    notes = load_ps_notes()
    sent_dates = {entry.get("date") for entry in load_sent_posts()}

    # Собираем ближайшие 7 дней + любые будущие даты, на которые уже ушёл автопост
    candidate_dates = {today + datetime.timedelta(days=i) for i in range(7)}
    for d_str in sent_dates:
        if d_str:
            try:
                d_obj = datetime.date.fromisoformat(d_str)
                if d_obj >= today:
                    candidate_dates.add(d_obj)
            except ValueError:
                pass

    markup = InlineKeyboardMarkup()
    for d in sorted(candidate_dates):
        iso = d.isoformat()
        delta = (d - today).days
        if delta == 0:
            rel = " (сегодня)"
        elif delta == 1:
            rel = " (завтра)"
        elif delta == 2:
            rel = " (послезавтра)"
        else:
            rel = ""

        badges = ""
        if iso in sent_dates:
            badges += " 📨"
        if iso in notes:
            badges += " ✏️"

        btn_text = f"{format_date_human(d)}{rel}{badges}"
        markup.row(InlineKeyboardButton(btn_text, callback_data=f"ps_pick:{iso}"))

    markup.row(InlineKeyboardButton("❌ Закрыть", callback_data="ps_cancel"))
    return markup


def _build_ps_action_keyboard(target_date):
    markup = InlineKeyboardMarkup()
    if get_ps_note(target_date):
        markup.row(
            InlineKeyboardButton("🗑 Удалить P.s.", callback_data=f"ps_del:{target_date.isoformat()}")
        )
    markup.row(
        InlineKeyboardButton("⬅️ К выбору дня", callback_data="ps_menu"),
        InlineKeyboardButton("❌ Отмена", callback_data="ps_cancel"),
    )
    return markup


def _apply_and_report_ps(chat_id, target_date, ps_text):
    set_ps_note(target_date, ps_text)
    saved = get_ps_note(target_date) is not None
    updated_count = update_all_posts_for_date(target_date)

    day = format_date_human(target_date)
    text = f"✅ <b>P.s. для {day} сохранён!</b>\n" if saved else f"🗑 <b>P.s. для {day} удалён.</b>\n"
    lessons = get_day_lessons(target_date)
    if updated_count is None or lessons is None:
        text += (
            "⚠️ Сайт РУЗ недоступен, поэтому уже отправленные посты не обновлены. "
            "Повтори команду позже, а в новых постах изменение появится само."
        )
    else:
        text += f"Обновлено уже отправленных постов: <b>{updated_count}</b>"
        if saved:
            preview = format_lessons_html(target_date, lessons, label=autopost_label(target_date))
            text += f"\n\n<b>Как теперь выглядит пост:</b>\n\n{preview}"

    bot.send_message(chat_id, text, parse_mode="HTML", disable_web_page_preview=True)


# ------------------------------------------------------------------
# Обработчики команд и колбэков
# ------------------------------------------------------------------
@bot.callback_query_handler(func=lambda call: call.data.startswith("day:"))
def handle_day_nav(call):
    date_str = call.data.split("day:", 1)[1]
    try:
        target_date = datetime.date.fromisoformat(date_str)
    except ValueError:
        bot.answer_callback_query(call.id, "Некорректная дата")
        return
    bot.answer_callback_query(call.id)
    if call.message is None:  # сообщение с кнопкой слишком старое
        return
    send_day_schedule(call.message.chat.id, target_date, message_id=call.message.message_id)


@bot.callback_query_handler(func=lambda call: call.data.startswith("week:"))
def handle_week_nav(call):
    bot.answer_callback_query(call.id)
    if call.message is None:
        return
    monday = week_start(datetime.date.fromisoformat(call.data.split(":", 1)[1]))
    send_week_schedule(call.message.chat.id, monday, message_id=call.message.message_id)


@bot.callback_query_handler(func=lambda call: call.data.startswith("ps_"))
def handle_ps_callbacks(call):
    if not is_admin_dm(call):
        bot.answer_callback_query(call.id, "Доступно только администратору в личке с ботом.", show_alert=True)
        return

    data = call.data

    if data == "ps_cancel":
        _admin_waiting_ps_date.pop(ADMIN_ID, None)
        bot.answer_callback_query(call.id, "Отменено")
        _safe_edit_message_text(
            "Редактирование P.s. отменено.",
            call.message.chat.id,
            call.message.message_id,
        )
        return

    if data == "ps_menu":
        _admin_waiting_ps_date.pop(ADMIN_ID, None)
        bot.answer_callback_query(call.id)
        _safe_edit_message_text(
            "Выбери день расписания, для которого нужно добавить или изменить <b>P.s.</b>\n"
            "<i>(📨 — пост уже отправлялся, ✏️ — уже есть P.s.)</i>:",
            call.message.chat.id,
            call.message.message_id,
            parse_mode="HTML",
            reply_markup=_build_ps_dates_keyboard(),
        )
        return

    if data.startswith("ps_pick:"):
        date_str = data.split("ps_pick:", 1)[1]
        try:
            target_date = datetime.date.fromisoformat(date_str)
        except ValueError:
            bot.answer_callback_query(call.id, "Некорректная дата")
            return

        _admin_waiting_ps_date[ADMIN_ID] = target_date
        current_ps = get_ps_note(target_date)
        current_block = (
            f"\nТекущий P.s.: <code>P.s. {html.escape(current_ps)}</code>\n"
            if current_ps
            else "\nСейчас P.s. для этого дня не задан.\n"
        )

        bot.answer_callback_query(call.id)
        bot.send_message(
            call.message.chat.id,
            f"Выбран день: <b>{format_date_human(target_date)}</b>"
            f"{current_block}\n"
            "Отправь следующим сообщением текст для P.s. "
            "(например: <code>лекции не будет</code>):",
            parse_mode="HTML",
            reply_markup=_build_ps_action_keyboard(target_date),
        )
        return

    if data.startswith("ps_del:"):
        date_str = data.split("ps_del:", 1)[1]
        try:
            target_date = datetime.date.fromisoformat(date_str)
        except ValueError:
            bot.answer_callback_query(call.id, "Некорректная дата")
            return

        _admin_waiting_ps_date.pop(ADMIN_ID, None)
        bot.answer_callback_query(call.id, "P.s. удалён")
        _apply_and_report_ps(call.message.chat.id, target_date, None)


@bot.middleware_handler(update_types=['message'])
def track_chat_middleware(bot_instance, message):
    """
    Срабатывает на КАЖДОЕ входящее сообщение (раньше обычных
    обработчиков команд/текста) и молча регистрирует чат в реестре,
    если он ещё не встречался — чтобы автопостинг по умолчанию
    заработал в нём сразу, без отдельной команды /autopost_on.
    """
    if message.content_type != 'text':
        return
    try:
        track_chat(message.chat.id, message.message_thread_id)
    except Exception as e:
        log.error("Не удалось запомнить чат %s: %s", message.chat.id, e)


@bot.message_handler(commands=['ps'])
def cmd_ps(message):
    if not is_admin_dm(message):
        return

    _admin_waiting_ps_date.pop(ADMIN_ID, None)
    parts = message.text.split(maxsplit=2)

    # Быстрый вариант: /ps завтра лекции не будет (или /ps 29.10 лекции не будет)
    if len(parts) >= 3:
        target_date = parse_date_argument(parts[1])
        if target_date is not None:
            _apply_and_report_ps(message.chat.id, target_date, parts[2])
            return

    # Если передана только дата (/ps завтра или /ps 29.10) — сразу открываем ввод для неё
    if len(parts) == 2:
        target_date = parse_date_argument(parts[1])
        if target_date is not None:
            _admin_waiting_ps_date[ADMIN_ID] = target_date
            current_ps = get_ps_note(target_date)
            current_block = (
                f"\nТекущий P.s.: <code>P.s. {html.escape(current_ps)}</code>\n"
                if current_ps
                else "\nСейчас P.s. для этого дня не задан.\n"
            )
            bot.reply_to(
                message,
                f"Выбран день: <b>{format_date_human(target_date)}</b>"
                f"{current_block}\n"
                "Отправь следующим сообщением текст для P.s. "
                "(например: <code>лекции не будет</code>):",
                parse_mode="HTML",
                reply_markup=_build_ps_action_keyboard(target_date),
            )
            return

    bot.reply_to(
        message,
        "Выбери день расписания, для которого нужно добавить или изменить <b>P.s.</b>\n"
        "<i>(📨 — пост уже отправлялся, ✏️ — уже есть P.s.)</i>:",
        parse_mode="HTML",
        reply_markup=_build_ps_dates_keyboard(),
    )


@bot.message_handler(commands=['start', 'help'])
def cmd_help(message):
    _admin_waiting_ps_date.pop(message.from_user.id if message.from_user else None, None)
    admin_extra = (
        "\n👑 Команда администратора (только в личке):\n"
        "/ps — выбрать день и добавить/изменить P.s. во всех отправленных постах "
        "(или быстро: /ps завтра лекции не будет)\n"
        if is_admin_dm(message)
        else ""
    )
    bot.reply_to(
        message,
        "Расписание группы.\n\n"
        "Команды:\n"
        "/today — расписание на сегодня\n"
        f"/next — ближайший день с парами (до {MAX_LOOKAHEAD_DAYS} дней вперёд)\n"
        "/day <дата> — расписание на конкретный день "
        "(например /day 04.09 или /day завтра)\n"
        "/week — сводка на неделю (или /week 04.09)\n"
        "/autopost_on — включить автопостинг расписания в этом чате\n"
        "/autopost_off — выключить автопостинг расписания в этом чате\n"
        f"{admin_extra}\n"
        "Можно и без команд: «расписание», «расписание на завтра», "
        "«расписание на неделю».\n\n"
        "Каждый день после последней пары (а если пар не было, в "
        f"{FALLBACK_SEND_TIME:%H:%M}) бот сам присылает ближайшее расписание. "
        "Ещё он сообщает, если пару добавили, отменили или перенесли, "
        "сменилась аудитория или преподаватель. Выключить всё это в чате "
        "можно командой /autopost_off, включить обратно — /autopost_on."
    )


@bot.message_handler(commands=['today'])
def cmd_today(message):
    _admin_waiting_ps_date.pop(message.from_user.id if message.from_user else None, None)
    send_day_schedule(message.chat.id, local_today(), thread_id=message.message_thread_id)


@bot.message_handler(commands=['chatid'])
def cmd_chatid(message):
    thread_id = message.message_thread_id
    if thread_id:
        bot.reply_to(message, f"ID чата: {message.chat.id}\nID топика: {thread_id}")
    else:
        bot.reply_to(message, f"ID чата: {message.chat.id}")


@bot.message_handler(commands=['next'])
def cmd_next(message):
    _admin_waiting_ps_date.pop(message.from_user.id if message.from_user else None, None)
    try:
        target_date, lessons = find_next_lesson_day(local_today())
    except RuzUnavailable:
        bot.reply_to(message, "Не удалось загрузить расписание: сайт РУЗ сейчас недоступен.")
        return
    if target_date is None:
        bot.reply_to(message, f"В ближайшие {MAX_LOOKAHEAD_DAYS} дней пар не нашлось.")
        return
    text = format_lessons_html(target_date, lessons)
    markup = build_day_keyboard(target_date, chat_id=message.chat.id)
    sent = bot.send_message(
        message.chat.id, text, parse_mode="HTML",
        reply_markup=markup, disable_web_page_preview=True,
        message_thread_id=message.message_thread_id,
    )
    register_sent_post(
        message.chat.id, sent.message_id, target_date, label=None, has_keyboard=True
    )


@bot.message_handler(commands=['week'])
def cmd_week(message):
    _admin_waiting_ps_date.pop(message.from_user.id if message.from_user else None, None)
    parts = message.text.split(maxsplit=1)
    monday = default_week()
    if len(parts) > 1:
        target_date = parse_date_argument(parts[1])
        if target_date is None:
            bot.reply_to(message, "Использование: /week или /week <дата>, например /week 04.09")
            return
        monday = week_start(target_date)
    send_week_schedule(message.chat.id, monday, thread_id=message.message_thread_id)


@bot.message_handler(commands=['day'])
def cmd_day(message):
    _admin_waiting_ps_date.pop(message.from_user.id if message.from_user else None, None)
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        bot.reply_to(message, "Использование: /day <дата>, например /day 04.09, /day 2026-09-04 или /day завтра")
        return
    target_date = parse_date_argument(parts[1])
    if target_date is None:
        bot.reply_to(message, "Не понял дату. Форматы: ДД.ММ, ДД.ММ.ГГГГ, ГГГГ-ММ-ДД, «сегодня», «завтра», «послезавтра»")
        return
    send_day_schedule(message.chat.id, target_date, thread_id=message.message_thread_id)


@bot.message_handler(commands=['autopost_on'])
def cmd_autopost_on(message):
    chat_id = message.chat.id
    if str(chat_id) == str(SCHEDULE_CHAT_ID):
        bot.reply_to(message, "В этом чате автопостинг включён всегда, отдельно включать не нужно.")
        return
    set_autopost(chat_id, True)
    bot.reply_to(
        message,
        "Автопостинг в этом чате включён (он и так включается сам по "
        "умолчанию при первом сообщении боту). Ближайшее расписание "
        "будет само появляться здесь сразу после конца пар (или в "
        f"{FALLBACK_SEND_TIME:%H:%M}, если пар не было), а с ним и сообщения об "
        "изменениях. Отключить — /autopost_off."
    )


@bot.message_handler(commands=['autopost_off'])
def cmd_autopost_off(message):
    chat_id = message.chat.id
    if str(chat_id) == str(SCHEDULE_CHAT_ID):
        bot.reply_to(message, "В этом чате автопостинг отключить нельзя — это основной чат расписания.")
        return
    set_autopost(chat_id, False)
    bot.reply_to(message, "Автопостинг в этом чате выключен. Включить обратно — /autopost_on.")


# Перехват текста P.s. от администратора в личке (стоит РАНЬШЕ остальных текстовых хендлеров)
@bot.message_handler(
    func=lambda m: (
        m.content_type == 'text'
        and is_admin_dm(m)
        and ADMIN_ID in _admin_waiting_ps_date
        and not m.text.startswith('/')
    )
)
def handle_admin_ps_input(message):
    target_date = _admin_waiting_ps_date.pop(ADMIN_ID, None)
    if target_date is None:
        return
    _apply_and_report_ps(message.chat.id, target_date, message.text)


# ВАЖНО: этот обработчик должен идти РАНЬШЕ handle_free_text.
@bot.message_handler(func=lambda m: STICKER_TRIGGER_RE is not None and STICKER_TRIGGER_RE.search(m.text or ""))
def handle_sticker_trigger(message):
    """Стикер-реакция на слово из STICKER_TRIGGER."""
    sticker_id = get_sticker_id()
    if sticker_id is None:
        return
    bot.send_sticker(
        message.chat.id, sticker_id,
        reply_to_message_id=message.message_id,
        message_thread_id=message.message_thread_id,
    )


@bot.message_handler(func=lambda m: m.content_type == 'text' and not m.text.startswith('/'))
def handle_free_text(message):
    """
    Позволяет попросить расписание обычным текстом без команды —
    но только если в сообщении явно есть слово "расписание".
    """
    monday = parse_week_free_text(message.text)
    if monday is not None:
        send_week_schedule(message.chat.id, monday, thread_id=message.message_thread_id)
        return
    target_date = parse_schedule_free_text(message.text)
    if target_date is None:
        return
    send_day_schedule(message.chat.id, target_date, thread_id=message.message_thread_id)


class Scheduler:
    """Выполняет всё, что бот делает сам: автопостинг, поиск изменений, уборку."""

    def __init__(self):
        self.sent_date = None      # день, за который рассылка уже сделана
        self.target_date = None    # день, для которого посчитано время отправки
        self.target_time = FALLBACK_SEND_TIME
        self.next_refresh = 0
        self.next_attempt = 0
        self.next_recheck = time.time() + RECHECK_HOURS * 3600
        self.next_change_check = 0
        self.changes = ChangeNotifier()
        self.cleaned_date = None

    def daily_post(self):
        now = local_now()
        today = now.date()
        if today != self.target_date:
            self.target_date = today
            self.target_time = FALLBACK_SEND_TIME
            self.next_refresh = 0
        if self.sent_date == today:
            return
        if time.time() >= self.next_refresh:
            self.next_refresh = time.time() + SEND_TIME_REFRESH_SECONDS
            self.target_time = get_target_send_time() or self.target_time
        if now.time() >= self.target_time and time.time() >= self.next_attempt:
            self.next_attempt = time.time() + RETRY_INTERVAL_SECONDS
            if send_autopost_schedule():
                self.sent_date = today

    def recheck(self):
        """Внеплановая проверка: не появился ли день с парами ближе прежнего."""
        if time.time() >= self.next_recheck:
            self.next_recheck = time.time() + RETRY_INTERVAL_SECONDS
            if send_autopost_schedule(only_if_earlier=True):
                self.next_recheck = time.time() + RECHECK_HOURS * 3600

    def check_changes(self):
        if CHANGE_CHECK_MINUTES > 0 and time.time() >= self.next_change_check:
            self.next_change_check = time.time() + RETRY_INTERVAL_SECONDS
            if self.changes.run():
                self.next_change_check = time.time() + CHANGE_CHECK_MINUTES * 60

    def cleanup(self):
        today = local_today()
        if self.cleaned_date != today:
            self.cleaned_date = today
            removed = cleanup_ps_notes(PS_KEEP_DAYS)
            if removed:
                log.info("Удалено старых P.s.: %s", removed)

    def tick(self):
        for job in (self.daily_post, self.recheck, self.check_changes, self.cleanup):
            try:
                job()
            except Exception as e:  # сбой одной задачи не должен мешать остальным
                log.exception("Сбой планировщика (%s): %s", job.__name__, e)

    def run(self):
        while True:
            self.tick()
            time.sleep(30)


def set_commands_menu():
    commands = [
        BotCommand("today", "Расписание на сегодня"),
        BotCommand("next", "Ближайший день с парами"),
        BotCommand("week", "Сводка на неделю"),
        BotCommand("day", "Расписание на дату"),
        BotCommand("autopost_on", "Включить автопостинг в этом чате"),
        BotCommand("autopost_off", "Выключить автопостинг в этом чате"),
        BotCommand("chatid", "ID чата и топика"),
        BotCommand("help", "Список команд"),
    ]
    try:
        bot.set_my_commands(commands)
        # В личке с админом в подсказках есть ещё и /ps
        bot.set_my_commands(
            [BotCommand("ps", "Добавить/изменить P.s. к расписанию")] + commands,
            scope=BotCommandScopeChat(ADMIN_ID),
        )
    except Exception as e:
        log.warning("Не удалось обновить меню команд: %s", e)


if __name__ == "__main__":
    setup_logging()
    set_commands_menu()
    log.info("Бот запущен")
    threading.Thread(target=Scheduler().run, daemon=True).start()

    while True:
        try:
            bot.infinity_polling(timeout=60, long_polling_timeout=60)
        except Exception as e:
            log.error("Сбой опроса Telegram: %s", e)
        time.sleep(5)
