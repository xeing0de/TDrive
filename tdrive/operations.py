"""Tree operations shared by the clipboard, drag-and-drop and downloads."""
import os
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from . import containers, index
from .transfer import Transfer


def roots(entries, ids):
    selection = dict.fromkeys(ids)
    if not selection.keys() <= entries.keys():
        raise ValueError("Выделенные объекты были удалены или заменены. Выдели их заново.")
    result = []
    for key in selection:
        parent = entries[key]["parent"]
        while parent is not None and parent not in selection:
            parent = entries[parent]["parent"]
        if parent is None:
            result.append(key)
    return result


def subtree(entries, ids):
    if not ids:
        return
    children = defaultdict(list)
    for key, entry in entries.items():
        children[entry["parent"]].append(key)
    pending = list(reversed(roots(entries, ids)))
    while pending:
        key = pending.pop()
        yield key
        pending.extend(reversed(children[key]))


def location(disk, parent):
    names = []
    while parent is not None:
        entry = disk.entries[parent]
        names.append(entry["name"])
        parent = entry["parent"]
    return " / ".join([disk.index["name"], *reversed(names)])


@dataclass(frozen=True)
class Incoming:
    name: str
    kind: str
    size: int | None
    mtime_ns: int | None
    path: Path | None = None
    disk: object = None
    entry_id: str | None = None


@dataclass
class Conflict:
    incoming: Incoming
    existing_id: str
    existing: dict
    copy_name: str
    parent: str | None


async def plan_placements(disk, parent, incoming, resolve, report):
    from .store import copy_name

    existing = {(entry["parent"], entry["name"].casefold()): key
                for key, entry in disk.entries.items() if entry["parent"] == parent}
    reserved = set(existing) | {(parent, item.name.casefold()) for item in incoming.values()}
    seen = set()
    planned = {}
    conflicts = {}
    for key, item in incoming.items():
        name_key = parent, item.name.casefold()
        old_id = existing.get(name_key)
        if name_key in seen:
            planned[key] = copy_name(item.name, parent, reserved), None
        elif old_id is None:
            planned[key] = item.name, None
        elif resolve is None:
            raise ValueError(f"Имя «{item.name}» уже используется в этой папке.")
        else:
            conflicts[key] = Conflict(item, old_id, disk.entries[old_id],
                                      copy_name(item.name, parent, reserved), parent)
        seen.add(name_key)
    if conflicts:
        report(f"Совпадения имён · {len(conflicts)}", 0, 0)
        choices = await resolve(list(conflicts.values()))
        if choices is None:
            return None
        for (key, conflict), choice in zip(conflicts.items(), choices, strict=True):
            if choice == "replace":
                planned[key] = conflict.existing["name"], conflict.existing_id
            elif choice == "both":
                planned[key] = conflict.copy_name, None
            elif choice != "keep":
                raise ValueError("Неизвестный вариант разрешения конфликта.")
    return planned


def new_folder(directory, name):
    for i in range(10000):
        target = directory / (name if not i else f"{name} ({i})")
        try:
            target.mkdir()
            return target
        except FileExistsError:
            continue
    raise OSError("Не удалось выбрать свободное имя папки.")


