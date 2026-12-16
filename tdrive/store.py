import asyncio
import os
import re
import secrets
import stat
import tempfile
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path

from nacl.exceptions import CryptoError

from . import crypto, index as disk_index
from .transfer import Transfer, TransferStopped, cloud_request
from . import containers
from .telegram import DEFAULT_LIMIT, Topic

FORMAT = 2
MASTER_CONTEXT = b"tdrive:master:v1"


def validate_name(name):
    windows_devices = r"(?i:CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³])"
    if (not name or name in {".", ".."} or name[-1] in " ."
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
            or re.fullmatch(windows_devices, name.split(".", 1)[0].rstrip())
            or len(name.encode("utf-8")) > 240):
        raise ValueError("Имя должно быть допустимо в Linux и Windows.")
    return name


@dataclass
class Conflict:
    incoming: containers.UploadFile
    existing_id: str
    existing: dict
    copy_name: str = ""


def copy_name(name, parent, reserved):
    suffix = Path(name).suffix
    stem = name[:-len(suffix)] if suffix else name
    number = 1
    while True:
        tail = f"_{number}{suffix}"
        available = 240 - len(tail.encode())
        if available < 1:
            raise ValueError(f"Слишком длинное расширение файла «{name}».")
        prefix = stem.encode()[:available].decode(errors="ignore")
        candidate = validate_name(prefix + tail)
        key = parent, candidate.casefold()
        if key not in reserved:
            reserved.add(key)
            return candidate
        number += 1


@dataclass
class Disk:
    id: int
    topic: Topic
    salt: bytes
    key: bytes
    index: dict
    needs_reload: bool = False
    index_ids: list[int] = field(default_factory=list)
    scan_history: bool = True
    cleanup_failed: bool = False

    @property
    def entries(self):
        return self.index["entries"]


