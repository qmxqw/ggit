"""快速选择对话框：输入关键字过滤，上下键选择，回车确认。
用于 Ctrl+P（切换项目）和 Ctrl+F（搜索文件、查看文件历史）。

  * 多个关键字用空格分开，不区分大小写，每个关键字都要出现
  * 最多列出 MAX_SHOWN 条；匹配更多时在下方提示总数，提醒再输入一些关键字
  * 继续往后输入时只在上一次的匹配结果里找，文件很多时也不卡
"""
from __future__ import annotations

from typing import Any

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QVBoxLayout,
    QWidget,
)

from . import theme

MAX_LISTED = 12         # 对话框里最多列出这么多个文件


def _buttons_box(parent: QWidget, title: str, text: str, options: list[tuple[str, str]]) -> str:
    """几个按钮选一个，返回选中的值；“取消”是默认按钮，返回空串。"""
    box = QMessageBox(QMessageBox.Icon.Warning, title, text, QMessageBox.StandardButton.NoButton, parent)
    values = {}
    for label, value in options:
        values[box.addButton(label, QMessageBox.ButtonRole.AcceptRole)] = value
    cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    box.exec()
    clicked = box.clickedButton()
    return next((v for b, v in values.items() if b is clicked), "")


def unsaved_box(parent: QWidget, title: str, names: list[str]) -> str:
    """有没保存的文件：返回 "save" / "discard" / ""（取消）。"""
    listed = "\n".join(f"  {n}" for n in names[:MAX_LISTED])
    if len(names) > MAX_LISTED:
        listed += f"\n  … 另外还有 {len(names) - MAX_LISTED} 个"
    return _buttons_box(parent, title, f"这 {len(names)} 个文件有未保存的修改：\n\n{listed}\n\n要保存吗？",
                        [("保存", "save"), ("不保存", "discard")])


def conflict_box(parent: QWidget, name: str, deleted: bool) -> str:
    """保存时发现磁盘上的文件变了：返回 "overwrite" / "reload" / ""（取消）。"""
    if deleted:
        return _buttons_box(parent, "文件已被删除", f"{name}\n\n磁盘上的这个文件已经被删除。要重新创建它吗？",
                            [("重新创建", "overwrite")])
    return _buttons_box(parent, "文件已被修改",
                        f"{name}\n\n这个文件打开之后又被别的程序修改过。\n\n"
                        "覆盖：用我的内容替换磁盘上的修改。\n重新载入：放弃我的修改，显示磁盘上的内容。",
                        [("覆盖", "overwrite"), ("重新载入", "reload")])


def error_box(parent: QWidget, title: str, text: str) -> None:
    QMessageBox.warning(parent, title, text)


class PickerDialog(QDialog):
    MAX_SHOWN = 300     # 只显示前这么多条匹配项

    def __init__(self, title: str, items: list[tuple[str, Any]], parent: QWidget | None = None,
                 placeholder: str = "输入关键字过滤（多个词用空格分开）…") -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(660, 440)
        self._items = items                                  # [(显示文字, 返回值)]
        self._lower = [display.lower() for display, _ in items]
        self._last_text: str | None = None
        self._matches: list[int] = []                        # 上一次过滤结果（items 里的下标）
        self.value: Any = None

        lay = QVBoxLayout(self)
        self.edit = QLineEdit()
        self.edit.setPlaceholderText(placeholder)
        lay.addWidget(self.edit)
        self.list = QListWidget()
        self.list.setFont(theme.with_icon_font(self.list.font()))     # 分支前面的云朵图标
        lay.addWidget(self.list, 1)
        self.hint = QLabel()
        self.hint.setObjectName("pickerHint")
        self.hint.setVisible(False)
        lay.addWidget(self.hint)

        self.edit.textChanged.connect(self._refilter)
        self.edit.installEventFilter(self)
        self.list.itemActivated.connect(self._accept_item)     # 双击 / 回车
        self._refilter("")
        self.edit.setFocus()

    @property
    def match_count(self) -> int:
        """当前关键字匹配的总条数（可能比列出来的多）。"""
        return len(self._matches)

    def eventFilter(self, obj: QObject, ev: QEvent) -> bool:
        if obj is self.edit and isinstance(ev, QKeyEvent) and ev.type() == QEvent.Type.KeyPress:
            key = ev.key()
            if key in (Qt.Key.Key_Down, Qt.Key.Key_Up):
                row = self.list.currentRow() + (1 if key == Qt.Key.Key_Down else -1)
                self.list.setCurrentRow(max(0, min(self.list.count() - 1, row)))
                return True
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                item = self.list.currentItem()
                if item is not None:
                    self._accept_item(item)
                return True
        return super().eventFilter(obj, ev)

    def _refilter(self, text: str) -> None:
        tokens = text.lower().split()
        # 在原来的文字后面接着输入：新的匹配一定在上一次的匹配里，只需在其中继续筛
        if self._last_text is not None and text.startswith(self._last_text):
            candidates = self._matches
        else:
            candidates = list(range(len(self._items)))
        self._matches = [i for i in candidates if all(t in self._lower[i] for t in tokens)]
        self._last_text = text

        self.list.clear()
        for i in self._matches[:self.MAX_SHOWN]:
            display, value = self._items[i]
            item = QListWidgetItem(display)
            item.setData(Qt.ItemDataRole.UserRole, value)
            self.list.addItem(item)
        if self.list.count():
            self.list.setCurrentRow(0)

        total = len(self._matches)
        if total > self.MAX_SHOWN:
            self.hint.setText(f"共 {total} 条匹配，只列出前 {self.MAX_SHOWN} 条；再输入一些关键字可以缩小范围。")
        elif total == 0 and self._items:
            self.hint.setText("没有匹配的结果。")
        self.hint.setVisible(total > self.MAX_SHOWN or (total == 0 and bool(self._items)))

    def _accept_item(self, item: QListWidgetItem) -> None:
        self.value = item.data(Qt.ItemDataRole.UserRole)
        self.accept()