class TreeOperations:
    async def download_many(self, disk, ids, directory, report, paused=None, stopped=None):
        from .store import publish, validate_name

        selected = roots(disk.entries, ids)
        keys = list(subtree(disk.entries, selected))
        files = [key for key in keys if disk.entries[key]["kind"] == "file"]
        transfer = Transfer([disk.entries[k]["size"] for k in files], report, "Скачано", stopped, paused)
        reader = containers.Reader(self.transport, disk, files, transfer)
        paths = {}
        for key in keys:
            await transfer.check_controls()
            entry = disk.entries[key]
            if entry["kind"] == "folder":
                paths[key] = new_folder(paths.get(entry["parent"], directory), validate_name(entry["name"]))
        for key in sorted(files, key=lambda k: disk.entries[k]["chunks"][0][:2]):
            await transfer.check_controls()
            entry = disk.entries[key]
            name = validate_name(entry["name"])
            dest = paths.get(entry["parent"], directory)
            fd, stage = tempfile.mkstemp(prefix=".tdrive-", suffix=".part", dir=dest)
            temporary = Path(stage)
            try:
                with os.fdopen(fd, "wb") as stream:
                    await reader.read_file(key, stream)
                if "mtime_ns" in entry:
                    os.utime(temporary, ns=(entry["mtime_ns"], entry["mtime_ns"]))
                paths[key] = publish(temporary, dest, name)
            finally:
                temporary.unlink(missing_ok=True)
            transfer.finish_group([entry["size"]])
        return [paths[k] for k in selected]

    async def relocate(self, source, ids, target, parent, move, report, temp, stopped=None, paused=None,
                       *, resolve=None):
        await self.verify_current(source, report)
        if target is not source:
            await self.verify_current(target, report)
        self.check_parent(target, parent)
        if target.pending or target.recovered:
            raise ValueError("Сначала выполни восстановление на диске назначения.")
        ids = roots(source.entries, ids)
        entries = source.entries
        if source is target:
            ancestor = parent
            while ancestor is not None:
                if ancestor in ids:
                    raise ValueError("Нельзя вставить папку в неё саму.")
                ancestor = entries[ancestor]["parent"]
            if move:
                ids = [key for key in ids if entries[key]["parent"] != parent]
        if not ids:
            return "Перемещать нечего"
        incoming = {key: Incoming(entries[key]["name"], entries[key]["kind"],
                                  entries[key].get("size"), entries[key].get("mtime_ns"),
                                  disk=source, entry_id=key) for key in ids}
        selected = ids
        placements = await plan_placements(target, parent, incoming, resolve, report)
        if placements is None or stopped and stopped.is_set():
            return "Операция отменена"
        if not placements:
            return "Все совпадающие объекты оставлены на месте"

        replacements = [old for _, old in placements.values() if old is not None]
        ids = list(placements)
        if source is target and replacements:
            replaced = set(subtree(entries, replacements))
            if replaced.intersection(subtree(entries, selected)):
                raise ValueError("Нельзя заменить объект его собственной копией. Выбери «Сохранить оба».")
        if source is target and move:
            updated = entries.copy()
            for key in subtree(entries, replacements):
                del updated[key]
            for key, (name, _) in placements.items():
                updated[key] = dict(updated[key], name=name, parent=parent)
            await self.commit(source, dict(source.index, entries=updated), report)
            return "Перемещение завершено"

        # Re-encrypt content under independent keys. Skip rejected roots
        # before any files are downloaded, and hold originals until commit.
        with tempfile.TemporaryDirectory(dir=temp) as tmp:
            directory = Path(tmp)
            downloaded = await self.download_many(source, ids, directory, report, paused, stopped)
            outgoing = new_folder(directory, ".staged")
            paths = [path.rename(outgoing / placements[key][0]) for key, path in zip(ids, downloaded)]
            expected = sum(1 for _ in subtree(entries, ids))
            removed = sum(1 for _ in subtree(target.entries, replacements))
            before = len(target.entries)
            version = target.index_ids.copy()
            result = await self.upload_many(target, parent, paths, report, stopped, paused,
                                            replacements=replacements)
            if (version == target.index_ids or len(target.entries) - before != expected - removed
                    or stopped and stopped.is_set()):
                return "Копирование прервано. Оригиналы сохранены."
            if move:
                head, info, _ = await self.version(target, report)
                if head.id != max(target.index_ids):
                    target.needs_reload = True
                    raise OSError("Диск назначения изменился. Оригиналы сохранены.")
                verified, _ = await index.read(self.transport, target, head, info, report)
                if verified != target.index:
                    raise OSError("Не удалось проверить копию. Оригиналы сохранены.")
                try:
                    await self.delete(source, ids, report)
                except Exception as error:
                    raise OSError(f"Копия сохранена. Проверь исходный диск. {error}") from error
                return "Перемещение завершено"
            return result
