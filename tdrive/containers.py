"""Independent encrypted file frames and thumbnail pages for TDrive v2."""
import asyncio
import mimetypes
import uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

import msgpack
from nacl.secret import Aead

from . import crypto
from .preview import create_preview
from .transfer import Transfer, TransferStopped, retry_telegram

MIB = 1024 * 1024
PACK_SIZE = 32 * MIB
CHECKPOINT = 512 * MIB
SMALL = 8 * MIB
PREVIEWS = 64


@dataclass
class UploadFile:
    path: Path
    parent: str | None
    size: int
    mtime_ns: int
    name: str
    replace_id: str | None = None


def groups(files, limit):
    batch = []
    used = 0
    maximum = min(PACK_SIZE, limit)
    for item in files:
        size = item.size
        length = crypto.encrypted_size(size)
        if batch and (used + length > maximum or size >= SMALL or len(batch) >= 1024):
            yield batch
            batch = []
            used = 0
        if size >= SMALL or length > maximum:
            yield [item]
        else:
            batch.append(item)
            used += length
    if batch:
        yield batch


def check_file(path, entry):
    stat = path.stat()
    if stat.st_size != entry["size"] or stat.st_mtime_ns != entry["mtime_ns"]:
        raise OSError(f"Файл изменился при чтении: {path.name}")


def prepare(batch, limit, stopped, prepared):
    packed = bytearray()
    records = {}
    previews = []
    for item in batch:
        path, parent, size = item.path, item.parent, item.size
        if stopped and stopped.is_set():
            raise TransferStopped()
        stat = path.stat()
        file_id = uuid.uuid4().hex
        entry = {
            "kind": "file", "parent": parent, "name": item.name, "size": size,
            "modified": stat.st_mtime, "mtime_ns": item.mtime_ns, "key": crypto.new_key(),
            "mime": mimetypes.guess_type(path.name)[0] or "application/octet-stream", "chunks": [],
        }
        check_file(path, entry)
        thumb = create_preview(path, entry["mime"])
        if thumb:
            sealed = Aead(entry["key"]).encrypt(thumb, aad=file_id.encode())
            previews.append((file_id, bytes(sealed)))
        if size < SMALL and crypto.encrypted_size(size) <= limit:
            offset = len(packed)
            with path.open("rb") as source:
                for frame in crypto.encrypt_frames(source, entry, file_id, 0, size):
                    packed.extend(frame)
            entry["chunks"].append([None, offset, size])
        check_file(path, entry)
        records[file_id] = entry
        prepared(len(records))
    return packed, records, previews


def preview_pages(previews, limit):
    page = {}
    length = crypto.OVERHEAD + 8
    for file_id, thumb in previews:
        required = len(thumb) + len(file_id) + 8
        if required + crypto.OVERHEAD + 8 > limit:
            continue
        if len(page) == PREVIEWS or length + required > limit:
            yield page
            page = {}
            length = crypto.OVERHEAD + 8
        page[file_id] = thumb
        length += required
    if page:
        yield page


def preview_context(disk):
    return f"tdrive:previews:{disk.id}".encode()


async def read_previews(transport, disk, message_id):
    async def download():
        return await transport.read(await transport.document(disk.topic, message_id))

    payload = await retry_telegram(download, lambda *_: None)
    page = Aead(disk.key).decrypt(payload, aad=preview_context(disk))
    for file_id, sealed in msgpack.unpackb(page, raw=False).items():
        entry = disk.entries.get(file_id)
        if entry and entry.get("preview") == message_id:
            yield file_id, Aead(entry["key"]).decrypt(sealed, aad=file_id.encode())


