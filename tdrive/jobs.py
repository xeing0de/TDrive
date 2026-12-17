"""One writer at a time, independently of the currently displayed folder."""
import asyncio
from collections import deque
from dataclasses import dataclass

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QListWidget,
                               QMenu, QMessageBox, QSystemTrayIcon, QVBoxLayout, QWidget)

from .transfer import TransferStopped, stop_context


@dataclass
class Job:
    label: str
    operation: object
    callback: object


class Jobs:
    def init_jobs(self, frame):
        self.queue = deque()
        self.current_job = None
        self.history_log = deque(maxlen=30)
        self.worker = None
        self.quitting = False
        self.panel = QWidget(objectName="transfers")
        box = QVBoxLayout(self.panel)
        box.setContentsMargins(14, 8, 14, 8)
        row = QHBoxLayout()
        row.addWidget(QLabel("Операции", objectName="fieldLabel"))
        row.addStretch()
        self.button("Убрать из очереди", self.remove_waiting, row)
        self.button("Очистить историю", self.clear_log, row)
        self.tool(row, "close", "Скрыть панель", self.panel.hide)
        box.addLayout(row)
        self.tasks = QListWidget()
        self.tasks.setFixedHeight(104)
        box.addWidget(self.tasks)
        frame.addWidget(self.panel)
        self.panel.hide()
        self.tray = QSystemTrayIcon(self)
        self.tray.setToolTip("TDrive")
        self.tray_menu = QMenu(self)
        self.tray_menu.addAction("Открыть TDrive", self.restore_window)
        self.tray_menu.addAction("Выйти", self.tray_exit)
        self.tray.setContextMenu(self.tray_menu)
        self.tray.activated.connect(self.tray_clicked)

    def tray_exit(self):
        self.restore_window()
        self.close()

    def tray_clicked(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.restore_window()

    def restore_window(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def minimize(self):
        if self.to_tray.isChecked() and QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()
            self.hide()
        else:
            self.showMinimized()

    def notify(self, text):
        if self.notifications.isChecked() and QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()
            if self.tray.supportsMessages():
                self.tray.showMessage("TDrive", text)

    def refresh_queue(self):
        index = self.tasks.currentRow()
        self.tasks.clear()
        if self.current_job:
            self.tasks.addItem("▶   " + self.current_job.label)
        for job in self.queue:
            self.tasks.addItem("В очереди   ·   " + job.label)
        self.tasks.addItems(list(self.history_log))
        for i in range(self.tasks.count()):
            self.tasks.item(i).setToolTip(self.tasks.item(i).text())
        if index >= 0:
            self.tasks.setCurrentRow(index)
        count = len(self.queue) + int(bool(self.current_job))
        self.panel_btn.setText(f"Операции · {count}" if count else "Операции")

    def clear_log(self):
        self.history_log.clear()
        self.refresh_queue()

    def remove_waiting(self):
        index = self.tasks.currentRow() - int(bool(self.current_job))
        if 0 <= index < len(self.queue):
            self.queue[index].operation.close()
            del self.queue[index]
            self.refresh_queue()

    def enqueue(self, operation, on_done=None, *, label):
        if self.quitting:
            operation.close()
            return
        self.queue.append(Job(label, operation, on_done))
        self.refresh_queue()
        if self.busy:
            self.panel.show()
        self.start_next()

    def start_next(self):
        if self.busy or not self.queue or self.quitting:
            return
        self.current_job = self.queue.popleft()
        self.refresh_queue()
        job = self.current_job
        self.run(job.operation, job.callback, label=job.label)

    async def controlled(self, operation):
        self.worker = asyncio.current_task()
        token = stop_context.set(self.stop_transfer)
        try:
            return await operation
        except asyncio.CancelledError:
            raise TransferStopped() from None
        finally:
            self.worker = None
            stop_context.reset(token)

    def request_stop(self):
        self.stop_transfer.set()
        self.stop_button.setEnabled(False)
        self.pause_button.setEnabled(False)
        self.status.setText("Останавливаем операцию…")
        task = self.worker
        if task:
            # Give cooperative cancellation time to clean up the current group.
            QTimer.singleShot(1300, lambda: self.interrupt(task))

    def interrupt(self, task):
        if self.worker is task and not task.done():
            task.get_loop().call_soon_threadsafe(task.cancel)

    def finish_job(self, callback, value, error):
        job = self.current_job
        self.current_job = None
        if isinstance(error, TransferStopped):
            result = "Остановлено"
        elif error:
            result = "Ошибка · " + (str(error) or type(error).__name__)
        else:
            result = value if isinstance(value, str) else "Готово"
        self.history_log.appendleft(f"{job.label}   ·   {result}")
        self.refresh_queue()
        self.status.setText(result)
        if error or self.quitting:
            self.panel.setVisible(not self.quitting)
        if not self.quitting:
            if self.disk and self.disk.id not in self.store.disks:
                self.disk = self.folder = None
            if self.disk and self.folder not in self.disk.entries:
                self.folder = None
            self.render_tree()
            self.render_files()
            if not error and callback:
                callback(value)
            if self.disk and self.disk.cleanup_failed:
                self.status.setText("Индекс записан. Часть старых вложений осталась в Telegram.")
            self.recovery_notice()
            if not self.queue or error:
                self.notify("Ошибка операции. Проверь очередь TDrive." if error else result)
            QTimer.singleShot(0, self.start_next)

    def closeEvent(self, event):
        if self.busy or self.queue:
            event.ignore()
            if not self.quitting and QMessageBox.question(
                    self, "Выход из TDrive", "Остановить операцию, очистить очередь и выйти?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
                self.quitting = True
                while self.queue:
                    self.queue.popleft().operation.close()
                if self.busy:
                    self.request_stop()
                else:
                    QTimer.singleShot(0, self.close)
            return
        self.clear_clipboard()
        self.stop_previews()
        if self.browse_future:
            self.browse_future.cancel()
        self.tray.hide()
        if self.explorer.sizes()[0] and self.pages.currentWidget() is self.explorer:
            self.preferences.setValue("sidebar", self.explorer.sizes()[0])
        event.accept()
