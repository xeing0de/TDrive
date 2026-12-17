import asyncio
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path

from PySide6.QtCore import QLockFile, QStandardPaths
from PySide6.QtWidgets import QApplication, QMessageBox

from .window import DriveWindow


class EventLoop:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def submit(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop)

    def close(self):
        async def shutdown():
            pending = asyncio.all_tasks() - {asyncio.current_task()}
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await self.loop.shutdown_asyncgens()

        try:
            self.submit(shutdown()).result(timeout=8)
        except TimeoutError:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=2)
        if not self.thread.is_alive():
            self.loop.close()


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("TDrive")
    app.setDesktopFileName("TDrive")
    app.setOrganizationName("TDrive")
    app.setStyle("Fusion")
    if os.name != "nt":
        os.umask(0o077)

    config = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation))
    config.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(config / "tdrive.lock"))
    lock.setStaleLockTime(0)
    if not lock.tryLock(0):
        if lock.error() == QLockFile.LockError.LockFailedError:
            message = "Другой экземпляр TDrive уже открыт."
        else:
            message = f"Не удалось создать файл блокировки в {config}. Проверь права на запись."
        QMessageBox.warning(None, "TDrive", message)
        return 1

    temp_root = config / "temporary"
    temp_root.mkdir(mode=0o700, exist_ok=True)
    for previous in temp_root.iterdir():
        if previous.is_dir():
            shutil.rmtree(previous, ignore_errors=True)
    temp = Path(tempfile.mkdtemp(prefix="run-", dir=temp_root))

    loop = EventLoop()
    window = DriveWindow(loop, config, temp)
    window.show()
    try:
        return app.exec()
    finally:
        try:
            if window.storage is not None:
                try:
                    password = window.store.password if window.store else None
                    loop.submit(disconnect(window.storage, window.vault, password)).result(timeout=8)
                except TimeoutError:
                    pass
        finally:
            loop.close()
            shutil.rmtree(temp, ignore_errors=True)
            lock.unlock()


async def disconnect(storage, vault, password):
    try:
        if password and vault.path.exists() and storage.saved_credentials is not None:
            current = storage.credentials()
            if current.session and current != storage.saved_credentials:
                await asyncio.to_thread(vault.save, current, password.decode())
    finally:
        try:
            await asyncio.wait_for(storage.client.disconnect(), timeout=6)
        except (TimeoutError, ConnectionError):
            pass
