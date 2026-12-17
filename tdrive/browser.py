"""Navigation, clipboard and disk commands for the explorer."""
import secrets

from PySide6.QtCore import QMimeData, Qt, QStringListModel
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QApplication, QDialog, QHBoxLayout, QInputDialog, QListView, QMenu,
                               QMessageBox, QVBoxLayout)

from .operations import location, roots
from .views import CREATE_DISK, ROLE, BrowserTabs
from .properties import PropertiesDialog

CLIP = "application/x-tdrive-selection"


class Browser:
    def init_tabs(self, right):
        self.browse_future = None
        self.clip = None
        self.zoom = min(228, max(100, self.preferences.value("zoom", 132, type=int)))
        row = QHBoxLayout()
        self.tabs = BrowserTabs()
        self.tabs.setExpanding(False)
        self.tabs.setDrawBase(False)
        self.tabs.setElideMode(Qt.TextElideMode.ElideRight)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.addTab("Мои диски")
        self.tabs.setTabData(0, (None, None))
        self.tabs.currentChanged.connect(self.switch_tab)
        self.tabs.tabCloseRequested.connect(self.close_tab)
        row.addWidget(self.tabs, 1)
        self.tool(row, "plus", "Новая вкладка · Ctrl+T", self.new_tab)
        right.addLayout(row)
        for key, action in [
            ("Ctrl+T", self.new_tab), ("Ctrl+W", lambda: self.close_tab(self.tabs.currentIndex())),
            ("Ctrl+Tab", lambda: self.cycle_tab(1)), ("Ctrl+Shift+Tab", lambda: self.cycle_tab(-1)),
            ("Ctrl+Shift+F", self.search_disk), ("Ctrl+J", lambda: self.panel.setVisible(self.panel.isHidden())),
            ("Alt+Return", self.properties), ("Ctrl+0", lambda: self.set_zoom(132)),
        ]:
            QShortcut(QKeySequence(key), self.explorer, context=Qt.ShortcutContext.WidgetWithChildrenShortcut,
                      activated=action)

    def set_zoom(self, width):
        self.zoom = max(100, min(228, width))
        self.preferences.setValue("zoom", self.zoom)
        self.files.adjust_grid()
        self.schedule_previews()

    def cycle_tab(self, delta):
        if self.can_browse():
            self.tabs.setCurrentIndex((self.tabs.currentIndex() + delta) % self.tabs.count())

    def new_tab(self, *_):
        if self.can_browse():
            index = self.tabs.addTab("Мои диски")
            self.tabs.setTabData(index, (None, None))
            self.tabs.setCurrentIndex(index)

    def close_tab(self, index):
        if not self.can_browse():
            return
        if self.tabs.count() == 1:
            self.navigate(None, None)
        else:
            self.tabs.removeTab(index)

    def reset_tabs(self):
        self.tabs.blockSignals(True)
        while self.tabs.count() > 1:
            self.tabs.removeTab(1)
        self.tabs.setTabData(0, (None, None))
        self.tabs.setTabText(0, "Мои диски")
        self.tabs.setTabToolTip(0, "")
        self.tabs.blockSignals(False)
        self.clear_clipboard()

    def switch_tab(self, tab):
        if tab < 0:
            return
        disk_id, parent = self.tabs.tabData(tab) or (None, None)
        if disk_id not in self.store.disks:
            disk_id = parent = None
        self.history = []
        self.position = -1
        self.navigate(disk_id, parent)

    def update_tab(self):
        if self.pages.currentWidget() is not self.explorer:
            return
        tab = self.tabs.currentIndex()
        title = location(self.disk, self.folder) if self.disk else "Мои диски"
        self.tabs.setTabData(tab, (self.disk.id if self.disk else None, self.folder))
        self.tabs.setTabText(tab, title.split(" / ")[-1].replace("&", "&&"))
        self.tabs.setTabToolTip(tab, title)

    def can_browse(self):
        return not self.quitting and (not self.busy or self.current_job is not None)

    def stop_browsing(self):
        if self.browse_future:
            self.browse_future.cancel()
            self.browse_future = None

    def background_open(self, disk_id, callback):
        future = self.loop.submit(self.store.open_disk(disk_id, lambda *_: None))
        self.browse_future = future
        self.tabs.setTabText(self.tabs.currentIndex(), "Открытие…")
        future.add_done_callback(lambda f: self.browsed.emit(f, callback))

    def browse_done(self, future, callback):
        if self.browse_future is not future or self.quitting:
            return
        self.browse_future = None
        try:
            disk = future.result()
        except Exception as error:
            self.update_tab()
            self.status.setText(str(error))
        else:
            if disk.id in self.store.disks:
                callback(disk)

    def search_disk(self):
        if self.active():
            self.everywhere.setChecked(True)
            self.search_scope()
            self.focus_search()
        elif not self.busy and self.store and self.store.disks:
            term, ok = QInputDialog.getText(self, "Поиск по всем дискам", "Часть имени файла или папки",
                                            text=self.search.text())
            if ok and term.strip():
                self.run(self.find_all(term.strip().casefold()), self.show_results, label="Поиск по всем дискам")

    async def find_all(self, term):
        found = []
        disks = list(self.store.disks)
        for i, disk_id in enumerate(disks):
            self.report("Поиск по всем дискам", i, len(disks))
            disk = await self.store.open_disk(disk_id, self.report, reload=True)
            for key, entry in disk.entries.items():
                if term in entry["name"].casefold():
                    found.append((location(disk, key), disk_id, key))
        return sorted(found)

    def show_results(self, found):
        if not found:
            self.status.setText("Совпадений нет")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(f"Поиск по всем дискам · найдено {len(found)}")
        dialog.resize(640, 430)
        layout = QVBoxLayout(dialog)
        results = QListView()
        results.setUniformItemSizes(True)
        results.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        results.setModel(QStringListModel([name for name, _, _ in found], results))
        results.setCurrentIndex(results.model().index(0, 0))
        results.activated.connect(dialog.accept)
        layout.addWidget(results)
        self.button("Открыть расположение", dialog.accept, layout, primary=True)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            _, disk_id, key = found[results.currentIndex().row()]
            self.navigate(disk_id, self.store.disks[disk_id].entries[key]["parent"])
            if item := self.visible_items.get(key):
                self.files.setCurrentItem(item)
                self.files.scrollToItem(item)
        dialog.deleteLater()

    def search_scope(self):
        if self.disk is None:
            self.everywhere.setChecked(False)
            self.search_disk()
        else:
            self.update_icon(self.everywhere)
            self.render_files()

    def locate(self, entry_id):
        self.navigate(self.disk.id, self.disk.entries[entry_id]["parent"])
        if item := self.visible_items.get(entry_id):
            self.files.setCurrentItem(item)
            self.files.scrollToItem(item)

    def clear_clipboard(self):
        clipboard = QApplication.clipboard()
        if getattr(self, "_mime", None) is not None and clipboard.mimeData() is self._mime:
            clipboard.clear()
        self._mime = self.clip = None

    def copy_selection(self, move):
        if not self.active():
            return
        ids = roots(self.disk.entries, self.selected_ids())
        if ids:
            token = secrets.token_bytes(16)
            self.clip = token, self.disk.id, ids, move
            mime = QMimeData()
            mime.setData(CLIP, token)
            self._mime = mime
            QApplication.clipboard().setMimeData(mime)
            self.status.setText(("Вырезано" if move else "Скопировано") + f" · {len(ids)}")

    def paste_selection(self, mime):
        if not self.clip or not mime or bytes(mime.data(CLIP)) != self.clip[0]:
            return False
        token, source_id, ids, move = self.clip
        source = self.store.disks.get(source_id)
        if not source or not all(k in source.entries for k in ids):
            self.status.setText("Источник изменился. Выдели объекты заново.")
            return True
        self.transfer_selection(source, ids, self.disk.id, self.folder, move)
        if move:
            self.clear_clipboard()
        return True

    def transfer_selection(self, source, ids, disk_id, parent, move):
        async def transfer():
            target = await self.store.open_disk(disk_id, self.report)
            return await self.store.relocate(source, ids, target, parent, move, self.report,
                                             self.temp, self.stop_transfer, self.paused,
                                             resolve=lambda conflicts: self.resolve_conflicts(conflicts, target))
        verb = "Перемещение" if move else "Копирование"
        self.enqueue(transfer(), label=f"{verb} · {len(ids)} → {self.store.disks[disk_id].index['name']}")

    def move_selected(self):
        if not self.active() or not (ids := self.selected_ids()):
            return
        options = {}
        for disk in self.store.disks.values():
            label = f"{disk.index['name']}  [{disk.id}]"
            options[label] = disk.id, None
            for key, entry in disk.index.get("entries", {}).items():
                if entry["kind"] == "folder":
                    options[label + " / " + location(disk, key).split(" / ", 1)[1]] = disk.id, key
        path, ok = QInputDialog.getItem(self, "Перемещение", "Диск или папка открытого диска",
                                       list(options), editable=False)
        if ok:
            self.transfer_selection(self.disk, ids, *options[path], True)

    def properties(self):
        if not self.active() or not (ids := self.selected_ids()):
            return
        dialog = PropertiesDialog(self, ids)
        dialog.exec()
        dialog.deleteLater()

    def tree_menu(self, pos):
        item = self.tree.itemAt(pos)
        if item and item.data(0, ROLE) != CREATE_DISK:
            key, parent = item.data(0, ROLE)
            if parent is None:
                self.disk_menu(key, self.tree.viewport().mapToGlobal(pos))

    def disk_menu(self, key, point):
        if self.busy:
            self.status.setText("Управление дисками доступно после завершения очереди.")
            return
        menu = QMenu(self)
        self.menu_action(menu, "rename", "Переименовать диск", lambda: self.disk_action(key, False))
        self.menu_action(menu, "delete", "Удалить диск…", lambda: self.disk_action(key, True))
        menu.exec(point)
        menu.deleteLater()

    def disk_action(self, key, delete):
        if self.busy or self.queue or not self.store or key not in self.store.disks:
            return
        self.stop_browsing()
        name = self.store.disks[key].index["name"]
        if delete:
            text, ok = QInputDialog.getText(self, "Удалить диск без возможности восстановления",
                f"Будут удалены тема Telegram и все данные диска «{name}».\nДля подтверждения введи имя диска.")
            if ok and text == name:
                self.stop_browsing()
                self.run(self.store.delete_disk(key, self.report, expected_name=name), lambda _: self.disk_removed(key),
                         label="Удаление диска")
            elif ok:
                self.status.setText("Имя не совпадает. Диск сохранён.")
        else:
            text, ok = QInputDialog.getText(self, "Переименовать диск", "Новое имя", text=name)
            if ok and text.strip() and text.strip() != name:
                self.run(self.store.rename_disk(key, text.strip(), self.report), self.after_edit,
                         label="Переименование диска")

    def disk_removed(self, key):
        self.history = []
        self.position = -1
        self.clear_clipboard()
        for i in reversed(range(self.tabs.count())):
            if (self.tabs.tabData(i) or (None, None))[0] == key:
                self.tabs.setTabData(i, (None, None))
                self.tabs.setTabText(i, "Мои диски")
                self.tabs.setTabToolTip(i, "")
        self.navigate(None, None)

    def recovery_notice(self):
        if self.disk and self.disk.needs_reload:
            self.status.setText("Проверь сохранение изменений. Обнови диск (F5).")
            return
        if self.disk and self.disk.deleting:
            self.status.setText("Удаление не завершено. Повтори удаление или восстанови диск в настройках.")
            return
        if self.disk and self.disk.pending:
            self.status.setText("Есть незавершённая загрузка. Открой настройки для восстановления.")
        if self.disk and self.disk.recovered:
            self.status.setText("Открыта резервная версия. Подтверди восстановление в настройках.")

    def restore_index(self):
        if not self.active() or self.busy:
            return
        prompt = ("Отменить незавершённое удаление диска?" if self.disk.deleting
                  else "Сделать резервную версию индекса текущей?")
        if QMessageBox.question(self.settings, "Восстановление", prompt,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            self.settings.accept()
            self.enqueue(self.store.restore(self.disk, self.report), label="Восстановление индекса")

    def discard_upload(self):
        if not self.active() or self.busy:
            return
        if QMessageBox.question(self.settings, "Отбросить журнал",
                "Удалить локальный журнал? Несохранённые файлы придётся отправить заново.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            try:
                self.store.discard_pending(self.disk)
            except OSError as error:
                QMessageBox.warning(self.settings, "TDrive", str(error))
                return
            self.settings.accept()
            self.status.setText("Журнал удалён")

    def recover_upload(self):
        if self.active() and not self.busy:
            self.settings.accept()
            self.enqueue(self.store.recover_pending(self.disk, self.report), label="Восстановление загрузки")