async def upload_group(transport, disk, batch, prepared, limit, transfer):
    packed, records, previews = prepared
    sent = []
    try:
        if packed:
            total = sum(item.size for item in batch)

            def pack_progress(done, length):
                transfer.update("", done * total // length, total)

            message = await transport.send_stream(disk.topic, packed, len(packed),
                                                  transfer, pack_progress)
            sent.append(message)
            for entry in records.values():
                entry["chunks"][0][0] = message
                entry["packed_bytes"] = len(packed)
        else:
            path, size = batch[0].path, batch[0].size
            file_id, entry = next(iter(records.items()))
            capacity = crypto.capacity(limit)
            done = 0
            with path.open("rb") as source:
                while done < size:
                    part_size = min(capacity, size - done)

                    def frames():
                        check_file(path, entry)
                        source.seek(done)
                        return crypto.encrypt_frames(source, entry, file_id, len(sent), part_size)

                    def part_progress(current, length):
                        transfer.update("", done + current * part_size // length, size)

                    message = await transport.send_stream(disk.topic, frames, crypto.encrypted_size(part_size),
                                                          transfer, part_progress)
                    sent.append(message)
                    entry["chunks"].append([message, 0, part_size])
                    done += part_size
            check_file(path, entry)

        if previews:
            transfer.update("Сохранение миниатюр", 0, 0)
        for page in preview_pages(previews, limit):
            data = bytes(Aead(disk.key).encrypt(msgpack.packb(page), aad=preview_context(disk)))
            message = await transport.send(disk.topic, data, request=transfer.request)
            sent.append(message)
            for file_id in page:
                records[file_id]["preview"] = message
        return records
    except Exception:
        if sent:
            with suppress(Exception):
                await transport.delete_messages(disk.topic, sent)
        raise


async def upload_groups(transport, disk, files, limit, transfer, entries, checkpoint):
    batches = iter(groups(files, limit))

    def schedule(batch):
        def prepared(count):
            nonlocal prepared_count
            prepared_count = count

        return asyncio.create_task(asyncio.to_thread(prepare, batch, limit, transfer.stopped, prepared))

    batch = next(batches, None)
    if batch is None:
        return
    prepared_count = 0
    pending = schedule(batch)
    saved = 0
    try:
        while batch:
            while not pending.done():
                await transfer.check_controls()
                done, _ = await asyncio.wait([pending], timeout=.25)
                if not done:
                    ready = transfer.completed + prepared_count
                    transfer.report(f"Подготовка загрузки · {ready} из {transfer.count}", ready, transfer.count)
            prepared = await pending
            prepared_count = 0
            following = next(batches, None)
            pending = schedule(following) if following else None
            records = await upload_group(transport, disk, batch, prepared, limit, transfer)
            # Keep the old entry in every checkpoint until the replacement and
            # its preview have both been acknowledged.
            for item in batch:
                if item.replace_id is not None:
                    del entries[item.replace_id]
            entries.update(records)
            transfer.finish_group([entry["size"] for entry in records.values()])
            if following and transfer.offset - saved >= CHECKPOINT:
                await checkpoint()
                saved = transfer.offset
            del prepared
            batch = following
    finally:
        if pending and not pending.done():
            pending.cancel()
        if pending:
            await asyncio.gather(pending, return_exceptions=True)


def references(entries):
    ids = set()
    for entry in entries:
        ids.update(part[0] for part in entry.get("chunks", []))
        if entry.get("preview"):
            ids.add(entry["preview"])
    return ids


class Reader:
    """Coalesce adjacent selections in one pack. Keep only one window of data."""

    def __init__(self, transport, disk, ids, transfer):
        self.transport = transport
        self.disk = disk
        self.transfer = transfer
        self.ends = {}
        self.message = None
        self.buffer = b""
        self.start = 0
        spans = {}
        for file_id in ids:
            for message, offset, size in disk.entries[file_id]["chunks"]:
                spans.setdefault(message, []).append((offset, offset + crypto.encrypted_size(size)))
        for message, ranges in spans.items():
            end = None
            for start, stop in sorted(ranges, reverse=True):
                if stop != end:
                    group_end = stop
                self.ends[message, start] = group_end
                end = start

    async def read_file(self, file_id, output):
        entry = self.disk.entries[file_id]
        done = 0
        if not entry["chunks"] or sum(chunk[2] for chunk in entry["chunks"]) != entry["size"]:
            raise ValueError("Некорректный размер файла в индексе.")
        for part, (message_id, offset, size) in enumerate(entry["chunks"]):
            if self.message is None or self.message.id != message_id:
                self.message = await self.transfer.request(self.transport.document, self.disk.topic, message_id)
                self.buffer = b""
            position = offset
            end = offset + crypto.encrypted_size(size)
            while position < end:
                if not self.start <= position < self.start + len(self.buffer):
                    length = min(4 * MIB, self.ends[message_id, offset] - position)
                    # End the window on a frame boundary relative to this file.
                    if length < end - position:
                        length -= length % crypto.FRAME
                    self.buffer = await self.transfer.request(
                        self.transport.read_range, self.message, position, length)
                    if len(self.buffer) != length:
                        raise OSError("Неполный ответ Telegram.")
                    self.start = position
                available = min(end - position, self.start + len(self.buffer) - position)
                if available < end - position:
                    available -= available % crypto.FRAME
                if not available:
                    self.buffer = b""
                    continue
                start = position - self.start
                data = self.buffer[start:start + available]
                for block in crypto.decrypt_frames(data, entry, file_id, part, (position - offset) // crypto.FRAME):
                    output.write(block)
                    done += len(block)
                    self.transfer.update("", done, entry["size"])
                position += available
        if done != entry["size"]:
            raise ValueError("Размер скачанного файла не совпадает с индексом.")


def fragmented(entries):
    packs = {}
    for file_id, entry in entries.items():
        if entry.get("packed_bytes"):
            message_id = entry["chunks"][0][0]
            packs.setdefault(message_id, []).append(file_id)
    for message_id, ids in packs.items():
        used = sum(crypto.encrypted_size(entries[key]["size"]) for key in ids)
        if used * 4 <= entries[ids[0]]["packed_bytes"]:
            yield message_id, ids


async def repack(transport, disk, draft, report):
    # Copy only authenticated live records. The old pack remains valid until commit.
    packs = list(fragmented(disk.entries))
    sizes = [disk.entries[key]["size"] for _, ids in packs for key in ids]
    transfer = Transfer(sizes, report, "Уплотнено")
    created = []
    try:
        for message_id, ids in packs:
            message = await transfer.request(transport.document, disk.topic, message_id)
            data = bytearray()
            for key in ids:
                entry = disk.entries[key]
                _, start, size = entry["chunks"][0]
                block = await transfer.request(transport.read_range, message, start, crypto.encrypted_size(size))
                if sum(map(len, crypto.decrypt_frames(block, entry, key, 0, 0))) != size:
                    raise ValueError("Повреждён файл в контейнере.")
                draft[key] = dict(entry, chunks=[[None, len(data), size]])
                data.extend(block)
            new_id = await transport.send_stream(disk.topic, data, len(data),
                                                 transfer, lambda *_: None)
            created.append(new_id)
            for key in ids:
                draft[key]["chunks"][0][0] = new_id
                draft[key]["packed_bytes"] = len(data)
            transfer.finish_group([draft[key]["size"] for key in ids])
    except Exception:
        if created:
            with suppress(Exception):
                await transport.delete_messages(disk.topic, created)
        raise
    return [message_id for message_id, _ in packs]
