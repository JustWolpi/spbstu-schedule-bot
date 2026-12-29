"""Бот, который повторяет отправку при временных сбоях сети и Telegram."""
import time

import telebot
from telebot.apihelper import ApiHTTPException, ApiInvalidJSONException, ApiTelegramException

from config import log

RETRY_PAUSES = (5, 10)


def is_temporary(error):
    """Сетевые и SSL-ошибки, 429 и сбои на стороне Telegram: есть смысл повторить."""
    if isinstance(error, ApiTelegramException):
        return error.error_code == 429 or error.error_code >= 500
    # Все ошибки requests и ssl наследуются от OSError
    return isinstance(error, (OSError, ApiHTTPException, ApiInvalidJSONException))


def with_retries(method, *args, **kwargs):
    for pause in (*RETRY_PAUSES, None):
        try:
            return method(*args, **kwargs)
        except Exception as e:
            if pause is None or not is_temporary(e):
                raise
            if isinstance(e, ApiTelegramException) and e.error_code == 429:
                pause = e.result_json.get("parameters", {}).get("retry_after", pause) + 1
            log.warning("Telegram: %s. Повторю через %s сек", e, pause)
            time.sleep(pause)


class RetryingBot(telebot.TeleBot):
    """TeleBot с повторами. reply_to внутри тоже вызывает send_message."""

    def send_message(self, *args, **kwargs):
        return with_retries(super().send_message, *args, **kwargs)

    def edit_message_text(self, *args, **kwargs):
        return with_retries(super().edit_message_text, *args, **kwargs)
