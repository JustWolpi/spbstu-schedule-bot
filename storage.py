"""Состояние бота в JSON-файлах: чаты, P.s., отправленные посты.

Обработчики команд и планировщик работают в разных потоках, поэтому каждое
изменение идёт под блокировкой, а файл подменяется целиком: оборванная запись
не испортит данные."""
import datetime
import json
import os
import re
import threading

from config import BASE_DIR, SCHEDULE_CHAT_ID, log
from ruz import local_today

DATA_DIR = BASE_DIR / "bot_data"
DATA_DIR.mkdir(exist_ok=True)

# {chat_id: {"thread_id": int|None, "autopost": bool}}, без основной группы
CHATS_FILE = DATA_DIR / "schedule_bot_chats.json"
# {"2026-10-29": "Лекции не будет"}
PS_NOTES_FILE = DATA_DIR / "schedule_bot_ps_notes.json"
# [{"chat_id", "message_id", "date", "label", "has_keyboard"}]
SENT_POSTS_FILE = DATA_DIR / "schedule_bot_sent_posts.json"
# {получатель: дата последнего разосланного расписания}
LAST_AUTOPOST_FILE = DATA_DIR / "schedule_bot_last_autopost.json"
# {дата: пары}: расписание, с которым сравниваем новое в поиске изменений
SNAPSHOT_FILE = DATA_DIR / "schedule_bot_snapshot.json"

_lock = threading.RLock()


def _load(path, empty):
    """Читает JSON. empty задаёт и значение по умолчанию, и ожидаемый тип."""
    with _lock:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return empty
        except ValueError:
            data = None
        if isinstance(data, type(empty)):
            return data
        # Не затираем испорченный файл: из него ещё можно что-то достать
        broken = path.with_name(path.name + ".broken")
        os.replace(path, broken)
        log.error("Файл %s повреждён, сохранил его как %s", path.name, broken.name)
        return empty


def _save(path, data):
    with _lock:
        tmp = path.with_name(path.name + ".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)


# --- P.s. ---

def _normalize_ps_text(raw_text):
    """'P.s. лекции не будет' -> 'Лекции не будет'."""
    text = re.sub(
        r"^(?:p\.?\s*s|п\.?\s*с|зы)(?:\.|(?!\w))\s*[:\-—]?\s*", "", raw_text.strip(), flags=re.IGNORECASE
    ).strip()
    return text[:1].upper() + text[1:]


def load_ps_notes():
    return _load(PS_NOTES_FILE, {})


def get_ps_note(target_date):
    return load_ps_notes().get(target_date.isoformat())


def set_ps_note(target_date, text):
    """Сохраняет P.s. Пустой текст или None удаляет его."""
    note = _normalize_ps_text(text) if text else ""
    with _lock:
        notes = load_ps_notes()
        if note:
            notes[target_date.isoformat()] = note
        else:
            notes.pop(target_date.isoformat(), None)
        _save(PS_NOTES_FILE, notes)


def cleanup_ps_notes(keep_days):
    """Удаляет P.s. к датам старше keep_days дней. Возвращает их число."""
    cutoff = (local_today() - datetime.timedelta(days=keep_days)).isoformat()
    with _lock:
        notes = load_ps_notes()
        fresh = {day: note for day, note in notes.items() if day >= cutoff}
        if len(fresh) != len(notes):
            _save(PS_NOTES_FILE, fresh)
        return len(notes) - len(fresh)


# --- Снимок расписания ---

def load_snapshot():
    return _load(SNAPSHOT_FILE, {})


def save_snapshot(snapshot):
    _save(SNAPSHOT_FILE, snapshot)


# --- Отправленные посты ---

def _same_post(entry, chat_id, message_id):
    return str(entry.get("chat_id")) == str(chat_id) and entry.get("message_id") == message_id


def load_sent_posts():
    return _load(SENT_POSTS_FILE, [])


def register_sent_post(chat_id, message_id, target_date, label=None, has_keyboard=False):
    """Запоминает пост, чтобы обновить его при изменении P.s."""
    # Старые записи выбрасываем, чтобы файл не рос бесконечно
    cutoff = (local_today() - datetime.timedelta(days=14)).isoformat()
    with _lock:
        posts = [
            p for p in load_sent_posts()
            if p.get("date", "") >= cutoff and not _same_post(p, chat_id, message_id)
        ]
        posts.append({
            "chat_id": chat_id,
            "message_id": message_id,
            "date": target_date.isoformat(),
            "label": label,
            "has_keyboard": has_keyboard,
        })
        _save(SENT_POSTS_FILE, posts)


def forget_sent_post(chat_id, message_id):
    with _lock:
        _save(SENT_POSTS_FILE, [p for p in load_sent_posts() if not _same_post(p, chat_id, message_id)])


# --- Чаты и автопостинг ---

def load_chats():
    return _load(CHATS_FILE, {})


def track_chat(chat_id, thread_id=None):
    """Запоминает новый чат. Автопостинг в нём включён по умолчанию.

    Основная группа подписана всегда и в файле не хранится."""
    if str(chat_id) == str(SCHEDULE_CHAT_ID):
        return
    with _lock:
        chats = load_chats()
        if str(chat_id) not in chats:
            chats[str(chat_id)] = {"thread_id": thread_id, "autopost": True}
            _save(CHATS_FILE, chats)


def set_autopost(chat_id, enabled):
    with _lock:
        chats = load_chats()
        chats.setdefault(str(chat_id), {"thread_id": None})["autopost"] = enabled
        _save(CHATS_FILE, chats)


def remove_chat(chat_id):
    with _lock:
        chats = load_chats()
        if chats.pop(str(chat_id), None) is not None:
            _save(CHATS_FILE, chats)


# --- Что и куда уже разослано ---

def get_last_autopost(recipient):
    return _load(LAST_AUTOPOST_FILE, {}).get(recipient)


def set_last_autopost(recipient, value):
    with _lock:
        last = _load(LAST_AUTOPOST_FILE, {})
        last[recipient] = value
        _save(LAST_AUTOPOST_FILE, last)
