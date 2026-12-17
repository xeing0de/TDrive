import asyncio
import re
import secrets
import stat
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path

from nacl.exceptions import CryptoError

from . import crypto, index as disk_index
from .operations import Incoming, TreeOperations, plan_placements, subtree
from .transfer import Transfer, TransferStopped, cloud_request
from . import containers
from .recovery import Journal, recovery_tree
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


def copy_name(name, parent, reserved):
    suffix = Path(name).suffix
    if len(suffix.encode()) > 224:
        suffix = ""
    stem = name[:-len(suffix)] if suffix else name
    number = 1
    while True:
        tail = f"_{number}{suffix}"
        available = 240 - len(tail.encode())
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
    previous: int = 0
    backup: tuple | None = None
    recovered: bool = False
    deleting: bool = False
    pending: bool = False
    cleanup_failed: bool = False

    @property
    def entries(self):
        return self.index["entries"]


class DriveStore(TreeOperations):
    def __init__(self, transport, journal_dir=None):
        self.journal_dir = journal_dir
        self._open_lock = asyncio.Lock()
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

    async def refresh_disks(self, report):
        fresh = DriveStore(self.transport, self.journal_dir)
        await fresh.inspect_account(self.user_id, report)
        result = await fresh.unlock(self.password.decode(), report)
        self.disks, self.topics = fresh.disks, fresh.topics
        self.forum, self.record, self.limit = fresh.forum, fresh.record, fresh.limit
        return result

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
                disk = Disk(disk_id, topic, salt, crypto.derive(password, salt), {})
                _, info, damaged = await cloud_request(report, label, disk_index.current, self.transport, disk)
                disk.index = {"name": info["name"]}
                disk.recovered = damaged
            except CryptoError:
                locked += 1
                continue
            except FileNotFoundError:
                missing += 1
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

    def journal(self, disk):
        if self.journal_dir:
            return Journal(self.journal_dir, disk)

    async def version(self, disk, report):
        return await cloud_request(report, "Проверка версии диска", disk_index.current, self.transport, disk)

    async def read_backup(self, disk, report):
        if disk.backup:
            return disk.backup
        if not disk.previous:
            raise ValueError("Нет предыдущей версии индекса.")
        message = await cloud_request(report, "Открытие резервной копии", self.transport.document,
                                      disk.topic, disk.previous)
        info = disk_index.summary(disk.key, disk.id, message)
        return await disk_index.read(self.transport, disk, message, info, report)

    async def open_disk(self, disk_id, report, *, reload=False):
        async with self._open_lock:
            return await self._load(disk_id, report, reload=reload)

    async def _load(self, disk_id, report, *, reload=False):
        old = self.disks[disk_id]
        if not reload and not old.needs_reload and "entries" in old.index:
            return old
        report(f"Открытие диска «{old.index['name']}»", 0, 0)
        message, info, damaged = await self.version(old, report)
        disk = replace(old, previous=info.get("backup", info.get("base", 0)), backup=None, needs_reload=False,
                       recovered=damaged, pending=False, deleting=info.get("deleting", False))
        try:
            index, ids = await disk_index.read(self.transport, disk, message, info, report)
        except (ValueError, CryptoError, OSError, KeyError) as error:
            if not disk.previous:
                raise
            try:
                index, ids = await self.read_backup(disk, report)
            except (OSError, CryptoError, ValueError, KeyError):
                raise error
            disk.recovered = True
            # The next commit must still compare against the damaged head.
            disk.backup = (index, ids)
            ids = [message.id]
        if index.get("version") != FORMAT or not isinstance(index.get("entries"), dict):
            raise ValueError("Версия индекса диска не поддерживается.")
        disk.index, disk.index_ids = index, ids
        journal = self.journal(disk)
        if journal and journal.path.exists():
            disk.pending = True
            try:
                pending = journal.read()
                if all(k in disk.entries for k, v in pending.items() if v["kind"] == "file"):
                    journal.clear()
                    disk.pending = False
            except (CryptoError, ValueError, OSError):
                pass
        self.disks[disk_id] = disk
        return disk

    @staticmethod
    def ensure_current(disk):
        if disk.needs_reload:
            raise OSError("Версия диска могла измениться. Обнови диск перед изменениями (F5).")

    async def verify_current(self, disk, report, *, allow_deletion=False):
        self.ensure_current(disk)
        if disk.deleting and not allow_deletion:
            raise OSError("Идёт удаление диска. Обнови диск перед изменениями.")
        if disk.index_ids:
            head, _, damaged = await self.version(disk, report)
            if head.id != max(disk.index_ids) or (damaged and not disk.recovered):
                disk.needs_reload = True
                raise OSError("Диск изменён на другом устройстве. Обнови диск (F5) и повтори действие.")

    async def commit(self, disk, index, report, *, restoring=False, deleting=False):
        if disk.recovered and not restoring:
            raise ValueError("Открыта резервная копия. Подтверди восстановление в настройках.")
        await self.verify_current(disk, report, allow_deletion=restoring)
        # Keep the whole previous revision, including its files and previews.
        # Never purge arbitrary messages found by a history search.
        obsolete = set()
        if disk.previous and not restoring and not deleting:
            try:
                older, pages = await self.read_backup(disk, report)
            except (OSError, CryptoError, ValueError, KeyError):
                disk.cleanup_failed = True
            else:
                obsolete = containers.references(older["entries"].values())
                obsolete -= containers.references(disk.entries.values())
                obsolete -= containers.references(index["entries"].values())
                obsolete.update(pages)
        report("Запись индекса в тему диска", 0, 0)
        previous = max(disk.index_ids, default=0)
        disk.needs_reload = True
        ids = await disk_index.write(self.transport, disk, index, self.limit, report, deleting=deleting)
        head, _, _ = await self.version(disk, report)
        if head.id != max(ids):
            # Delete only a confirmed losing proposal. A later valid edit may
            # already use this revision as its backup, so never purge that case.
            winner = disk_index.summary(disk.key, disk.id, head)
            if winner.get("base") == previous and head.id < max(ids):
                try:
                    await asyncio.wait_for(self.transport.delete_messages(disk.topic, ids), timeout=10)
                except Exception:
                    disk.cleanup_failed = True
            raise OSError("Одновременная запись с другого устройства. Обнови диск (F5).")
        if not (disk.recovered and disk.backup):
            disk.previous = previous
            disk.backup = (disk.index, disk.index_ids) if previous else None
        disk.index, disk.index_ids = index, ids
        disk.recovered = disk.needs_reload = False
        disk.deleting = deleting
        if obsolete:
            try:
                report("Очистка старых версий", 0, 0)
                await asyncio.wait_for(self.transport.delete_messages(disk.topic, obsolete), timeout=20)
                disk.cleanup_failed = False
            except Exception:
                disk.cleanup_failed = True

    async def restore(self, disk, report):
        restoring = disk.recovered or disk.deleting
        index = disk.index if restoring else (await self.read_backup(disk, report))[0]
        await self.commit(disk, index, report, restoring=restoring)

    def discard_pending(self, disk):
        self.journal(disk).clear()
        disk.pending = False

    async def recover_pending(self, disk, report):
        journal = self.journal(disk)
        name = "Восстановлено " + time.strftime("%Y-%m-%d %H-%M-%S")
        self.check_name(disk, None, name)
        additions = recovery_tree(journal.read(), disk.entries, name)
        if len(additions) > 1:
            for mid in containers.references(additions.values()):
                await cloud_request(report, "Проверка вложений", self.transport.document, disk.topic, mid)
            await self.commit(disk, dict(disk.index, entries=disk.entries | additions), report)
        journal.clear()
        disk.pending = False

    async def rename_disk(self, disk_id, name, report):
        disk = await self.open_disk(disk_id, report)
        await self.commit(disk, dict(disk.index, name=validate_name(name)), report)

    async def delete_disk(self, disk_id, report, *, expected_name=None):
        disk = await self.open_disk(disk_id, report)
        if expected_name is not None and disk.index["name"] != expected_name:
            raise OSError("Имя диска изменилось. Повтори подтверждение удаления.")
        if disk.pending or disk.recovered:
            raise ValueError("Сначала выполни восстановление в настройках.")
        # Compete with concurrent edits under the same ordered commit rule.
        # An interrupted deletion leaves a readable, write-protected disk.
        if not disk.deleting:
            await self.commit(disk, disk.index, report, deleting=True)
        await self.verify_current(disk, report, allow_deletion=True)
        report("Удаление темы диска", 0, 0)
        disk.needs_reload = True
        await self.transport.delete_topic(disk.topic, disk.salt)
        self.disks.pop(disk_id)
        self.topics.pop(disk_id, None)

    async def create_disk(self, name, report):
        name = validate_name(name)
        salt = secrets.token_bytes(16)
        report("Создание диска в Telegram", 0, 0)
        key = crypto.derive(self.password, salt)
        topic = await cloud_request(report, "Создание темы диска", self.transport.create_topic,
                                    self.forum, salt, secrets.randbits(63))
        disk = Disk(topic.id, topic, salt, key, {})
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

    async def delete(self, disk, entry_ids, report, *, expected=None):
        if expected is not None and disk.index_ids != expected:
            raise OSError("Содержимое диска изменилось. Проверь выделение перед удалением.")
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
        for entry_id in remove:
            del index["entries"][entry_id]
        await self.commit(disk, index, report)

    async def compact(self, disk, report):
        self.ensure_current(disk)
        index = dict(disk.index, entries=disk.entries.copy())
        obsolete = await containers.repack(self.transport, disk, index["entries"], report)
        if obsolete:
            await self.commit(disk, index, report)
        return len(obsolete)

    async def upload(self, disk, parent, path, report):
        await self.upload_many(disk, parent, [path], report)

    async def upload_many(self, disk, parent, paths, report, stopped=None, paused=None, *,
                          resolve=None, replacements=()):
        self.check_parent(disk, parent)
        if disk.pending or disk.recovered:
            raise ValueError("Сначала заверши восстановление в настройках.")
        await self.verify_current(disk, report)
        report("Подсчёт файлов", 0, 0)
        draft = dict(disk.index, entries=disk.entries.copy())
        entries = draft["entries"]

        def inspect(path):
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                kind = "folder"
            elif stat.S_ISREG(info.st_mode):
                kind = "file"
            else:
                raise ValueError(f"«{path.name}» — символическая ссылка или неподдерживаемый тип файла.")
            return Incoming(validate_name(path.name), kind, info.st_size if kind == "file" else None,
                            info.st_mtime_ns, path=path)

        incoming = {path: inspect(path) for path in paths}
        if replacements:
            # Relocation already resolved these conflicts against this revision.
            placements = {path: (item.name, None) for path, item in incoming.items()}
        else:
            placements = await plan_placements(disk, parent, incoming, resolve, report)
            if placements is None:
                return "Загрузка отменена"
            replacements = [old for _, old in placements.values() if old is not None]
        skipped = len(incoming) - len(placements)
        pending = [(incoming[path], parent, name) for path, (name, _) in reversed(placements.items())]
        files = []
        scanned = 0
        while pending:
            if stopped and stopped.is_set():
                return "Остановлено до отправки файлов"
            item, destination, name = pending.pop()
            scanned += 1
            if scanned % 256 == 0:
                report(f"Подсчёт объектов · {scanned}", scanned, scanned + len(pending))
                await asyncio.sleep(0)
            if item.kind == "folder":
                folder = uuid.uuid4().hex
                entries[folder] = {"kind": "folder", "name": name, "parent": destination}
                reserved = set()
                children = []
                for path in sorted(item.path.iterdir()):
                    child = inspect(path)
                    key = folder, child.name.casefold()
                    child_name = child.name
                    if key in reserved:
                        child_name = copy_name(child_name, folder, reserved)
                    else:
                        reserved.add(key)
                    children.append((child, folder, child_name))
                pending.extend(reversed(children))
            else:
                files.append(containers.UploadFile(item.path, destination, item.size, item.mtime_ns, name))

        removed = set(subtree(disk.entries, replacements)) if replacements else set()

        transfer = Transfer([item.size for item in files], report, "Отправлено", stopped, paused)
        saved_count = 0

        journal = self.journal(disk)
        unsaved = {}

        def remember(records):
            if journal:
                for key, entry in records.items():
                    while key is not None and key not in unsaved:
                        unsaved[key] = entry
                        key = entry["parent"]
                        entry = entries.get(key)
                journal.save(unsaved)
                disk.pending = True

        async def checkpoint():
            nonlocal saved_count
            await self.commit(disk, dict(draft, entries={key: entry for key, entry in entries.items()
                                                       if key not in removed}), report)
            saved_count = transfer.completed
            if journal:
                journal.clear()
                disk.pending = False
                unsaved.clear()

        try:
            await containers.upload_groups(self.transport, disk, files, self.limit, transfer, entries,
                                           None if removed else checkpoint, remember if journal else None)
        except TransferStopped:
            if not removed and transfer.completed > saved_count and not disk.needs_reload and not journal:
                await checkpoint()
            return f"Остановлено · отправлено {transfer.completed} из {len(files)}"
        except Exception as error:
            if (not removed and transfer.completed > saved_count and not disk.needs_reload
                    and unsaved.keys() <= entries.keys()):
                await checkpoint()
            raise OSError(f"Отправлено {transfer.completed} из {len(files)}. {error}") from error
        if files or len(entries) != len(disk.entries):
            await checkpoint()
        result = f"Отправлено файлов: {len(files)}"
        if skipped:
            result += f" · Пропущено объектов: {skipped}"
        return result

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
