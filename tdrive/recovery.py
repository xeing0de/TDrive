"""Encrypted, per-disk upload journal. Only pending additions are recorded."""
import os
import uuid
from pathlib import Path

import msgpack
from nacl.secret import Aead


class Journal:
    def __init__(self, directory, disk):
        self.path = Path(directory) / f"{disk.id}-{disk.salt.hex()}.enc"
        self.key = disk.key
        self.context = f"tdrive:pending:{disk.id}".encode()

    def save(self, entries):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        data = Aead(self.key).encrypt(msgpack.packb(entries), aad=self.context)
        temp = self.path.with_suffix(".part")
        with temp.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(self.path)

    def read(self):
        if not self.path.exists():
            return {}
        raw = Aead(self.key).decrypt(self.path.read_bytes(), aad=self.context)
        return msgpack.unpackb(raw, raw=False)

    def clear(self):
        self.path.unlink(missing_ok=True)


def recovery_tree(pending, existing, name):
    """Import missing files under a new folder, never overwrite concurrent edits."""
    root = uuid.uuid4().hex
    result = {root: {"kind": "folder", "name": name, "parent": None}}
    folders = {}
    for key, entry in pending.items():
        if key in existing or entry["kind"] != "file":
            continue
        parent = entry["parent"]
        chain = []
        while parent is not None and parent not in folders:
            chain.append(parent)
            parent = pending[parent]["parent"]
        target = folders.get(parent, root)
        for folder in reversed(chain):
            new_id = uuid.uuid4().hex
            result[new_id] = dict(pending[folder], parent=target)
            target = folders[folder] = new_id
        result[key] = dict(entry, parent=target)
    return result