class DriveStore:
    def __init__(self, transport):
        self.transport = transport
        self.record = None
        self.forum = None
        self.password = None
        self.disks = {}
        self.topics = {}
        self.limit = DEFAULT_LIMIT
        self.user_id = None

    def lock(self):
        self.password = None
        self.user_id = None
        self.disks.clear()
        self.topics.clear()
        self.record = None
        self.forum = None

    async def inspect_account(self, user_id, report):
        self.lock()
        report("Поиск супергруппы [Disk]", 0, 0)
        self.forum = await cloud_request(report, "Подключение к [Disk]", self.transport.ensure_forum)
        record = await cloud_request(report, "Проверка General", self.transport.account_record, self.forum)
        self.topics = await cloud_request(report, "Поиск тем дисков", self.transport.topics, self.forum)
        self.limit = await self.transport.attachment_limit()
        self.user_id = user_id
        self.record = record
        return record is None and not self.topics

    def verify_record(self, password, record):
        try:
            key = crypto.derive(password, record[:16])
            if crypto.unseal(key, record[16:], MASTER_CONTEXT) != {"account": self.user_id}:
                raise CryptoError()
        except CryptoError:
            raise ValueError("Неверный мастер-пароль.") from None

    async def unlock(self, password, report):
        if self.user_id is None:
            raise ValueError("Сначала подключись к аккаунту Telegram.")
        if not password:
            raise ValueError("Введите мастер-пароль.")
        password = password.encode()
        if self.record is not None:
            self.verify_record(password, self.record)

        disks = {}
        locked = 0
        missing = 0
        for number, (disk_id, (topic, salt)) in enumerate(self.topics.items(), 1):
            label = f"Проверка диска {number} из {len(self.topics)}"
            report(label, 0, 0)
            try:
                message = await cloud_request(report, label, self.transport.latest_index, topic)
                if message is None:
                    missing += 1
                    continue
                key = crypto.derive(password, salt)
                info = disk_index.summary(key, disk_id, message)
                disk = Disk(disk_id, topic, salt, key, {"name": info["name"]})
            except CryptoError:
                locked += 1
                continue
            disks[disk_id] = disk
        if self.topics and not disks and self.record is None:
            if locked:
                raise ValueError("Мастер-пароль не открывает ни одного диска.")
            raise ValueError("В темах [Disk] нет доступных индексов TDrive.")
        if self.record is None:
            salt = secrets.token_bytes(16)
            data = salt + crypto.seal(crypto.derive(password, salt), {"account": self.user_id}, MASTER_CONTEXT)
            label = "Сохранение проверочной записи в General"
            report(label, 0, 0)
            self.record = await cloud_request(report, label, self.transport.register_account,
                                              self.forum, data, secrets.randbits(63))
            if self.record != data:
                self.verify_record(password, self.record)
        self.password = password
        self.disks = disks
        return locked, missing

    async def cleanup(self, disk, obsolete, report):
        try:
            if disk.scan_history:
                report("Проверка старых версий индекса", 0, 0)
                async for message_id in self.transport.old_indexes(disk.topic, max(disk.index_ids)):
                    obsolete.add(message_id)
            obsolete.difference_update(disk.index_ids)
            if obsolete:
                report("Удаление старых версий индекса", 0, 0)
                await self.transport.delete_messages(disk.topic, obsolete)
            disk.scan_history = disk.cleanup_failed = False
        except Exception:
            # The current index is already valid. Retry housekeeping on the next save.
            disk.scan_history = disk.cleanup_failed = True

    async def open_disk(self, disk_id, report, *, reload=False):
        old = self.disks[disk_id]
        if not reload and not old.needs_reload and "entries" in old.index:
            return old
        report(f"Открытие диска «{old.index['name']}»", 0, 0)
        message = await cloud_request(report, "Открытие диска", self.transport.latest_index, old.topic)
        if message is None:
            raise OSError("В теме отсутствует индекс диска.")
        info = disk_index.summary(old.key, disk_id, message)
        index, ids = await disk_index.read(self.transport, old, message, info, report)
        if index.get("version") != FORMAT or not isinstance(index.get("entries"), dict):
            raise ValueError("Версия индекса диска не поддерживается.")
        disk = replace(old, index=index, index_ids=ids, needs_reload=False)
        self.disks[disk_id] = disk
        return disk

    @staticmethod
    def ensure_current(disk):
        if disk.needs_reload:
            raise OSError("Telegram не подтвердил последнюю запись. Обнови диск перед изменениями.")

    async def commit(self, disk, index, report, *, retired=()):
        self.ensure_current(disk)
        if disk.index_ids:
            latest = await cloud_request(report, "Проверка версии диска", self.transport.latest_index, disk.topic)
            if latest is None or latest.id != max(disk.index_ids):
                disk.needs_reload = True
                raise OSError("Индекс изменился на другом устройстве или удалён. Обнови диск (F5) и повтори действие.")
        obsolete = set(disk.index_ids).union(retired)
        report("Запись индекса в тему диска", 0, 0)
        try:
            ids = await disk_index.write(self.transport, disk, index, self.limit, report)
        except Exception:
            disk.scan_history = True
            disk.needs_reload = True
            raise
        disk.index = index
        disk.index_ids = ids
        await self.cleanup(disk, obsolete, report)

    async def create_disk(self, name, report):
        name = validate_name(name)
        salt = secrets.token_bytes(16)
        report("Создание диска в Telegram", 0, 0)
        key = crypto.derive(self.password, salt)
        topic = await cloud_request(report, "Создание темы диска", self.transport.create_topic,
                                    self.forum, salt, secrets.randbits(63))
        disk = Disk(topic.id, topic, salt, key, {}, scan_history=False)
        await self.commit(disk, {"version": FORMAT, "name": name, "entries": {}}, report)
        self.disks[disk.id] = disk
        self.topics[disk.id] = (topic, salt)
        return disk

    @staticmethod
    def check_parent(disk, parent):
        if parent is not None and disk.entries.get(parent, {}).get("kind") != "folder":
            raise ValueError("Папка назначения отсутствует.")

    @staticmethod
    def check_name(disk, parent, name, ignore=None):
        validate_name(name)
        if any(entry["name"].casefold() == name.casefold() and entry["parent"] == parent
               for entry_id, entry in disk.entries.items() if entry_id != ignore):
            raise ValueError(f"Имя «{name}» уже используется в этой папке.")

    async def mkdir(self, disk, parent, name, report):
        self.check_parent(disk, parent)
        self.check_name(disk, parent, name)
        entry_id = uuid.uuid4().hex
        index = dict(disk.index, entries=disk.entries.copy())
        index["entries"][entry_id] = {"kind": "folder", "name": name, "parent": parent}
        await self.commit(disk, index, report)
        return entry_id

    async def move(self, disk, entry_id, parent, name, report):
        self.check_parent(disk, parent)
        self.check_name(disk, parent, name, entry_id)
        cursor = parent
        while cursor is not None:
            if cursor == entry_id:
                raise ValueError("Нельзя переместить папку внутрь неё самой.")
            cursor = disk.entries[cursor]["parent"]
        index = dict(disk.index, entries=disk.entries.copy())
        index["entries"][entry_id] = dict(disk.entries[entry_id], parent=parent, name=name)
        await self.commit(disk, index, report)

    async def delete(self, disk, entry_ids, report):
        remove = set(entry_ids)
        children = {}
        for entry_id, entry in disk.entries.items():
            children.setdefault(entry["parent"], []).append(entry_id)
        pending = list(remove)
        while pending:
            for entry_id in children.get(pending.pop(), []):
                if entry_id not in remove:
                    pending.append(entry_id)
                    remove.add(entry_id)
        index = dict(disk.index, entries=disk.entries.copy())
        removed = [index["entries"].pop(entry_id) for entry_id in remove]
        obsolete = containers.references(removed) - containers.references(index["entries"].values())
        await self.commit(disk, index, report)
        if obsolete:
            report("Удаление вложений из Telegram", 0, 0)
            await self.transport.delete_messages(disk.topic, obsolete)

    async def compact(self, disk, report):
        self.ensure_current(disk)
        index = dict(disk.index, entries=disk.entries.copy())
        obsolete = await containers.repack(self.transport, disk, index["entries"], report)
        if obsolete:
            await self.commit(disk, index, report)
            await self.transport.delete_messages(disk.topic, obsolete)
        return len(obsolete)

    async def upload(self, disk, parent, path, report):
        await self.upload_many(disk, parent, [path], report)

    async def upload_many(self, disk, parent, paths, report, stopped=None, paused=None, *, resolve=None):
        self.ensure_current(disk)
        self.check_parent(disk, parent)
        report("Подсчёт файлов", 0, 0)
        draft = dict(disk.index, entries=disk.entries.copy())
        entries = draft["entries"]
        existing = {(entry["parent"], entry["name"].casefold()): entry_id
                    for entry_id, entry in entries.items()}
        names = set()
        conflicts = []
        skipped = 0
        pending = [(path, parent) for path in reversed(paths)]
        files = []
        while pending:
            if stopped and stopped.is_set():
                return "Остановлено до отправки файлов"
            if len(names) and len(names) % 256 == 0:
                count = len(names) + len(pending)
                report(f"Подсчёт файлов · проверено {len(names)} из {count}", len(names), count)
                await asyncio.sleep(0)
            path, destination = pending.pop()
            name = validate_name(path.name)
            key = destination, name.casefold()
            if key in names:
                raise ValueError(f"Имя «{name}» уже используется в этой папке.")
            names.add(key)
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise ValueError(f"Символическая ссылка: {name}")
            previous = existing.get(key)
            if previous is not None:
                entry = entries[previous]
                if entry["kind"] == "folder" and stat.S_ISDIR(info.st_mode) and name == entry["name"]:
                    pending.extend((child, previous) for child in reversed(sorted(path.iterdir())))
                    continue
                if entry["kind"] == "file" and stat.S_ISREG(info.st_mode):
                    if resolve is not None:
                        incoming = containers.UploadFile(path, destination, info.st_size, info.st_mtime_ns, name)
                        conflicts.append(Conflict(incoming, previous, entry))
                        continue
                    if (entry["name"] == name and entry["size"] == info.st_size
                            and entry["mtime_ns"] == info.st_mtime_ns):
                        skipped += 1
                        continue
                raise ValueError(f"Имя «{name}» уже используется в этой папке.")
            if stat.S_ISDIR(info.st_mode):
                folder = uuid.uuid4().hex
                entries[folder] = {"kind": "folder", "name": name, "parent": destination}
                pending.extend((child, folder) for child in reversed(sorted(path.iterdir())))
            elif stat.S_ISREG(info.st_mode):
                files.append(containers.UploadFile(path, destination, info.st_size, info.st_mtime_ns, name))
            else:
                raise ValueError(f"Не удалось прочитать «{name}».")
        if conflicts:
            reserved = names.union(existing)
            for conflict in conflicts:
                item = conflict.incoming
                conflict.copy_name = copy_name(item.name, item.parent, reserved)
            report(f"Совпадения имён · {len(conflicts)}", 0, 0)
            choices = await resolve(conflicts)
            if choices is None:
                return "Загрузка отменена"
            for conflict, choice in zip(conflicts, choices, strict=True):
                item = conflict.incoming
                if choice == "keep":
                    skipped += 1
                    continue
                if choice == "replace":
                    item.replace_id = conflict.existing_id
                    item.name = conflict.existing["name"]
                elif choice == "both":
                    item.name = conflict.copy_name
                else:
                    raise ValueError("Неизвестный вариант разрешения конфликта.")
                files.append(item)

        transfer = Transfer([item.size for item in files], report, "Отправлено", stopped, paused)
        saved_count = 0

        async def checkpoint():
            nonlocal saved_count
            removed = disk.entries.keys() - entries.keys()
            retired = set()
            if removed:
                retired = containers.references(disk.entries[key] for key in removed)
                retired.difference_update(containers.references(entries.values()))
            await self.commit(disk, dict(draft, entries=entries.copy()), report, retired=retired)
            saved_count = transfer.completed

        try:
            await containers.upload_groups(self.transport, disk, files, self.limit, transfer, entries, checkpoint)
        except TransferStopped:
            if transfer.completed > saved_count and not disk.needs_reload:
                await checkpoint()
            return f"Остановлено · отправлено {transfer.completed} из {len(files)}"
        except Exception as error:
            if transfer.completed > saved_count and not disk.needs_reload:
                await checkpoint()
            raise OSError(f"Отправлено {transfer.completed} из {len(files)}. {error}") from error
        if files or len(entries) != len(disk.entries):
            await checkpoint()
        result = f"Отправлено файлов: {len(files)}"
        if skipped:
            result += f" · Уже на диске: {skipped}"
        return result

    async def download_many(self, disk, ids, directory, report, paused=None, stopped=None):
        sizes = [disk.entries[file_id]["size"] for file_id in ids]
        transfer = Transfer(sizes, report, "Скачано", stopped, paused)
        reader = containers.Reader(self.transport, disk, ids, transfer)
        paths = {}
        for file_id in sorted(ids, key=lambda key: disk.entries[key]["chunks"][0][:2]):
            await transfer.check_controls()
            entry = disk.entries[file_id]
            name = validate_name(entry["name"])
            fd, staging = tempfile.mkstemp(prefix=".tdrive-", suffix=".part", dir=directory)
            temporary = Path(staging)
            try:
                with os.fdopen(fd, "wb") as output:
                    await reader.read_file(file_id, output)
                paths[file_id] = publish(temporary, directory, name)
            finally:
                temporary.unlink(missing_ok=True)
            transfer.finish_group([entry["size"]])
        return [paths[file_id] for file_id in ids]

    async def download(self, disk, file_id, directory, report):
        return (await self.download_many(disk, [file_id], directory, report))[0]


def publish(staged, directory, name):
    path = Path(name)
    for number in range(10000):
        filename = name if number == 0 else f"{path.stem} ({number}){path.suffix}"
        target = directory / filename
        try:
            with target.open("xb"):
                pass
        except FileExistsError:
            continue
        try:
            staged.replace(target)
        except OSError:
            target.unlink(missing_ok=True)
            raise
        return target
    raise OSError("Не удалось выбрать свободное имя для скачивания.")
