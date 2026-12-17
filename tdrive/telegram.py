import asyncio
import hashlib
import re
import secrets
from dataclasses import dataclass

from telethon import TelegramClient, errors, functions, types, utils
from telethon.sessions import StringSession

from .account import Credentials

from .crypto import FRAME, decode, encode
from .index import HEAD
from .transfer import PartsExpired, retry_delay

FORUM_NAME = "[Disk]"
ACCOUNT_MARKER = "TDriveMasterV1"

PART_KIB = 512
DEFAULT_LIMIT = 4000 * PART_KIB * 1024


@dataclass(frozen=True)
class Topic:
    peer: types.InputPeerChannel
    id: int

    def __post_init__(self):
        if self.id <= 1:
            raise ValueError("General зарезервирован для проверки мастер-пароля.")

    def contains(self, message):
        reply = getattr(message, "reply_to", None)
        return bool(getattr(reply, "forum_topic", False)
                    and (reply.reply_to_top_id or reply.reply_to_msg_id) == self.id)


class TelegramStorage:
    def __init__(self, credentials):
        self.client = TelegramClient(StringSession(credentials.session), credentials.api_id, credentials.api_hash,
                                     device_model="TDrive", flood_sleep_threshold=0, raise_last_call_error=True)
        self.api_id = credentials.api_id
        self.api_hash = credentials.api_hash
        self.saved_credentials = None
        self.parallel = 3
        self.phone = ""
        self.code_hash = ""

    def credentials(self):
        return Credentials(self.api_id, self.api_hash, self.client.session.save())

    async def connect(self):
        if not self.client.is_connected():
            await self.client.connect()
        return await self.client.get_me()

    async def send_code(self, phone: str):
        result = await self.client.send_code_request(phone)
        self.phone = phone
        self.code_hash = result.phone_code_hash

    async def sign_in(self, code: str):
        try:
            return await self.client.sign_in(self.phone, code, phone_code_hash=self.code_hash)
        except errors.SessionPasswordNeededError:
            return None

    async def sign_in_2fa(self, password: str):
        return await self.client.sign_in(password=password)

    async def logout(self):
        return await self.client.log_out()

    async def attachment_limit(self) -> int:
        try:
            config = await self.client(functions.help.GetAppConfigRequest(hash=0))
        except errors.RPCError:
            return DEFAULT_LIMIT
        if isinstance(config, types.help.AppConfig) and isinstance(config.config, types.JsonObject):
            for entry in config.config.value:
                if entry.key == "upload_max_fileparts_default" and isinstance(entry.value, types.JsonNumber):
                    value = entry.value.value
                    if 1 <= value <= 100_000:
                        return int(value) * PART_KIB * 1024
        return DEFAULT_LIMIT

    async def account_record(self, peer):
        """Read a self-authored record, including messages not yet indexed by search."""
        await self.ensure_connected()
        prefix = ACCOUNT_MARKER + " "
        records = {}
        for query in ({"limit": 16}, {"search": ACCOUNT_MARKER}):
            async for message in self.client.iter_messages(peer, **query):
                text = message.raw_text or ""
                if (not text.startswith(prefix) or message.reply_to or not message.out
                        or message.fwd_from or message.via_bot_id):
                    continue
                value = text[len(prefix):]
                if not re.fullmatch(r"[A-Za-z0-9_-]{76,180}", value):
                    raise ValueError("Повреждена проверочная запись TDrive в General.")
                records[message.id] = decode(value)
                if len(set(records.values())) > 1:
                    raise ValueError("В General несколько разных проверочных записей TDrive.")
        return next(iter(records.values()), None)

    async def register_account(self, peer, record, random_id):
        # Recheck on retries and when another device completed setup during password entry.
        existing = await self.account_record(peer)
        if existing is not None:
            return existing
        request = functions.messages.SendMessageRequest(
            peer=peer, message=ACCOUNT_MARKER + " " + encode(record),
            random_id=random_id, silent=True, no_webpage=True,
        )
        try:
            await self.client(request)
        except errors.RandomIdDuplicateError:
            pass
        saved = await self.account_record(peer)
        if saved is None:
            raise ConnectionError("Telegram пока не подтвердил проверочную запись.")
        return saved

    async def ensure_forum(self):
        # CreateChannel has no random_id. Rediscover before each retry.
        await self.ensure_connected()
        matches = {}
        async for dialog in self.client.iter_dialogs(ignore_migrated=True):
            group = dialog.entity
            if (not isinstance(group, types.Channel) or not group.creator or not group.megagroup
                    or group.title != FORUM_NAME or group.left or group.username
                    or any(item.active for item in (group.usernames or []))):
                continue
            matches[group.id] = group
        if len(matches) > 1:
            raise ValueError("Найдено несколько твоих приватных групп [Disk]. Переименуй лишние группы.")
        if matches:
            group = next(iter(matches.values()))
            if not group.forum:
                await self.client(functions.channels.ToggleForumRequest(
                    channel=utils.get_input_channel(group), enabled=True, tabs=False, sidebar=False,
                ))
        else:
            result = await self.client(functions.channels.CreateChannelRequest(
                title=FORUM_NAME, about="", megagroup=True, forum=True,
            ))
            group = next(chat for chat in result.chats if isinstance(chat, types.Channel))
            if not group.forum or not group.creator or group.title != FORUM_NAME:
                raise OSError("Telegram не подтвердил создание форума [Disk].")
        return utils.get_input_peer(group)

    async def topics(self, peer):
        await self.ensure_connected()
        offset_date, offset_id, offset_topic = None, 0, 0
        seen = set()
        disks = {}
        while True:
            page = await self.client(functions.messages.GetForumTopicsRequest(
                peer, offset_date, offset_id, offset_topic, limit=100,
            ))
            if not page.topics:
                break
            before = len(seen)
            for item in page.topics:
                seen.add(item.id)
                title = getattr(item, "title", "")
                if item.id > 1 and re.fullmatch(r"[A-Za-z0-9_-]{22}", title):
                    salt = decode(title)
                    if encode(salt) == title:
                        disks[item.id] = (Topic(peer, item.id), salt)
            if len(seen) >= page.count:
                break
            # Telegram may return fewer than 'limit' even with more pages.
            last = next((t for t in reversed(page.topics) if hasattr(t, "top_message")), None)
            if last is None or len(seen) == before:
                raise OSError("Telegram вернул неполный список тем. Повтори вход.")
            offset_topic, offset_id = last.id, last.top_message
            offset_date = next((m.date for m in page.messages if m.id == offset_id), last.date)
            if page.order_by_create_date:
                offset_date = last.date
        return disks

    async def create_topic(self, peer, salt, random_id):
        await self.ensure_connected()
        title = encode(salt)
        try:
            result = await self.client(functions.messages.CreateForumTopicRequest(
                peer=peer, title=title, random_id=random_id,
            ))
        except errors.RandomIdDuplicateError:
            result = None
        for update in getattr(result, "updates", []):
            if isinstance(update, types.UpdateMessageID) and update.random_id == random_id:
                return Topic(peer, update.id)
            message = getattr(update, "message", None)
            action = getattr(message, "action", None)
            if isinstance(action, types.MessageActionTopicCreate) and action.title == title:
                return Topic(peer, message.id)
        for topic, existing_salt in (await self.topics(peer)).values():
            if existing_salt == salt:
                return topic
        raise ConnectionError("Telegram пока не подтвердил создание темы диска.")

    async def ensure_connected(self):
        if not self.client.is_connected():
            await self.client.connect()

    async def batch(self, operations):
        # Drain every in-flight request before waiting for the longest restriction.
        results = await asyncio.gather(*operations, return_exceptions=True)
        failures = [value for value in results if isinstance(value, BaseException)]
        if failures:
            self.parallel = max(1, self.parallel // 2)
            delays = [retry_delay(error, 2) for error in failures]
            if None in delays:
                raise failures[delays.index(None)]
            raise failures[delays.index(max(delays))]
        self.parallel = min(4, self.parallel + 1)
        return results

    async def send_stream(self, topic, source, size, transfer, progress):
        return await self.send(topic, source, size=size, request=transfer.request, progress=progress)

    async def send(self, topic, source, *, request, size=None, progress=None, index=""):
        # Each logical publication has one identity across reconnects and re-uploads.
        token = secrets.token_hex(12)
        name = token + ".bin"
        if index:
            name = "index.enc" if index.startswith(HEAD) else f"index-{token}.enc"
        random_id = secrets.randbits(63)
        size = len(source) if size is None else size

        async def send_attempt():
            if callable(source):
                frames = source()
            else:
                frames = (bytes(source[i:i + FRAME]) for i in range(0, size, FRAME))
            try:
                uploaded = await self.upload_parts(frames, size, name, request, progress)
                return await self.publish(topic, uploaded, index, random_id, request)
            except (errors.FilePartMissingError, errors.FilePart0MissingError) as error:
                # Temporary parts can expire during a long flood wait. Rebuild only
                # this attachment with a fresh file ID and the same random_id.
                if progress:
                    progress(0, size)
                raise PartsExpired() from error

        return await request(send_attempt)

    async def upload_parts(self, frames, size, name, request, progress):
        file_id = secrets.randbits(63)
        parts = (size + FRAME - 1) // FRAME
        big = size > 10 * 1024 * 1024
        digest = None if big else hashlib.md5(usedforsecurity=False)
        sent = 0
        number = 0
        while number < parts:
            pending = []
            for _ in range(min(self.parallel, parts - number)):
                block = next(frames, None)
                if block is None or len(block) != min(FRAME, size - sent):
                    raise ValueError("Некорректная длина блока.")
                if big:
                    rpc = functions.upload.SaveBigFilePartRequest(file_id, number, parts, block)
                else:
                    digest.update(block)
                    rpc = functions.upload.SaveFilePartRequest(file_id, number, block)
                pending.append(rpc)
                number += 1
                sent += len(block)

            async def save(rpc):
                if not await self.client(rpc):
                    raise ConnectionError("Telegram не подтвердил блок файла.")
                pending.remove(rpc)

            async def send_batch():
                await self.ensure_connected()
                while pending:
                    await self.batch([save(rpc) for rpc in pending[:self.parallel]])

            await request(send_batch)
            if progress:
                progress(sent, size)
        if big:
            return types.InputFileBig(file_id, parts, name)
        return types.InputFile(file_id, parts, name, digest.hexdigest())

    async def publish(self, topic, uploaded, caption, random_id, request):
        media = types.InputMediaUploadedDocument(
            file=uploaded, mime_type="application/octet-stream", force_file=True,
            attributes=[types.DocumentAttributeFilename(uploaded.name)],
        )
        rpc = functions.messages.SendMediaRequest(
            topic.peer, media, caption, silent=True, random_id=random_id,
            reply_to=types.InputReplyToMessage(reply_to_msg_id=topic.id),
        )
        uncertain = False

        async def find_message():
            async for message in self.client.iter_messages(topic.peer, reply_to=topic.id, limit=20):
                if (topic.contains(message) and message.document and message.file.name == uploaded.name
                        and (message.raw_text or "") == caption):
                    return message.id
            return None

        async def submit():
            nonlocal uncertain
            await self.ensure_connected()
            if uncertain:
                found = await find_message()
                if found is not None:
                    return found
            uncertain = True
            try:
                response = await self.client(rpc)
            except errors.RandomIdDuplicateError:
                found = await find_message()
                if found is not None:
                    return found
                raise
            except errors.FloodError:
                uncertain = False
                raise
            if isinstance(response, types.UpdateShortSentMessage):
                return response.id
            for update in getattr(response, "updates", []):
                if isinstance(update, types.UpdateMessageID) and update.random_id == random_id:
                    return update.id
            found = await find_message()
            if found is None:
                raise ConnectionError("Telegram не вернул подтверждение записи.")
            return found

        return await request(submit)

    async def index_heads(self, topic, *, before=0):
        await self.ensure_connected()
        async for message in self.client.iter_messages(topic.peer, reply_to=topic.id, offset_id=before):
            if ((message.raw_text or "").startswith(HEAD) and message.document
                    and topic.contains(message) and message.out and not message.fwd_from):
                yield message

    async def delete_topic(self, topic, salt):
        if topic.id <= 1 or (await self.topics(topic.peer)).get(topic.id) != (topic, salt):
            raise ValueError("Тема диска изменилась. Обнови список дисков.")
        while True:
            result = await self.client(functions.messages.DeleteTopicHistoryRequest(
                peer=topic.peer, top_msg_id=topic.id))
            if not getattr(result, "offset", 0):
                break

    async def delete_messages(self, topic, ids):
        # IDs belong to the whole supergroup. Never delete an unchecked ID.
        await self.ensure_connected()
        ids = list(ids)
        for start in range(0, len(ids), 100):
            batch = ids[start:start + 100]
            messages = await self.client.get_messages(topic.peer, ids=batch)
            valid = []
            for message in messages:
                if message is None:
                    continue
                if not topic.contains(message) or not message.document or message.id not in batch:
                    raise ValueError("Вложение не принадлежит выбранному диску.")
                valid.append(message.id)
            if valid:
                await self.client.delete_messages(topic.peer, valid)

    async def document(self, topic, message_id: int):
        await self.ensure_connected()
        message = await self.client.get_messages(topic.peer, ids=message_id)
        if not message or not message.document or not topic.contains(message):
            raise OSError("Вложение отсутствует в теме диска.")
        return message

    async def read(self, message, progress=None) -> bytes:
        await self.ensure_connected()
        payload = await self.client.download_media(message, file=bytes, progress_callback=progress)
        if payload is None:
            raise OSError("Не удалось прочитать вложение в Telegram.")
        return payload

    async def read_range(self, message, offset, length):
        try:
            return await self._read_range(message, offset, length)
        except (errors.FileReferenceExpiredError, errors.FileReferenceInvalidError):
            # Long waits can outlive the reference stored on this message.
            reply = message.reply_to
            topic = Topic(message.input_chat, reply.reply_to_top_id or reply.reply_to_msg_id)
            fresh = await self.document(topic, message.id)
            message.media = fresh.media
            return await self._read_range(message, offset, length)

    async def _read_range(self, message, offset, length):
        await self.ensure_connected()
        if offset < 0 or length <= 0 or offset + length > message.document.size:
            raise OSError("Диапазон выходит за границы вложения.")
        requests = list(aligned_ranges(offset, length))

        async def fetch(start, size):
            stream = self.client.iter_download(message, offset=start, request_size=size, limit=1)
            try:
                data = await anext(stream, b"")
                if len(data) < min(size, message.document.size - start):
                    raise ConnectionError("Telegram вернул неполный блок.")
                return data
            finally:
                await stream.close()

        result = bytearray()
        while requests:
            group = requests[:self.parallel]
            del requests[:len(group)]
            for block in await self.batch([fetch(*pair) for pair in group]):
                result.extend(block)
        skip = offset - offset % 4096
        return bytes(result[offset - skip:offset - skip + length])


def aligned_ranges(offset, length):
    # Power-of-two requests stay inside Telegram's 1 MiB boundaries.
    start = offset // 4096 * 4096
    end = (offset + length + 4095) // 4096 * 4096
    while start < end:
        size = FRAME
        while start % size or size > end - start:
            size //= 2
        yield start, size
        start += size
