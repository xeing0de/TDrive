import json
import os
from base64 import urlsafe_b64decode, urlsafe_b64encode

from nacl.pwhash import argon2id
from nacl.secret import Aead

FRAME = 512 * 1024
OVERHEAD = Aead.NONCE_SIZE + Aead.MACBYTES
PLAIN = FRAME - OVERHEAD


def encode(value: bytes) -> str:
    return urlsafe_b64encode(value).decode("ascii").rstrip("=")


def decode(value: str) -> bytes:
    return urlsafe_b64decode(value + "=" * (-len(value) % 4))


def derive(password: bytes, salt: bytes) -> bytes:
    return argon2id.kdf(32, password, salt, opslimit=3, memlimit=64 * 1024 * 1024)


def seal(key: bytes, value: dict, context: bytes) -> bytes:
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    return bytes(Aead(key).encrypt(payload, aad=context))


def unseal(key: bytes, value: bytes, context: bytes) -> dict:
    result = json.loads(Aead(key).decrypt(value, aad=context))
    if not isinstance(result, dict):
        raise ValueError("Некорректный формат данных TDrive.")
    return result


def new_key() -> bytes:
    return os.urandom(Aead.KEY_SIZE)


def encrypted_size(size):
    return size + max(1, (size + PLAIN - 1) // PLAIN) * OVERHEAD


def capacity(limit):
    frames, extra = divmod(limit, FRAME)
    return frames * PLAIN + max(0, extra - OVERHEAD)


def context(file_id, total, part, frame):
    return f"tdrive:v2:{file_id}:{total}:{part}:{frame}".encode()


def encrypt_frames(source, entry, file_id, part, size):
    cipher = Aead(entry["key"])
    remaining = size
    frame = 0
    while True:
        length = min(remaining, PLAIN)
        block = source.read(length)
        if len(block) != length:
            raise OSError("Файл изменился при чтении.")
        yield bytes(cipher.encrypt(block, aad=context(file_id, entry["size"], part, frame)))
        remaining -= length
        if not remaining:
            break
        frame += 1


def decrypt_frames(data, entry, file_id, part, first_frame):
    cipher = Aead(entry["key"])
    for offset in range(0, len(data), FRAME):
        frame = first_frame + offset // FRAME
        yield cipher.decrypt(data[offset:offset + FRAME],
                             aad=context(file_id, entry["size"], part, frame))
