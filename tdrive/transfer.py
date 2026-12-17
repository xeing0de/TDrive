from contextvars import ContextVar
import asyncio
import errno
import math
import re
import socket
from time import monotonic

from telethon import errors


stop_context = ContextVar("stop_transfer", default=None)


class TransferStopped(Exception):
    pass


class PartsExpired(Exception):
    """A fresh Telegram file ID is needed before publishing this attachment."""


NETWORK_ERRORS = {
    errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ECONNRESET,
    errno.ECONNABORTED, errno.ECONNREFUSED, errno.ENOTCONN, errno.ENETRESET, errno.ETIMEDOUT, errno.EPIPE,
}


def retry_delay(error, backoff):
    """Only retry transient failures. Local I/O errors and access restrictions need attention."""
    if isinstance(error, PartsExpired):
        return backoff, "Telegram удалил временные блоки"
    if isinstance(error, errors.FloodError) or (isinstance(error, errors.RPCError) and error.code == 420):
        seconds = getattr(error, "seconds", None)
        if seconds is None:
            match = re.fullmatch(r"(?:FLOOD(?:_PREMIUM|_TEST_PHONE)?|SLOWMODE)_WAIT_(\d+)", error.message)
            if match:
                seconds = int(match[1])
        if seconds is not None:
            return max(1, seconds), "Пауза Telegram"
        return max(30, backoff), "Лимит запросов Telegram"
    if isinstance(error, (errors.InvalidBufferError, errors.RPCError)) and error.code == 429:
        return max(30, backoff), "Лимит запросов Telegram"
    if isinstance(error, errors.RandomIdDuplicateError):
        return None
    if (isinstance(error, (errors.ServerError, errors.TimedOutError, errors.MsgWaitFailedError))
            or isinstance(error, errors.RPCError) and error.code in (500, 502, 503, 504)):
        return backoff, "Telegram временно недоступен"
    if (isinstance(error, (ConnectionError, TimeoutError, socket.gaierror, asyncio.IncompleteReadError))
            or isinstance(error, OSError) and error.errno in NETWORK_ERRORS):
        return backoff, "Нет связи с Telegram"
    return None


async def retry_telegram(operation, countdown, stopped=None, paused=None):
    if stopped is None:
        stopped = stop_context.get()
    backoff = 2
    while True:
        if stopped and stopped.is_set():
            raise TransferStopped()
        if paused and paused.is_set():
            countdown(None, "Приостановлено")
            while paused.is_set():
                if stopped and stopped.is_set():
                    raise TransferStopped()
                await asyncio.sleep(.2)
            countdown(0, "")
        try:
            return await operation()
        except Exception as error:
            wait = retry_delay(error, backoff)
            if wait is None:
                raise
            seconds, reason = wait
            backoff = min(60, backoff * 2)
        deadline = monotonic() + seconds
        while (remaining := deadline - monotonic()) > 0:
            if stopped and stopped.is_set():
                raise TransferStopped()
            countdown(math.ceil(remaining), reason)
            await asyncio.sleep(min(1, remaining))
        countdown(0, "")


def duration(seconds):
    minutes, seconds = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02}:{seconds:02}"
    return f"{minutes:02}:{seconds:02}"


def wait_text(seconds, reason):
    return f"{reason} · повтор через {duration(seconds)}" if seconds else reason


async def cloud_request(report, label, operation, *args):
    def countdown(seconds, reason):
        text = f"{label} · {wait_text(seconds, reason)}" if seconds else label
        report(text, 0, 0)

    return await retry_telegram(lambda: operation(*args), countdown)


class Transfer:
    def __init__(self, sizes, report, action, stopped=None, paused=None):
        self.stopped = stopped
        self.paused = paused
        self.report = report
        self.action = action
        self.total = sum(sizes)
        self.count = len(sizes)
        self.completed = 0
        self.offset = 0
        self.current = 0
        self.start = monotonic()
        self.update("", 0, 0)

    async def check_controls(self):
        if self.stopped and self.stopped.is_set():
            raise TransferStopped()
        if self.paused and self.paused.is_set():
            await self.request(asyncio.sleep, 0)

    async def request(self, operation, *args):
        paused_at = None

        def countdown(seconds, reason):
            nonlocal paused_at
            if seconds != 0:
                if paused_at is None:
                    paused_at = monotonic()
                self.update(wait_text(seconds, reason), 0, 0)
            elif paused_at is not None:
                self.start += monotonic() - paused_at
                paused_at = None
                self.update("", 0, 0)

        return await retry_telegram(lambda: operation(*args), countdown, self.stopped, self.paused)

    def update(self, stage, current, total):
        if self.stopped and self.stopped.is_set() and total:
            raise TransferStopped()
        if total:
            self.current = current
        done = self.offset + self.current
        elapsed = monotonic() - self.start
        text = f"{self.action} · {self.completed} из {self.count}"
        if stage:
            text += f" · {stage}"
        elif done and elapsed > 0:
            rate = done / elapsed
            speed = f"{rate / 1048576:.1f} МиБ/с" if rate >= 1048576 else f"{rate / 1024:.1f} КиБ/с"
            text += f" · {speed}"
            if done < self.total:
                text += f" · осталось ≈ {duration((self.total - done) / rate)}"
        self.report(text, done if self.total else self.completed, self.total or self.count)

    def finish_group(self, sizes):
        self.completed += len(sizes)
        self.offset += sum(sizes)
        self.current = 0
        self.update("", 0, 0)
