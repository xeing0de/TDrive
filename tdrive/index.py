"""Authenticated index pages. Only the last message publishes a new revision."""
import secrets
from contextlib import aclosing

import msgpack
import zstandard

from nacl.secret import Aead
from nacl.exceptions import CryptoError

from . import crypto
from .transfer import cloud_request

MARKER = "TDriveIndexV2"
PART = MARKER + " part"
HEAD = MARKER + " head "
OVERHEAD = Aead.NONCE_SIZE + Aead.MACBYTES + 9


def summary(key, disk_id, message):
    data = crypto.decode(message.raw_text.removeprefix(HEAD))
    return crypto.unseal(key, data, f"tdrive:head:{disk_id}".encode())


def pages(entries, capacity):
    # Split between records where possible. A single large record may span pages.
    buffer = bytearray()
    for item in entries.items():
        record = msgpack.packb(item, use_bin_type=True)
        record += len(record).to_bytes(4, "big")
        if buffer and len(buffer) + len(record) > capacity:
            yield bytes(buffer)
            buffer.clear()
        for offset in range(0, len(record), capacity):
            if offset:
                yield bytes(buffer)
                buffer.clear()
            buffer.extend(record[offset:offset + capacity])
    yield bytes(buffer)


def context(disk_id, revision, number):
    return f"tdrive:page:{disk_id}:{revision}:{number}".encode()


async def write(transport, disk, index, limit, report, *, deleting=False):
    capacity = min(8 * 1024 * 1024, limit - OVERHEAD)
    if capacity <= 0:
        raise ValueError("Лимит вложения слишком мал для индекса.")
    revision = secrets.token_hex(16)
    cipher = Aead(disk.key)
    compressor = zstandard.ZstdCompressor(level=3)
    ids = []
    blocks = pages(index["entries"], capacity)
    block = next(blocks)
    while block is not None:
        following = next(blocks, None)
        previous = ids[-1] if ids else 0
        number = len(ids) + 1
        compressed = compressor.compress(block)
        body = b"1" + compressed if len(compressed) < len(block) else b"0" + block
        data = bytes(cipher.encrypt(previous.to_bytes(8, "big") + body,
                                    aad=context(disk.id, revision, number)))
        caption = PART
        if following is None:
            info = {"name": index["name"], "revision": revision, "count": number,
                    "base": max(disk.index_ids, default=0)}
            if deleting:
                info["deleting"] = True
            if disk.recovered and disk.backup:
                info["backup"] = max(disk.backup[1])
            caption = HEAD + crypto.encode(crypto.seal(disk.key, info, f"tdrive:head:{disk.id}".encode()))
        label = f"Сохранение индекса · часть {number}"

        async def request(operation, *args):
            return await cloud_request(report, label, operation, *args)

        ids.append(await transport.send(disk.topic, data, index=caption, request=request,
                                        progress=lambda a, b: report(label, a, b)))
        block = following
    return ids


async def read(transport, disk, message, info, report):
    cipher = Aead(disk.key)
    entries = {}
    ids = []
    tail = b""
    count = info["count"]
    for number in range(count, 0, -1):
        ids.append(message.id)
        label = f"Загрузка индекса · {count - number + 1} из {count}"
        payload = await cloud_request(report, label, transport.read, message, lambda a, b: report(label, a, b))
        data = cipher.decrypt(payload, aad=context(disk.id, info["revision"], number))
        previous = int.from_bytes(data[:8], "big")
        if bool(previous) != (number > 1) or previous >= message.id:
            raise ValueError("Нарушена последовательность частей индекса.")
        # Each record ends in its length so we can decode from the last page backwards.
        block = zstandard.decompress(data[9:]) if data[8:9] == b"1" else data[9:]
        buffer = block + tail
        end = len(buffer)
        while end >= 4:
            length = int.from_bytes(buffer[end - 4:end], "big")
            start = end - 4 - length
            if start < 0:
                break
            entry_id, entry = msgpack.unpackb(buffer[start:end - 4], raw=False)
            entries[entry_id] = entry
            end = start
        tail = buffer[:end]
        if tail and not previous:
            raise ValueError("Неполный индекс диска.")
        if previous:
            message = await cloud_request(report, label, transport.document, disk.topic, previous)
            if message.raw_text != PART:
                raise ValueError("Не найдена часть индекса.")
    return {"version": 2, "name": info["name"], "entries": entries}, ids


async def current(transport, disk):
    """Order competing commits by parent, then earliest server-assigned message ID.

    Every new writer references the last accepted head, so siblings cannot
    supersede the winner even when their uploader disconnects after sending.
    """
    winner = None
    invalid = False
    async with aclosing(transport.index_heads(disk.topic)) as messages:
        async for message in messages:
            if winner and message.id <= winner[1]["base"]:
                break
            try:
                info = summary(disk.key, disk.id, message)
            except (CryptoError, ValueError):
                invalid = True
                continue
            # Older installations wrote a single head without a parent.
            if "base" not in info:
                if not winner:
                    winner = (message, info)
                break
            if not 0 <= info["base"] < message.id:
                raise ValueError("Некорректная версия индекса.")
            if not winner or info["base"] >= winner[1]["base"]:
                winner = (message, info)
            if not info["base"]:
                break
    if not winner:
        if invalid:
            raise CryptoError()
        raise FileNotFoundError("В теме отсутствует индекс диска.")
    return (*winner, invalid)
