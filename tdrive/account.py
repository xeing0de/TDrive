"""Encrypt the Telegram credentials and authorization key at rest."""
import os
import secrets
import tempfile
from dataclasses import dataclass
from pathlib import Path

from nacl.exceptions import CryptoError
from telethon.sessions import SQLiteSession, StringSession

from . import crypto

MAGIC = b"TDriveAccount\x01"


@dataclass(frozen=True)
class Credentials:
    api_id: int
    api_hash: str
    session: str = ""


class AccountVault:
    def __init__(self, directory):
        self.path = directory / "telegram-account.enc"
        self.legacy_api = directory / "telegram-api.env"
        self.legacy_session = directory / "telegram.session"

    def legacy_token(self):
        if not self.legacy_session.exists():
            return ""
        session = SQLiteSession(str(self.legacy_session))
        try:
            return StringSession.save(session)
        finally:
            session.close()

    def open(self, password):
        data = self.path.read_bytes()
        if not data.startswith(MAGIC) or len(data) < len(MAGIC) + 16 + crypto.OVERHEAD:
            raise ValueError("Повреждён файл учётных данных TDrive.")
        start = len(MAGIC)
        salt = data[start:start + 16]
        key = crypto.derive(password.encode(), salt)
        try:
            payload = crypto.unseal(key, data[start + 16:], MAGIC)
        except CryptoError:
            raise ValueError("Неверный мастер-пароль или повреждён файл учётных данных.") from None
        return Credentials(**payload)

    def save(self, credentials, password):
        salt = secrets.token_bytes(16)
        key = crypto.derive(password.encode(), salt)
        payload = {"api_id": credentials.api_id, "api_hash": credentials.api_hash, "session": credentials.session}
        data = MAGIC + salt + crypto.seal(key, payload, MAGIC)
        fd, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=".telegram-account-", suffix=".part")
        temporary = Path(temporary)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)

    def delete_legacy(self):
        self.legacy_api.unlink(missing_ok=True)
        for tail in ("", "-journal", "-wal", "-shm"):
            self.legacy_session.with_name(self.legacy_session.name + tail).unlink(missing_ok=True)

    def clear(self):
        self.delete_legacy()
        self.path.unlink(missing_ok=True)
