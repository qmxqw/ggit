"""file 模式的界面：左侧文件树（以项目根目录为起点），右侧查看、编辑文本 / 代码（可同时打开多个）。"""
from __future__ import annotations

import os
import stat
import time
from collections.abc import Callable

from PySide6.QtCore import (
    QDir,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    QSortFilterProxyModel,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QColor, QGuiApplication, QKeyEvent, QKeySequence, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFileSystemModel,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from . import theme
from .fileutil import FileContent, after_save, encode_text, save_file
from .ui_common import tool_button
from .ui_diff import MAX_ROWS, Blk, CodeView, text_cells
from .ui_docs import DocView


def _fmt_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    if n < 1024 * 1024 * 1024:
        return f"{n / 1024 / 1024:.1f} MB"
    return f"{n / 1024 / 1024 / 1024:.1f} GB"


# ---------------------------------------------------------------- 文本 / 代码编辑
class EditorView(CodeView):
    """可以编辑的代码视图：行号按当前行实时算，撤销记录只包含用户自己的修改。"""
    TAB = 4

    def __init__(self, parent: QWidget | None = None) -> None:
        self._cells_stale = False
        self._tab_char = False
        super().__init__(1, None, parent)
        self.document().contentsChange.connect(self._on_edited)

    def _on_edited(self, *_: int) -> None:
        self._cells_stale = True

    def load(self, blocks: list[Blk], editable: bool) -> None:
        doc = self.document()
        doc.setUndoRedoEnabled(False)       # 填充内容不能被撤销掉
        self.setReadOnly(not editable)
        self.set_blocks(blocks)
        doc.setUndoRedoEnabled(editable)
        doc.setModified(False)
        self._cells_stale = False
        self._tab_char = any(b.text.startswith("\t") for b in blocks)

    def lines(self) -> list[str]:
        # toPlainText 会把不间断空格换成普通空格，toRawText 原样返回（段落之间是 U+2029）
        return self.document().toRawText().split("\u2029")

    def long_rows(self) -> set[int]:
        if self.wrap and self._cells_stale:
            self._cells = [text_cells(t) for t in self.lines()]
            self._cells_stale = False
        return super().long_rows()

    def gutter_row(self, row: int) -> tuple[tuple, bool] | None:
        return super().gutter_row(row) if self.isReadOnly() else ((str(row + 1),), False)

    def _update_margin(self, *args: object) -> None:
        if not self.isReadOnly():
            self._digits = max(3, len(str(self.blockCount())))
        super()._update_margin(*args)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if not self.isReadOnly():
            cur = self.textCursor()
            if event.matches(QKeySequence.StandardKey.InsertLineSeparator):
                cur.insertBlock()           # Shift+Enter 默认插入 U+2028，写进文件就是个怪字符
                self.setTextCursor(cur)
                return
            if event.key() == Qt.Key.Key_Tab and not event.modifiers() and not self._tab_char:
                start = self.document().findBlock(cur.selectionStart())
                col = cur.selectionStart() - start.position()
                cur.insertText(" " * (self.TAB - col % self.TAB))
                self.setTextCursor(cur)
                return
        super().keyPressEvent(event)


class FileDocument(DocView):
    """一个标签页里的文件：标题栏（路径、行数、大小、编码）+ 提示条 + 带行号的编辑器。

    没有未保存的修改时，磁盘上的文件变了就直接换成新内容；有修改时绝不动编辑器里的文字，
    只在提示条里说明，由用户决定“重新载入”还是“保留我的”。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._fc: FileContent | None = None         # 编辑器内容的起点：打开 / 上次保存时磁盘上的内容
        self._expected: bytes | None = None         # 保存时磁盘上应该是什么（None：应该不存在）
        self._disk: FileContent | None = None       # 有未保存的修改时，外部改成了什么
        self._discard = False
        self._loading = False
        self._msg = ""
        self._dirty = True
        self._keep = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        bar = QFrame()
        bar.setObjectName("fileBar")
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(8, 4, 8, 4)
        self.title = QLabel()
        self.title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.info = QLabel()
        self.info.setObjectName("fileInfo")
        bl.addWidget(self.title, 1)
        bl.addWidget(self.info)
        lay.addWidget(bar)

        self.notice = QFrame()
        self.notice.setObjectName("fileNotice")
        nl = QHBoxLayout(self.notice)
        nl.setContentsMargins(8, 4, 8, 4)
        self.notice_text = QLabel()
        self.notice_text.setObjectName("fileNoticeText")
        self.notice_text.setWordWrap(True)
        self.reload_btn = tool_button("重新载入", "放弃我的修改，显示磁盘上的内容")
        self.keep_btn = tool_button("保留我的", "继续编辑；保存时直接覆盖磁盘上的这次修改")
        self.reload_btn.clicked.connect(self.reloadRequested)
        self.keep_btn.clicked.connect(self._keep_mine)
        nl.addWidget(self.notice_text, 1)
        nl.addWidget(self.reload_btn)
        nl.addWidget(self.keep_btn)
        self.notice.setVisible(False)
        lay.addWidget(self.notice)

        self.stack = QStackedWidget()
        self.msg_label = QLabel()
        self.msg_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.msg_label.setWordWrap(True)
        self.msg_label.setObjectName("placeholder")
        self.view = EditorView()
        self.stack.addWidget(self.msg_label)    # 0
        self.stack.addWidget(self.view)         # 1
        lay.addWidget(self.stack, 1)
        self.view.document().modificationChanged.connect(self._on_modification)

    # ---- 与 DiffDocument 统一的接口 ----
    def set_title(self, text: str) -> None:
        self.title.setText(text)
        self.title.setToolTip(text)

    def set_message(self, text: str) -> None:
        if self.is_modified():                  # 读取出错也不能把没保存的修改盖掉
            self._notify(text)
            return
        self._fc = None
        self._msg = text
        self.info.setText("")
        self._render(False)

    def show_result(self, fc: FileContent, keep_scroll: bool = False) -> None:
        if self.is_modified() and not self._discard:
            self._merge_external(fc)
            return
        force, self._discard = self._discard, False
        old = self._fc
        self._set_modified(False)
        self._notify("")
        if fc.message or fc.is_binary:
            self.info.setText(_fmt_size(fc.size) if fc.size else "")
            self.info.setToolTip("")
            self._fc = None
            self._msg = fc.message or "二进制文件，不预览。"
            self._render(False)
            return
        if (not force and old is not None and fc.same_disk(old.raw) and fc.asked == old.asked
                and fc.write_protected == old.write_protected):
            self._expected = old.raw
            return                              # 就是现在显示的内容（比如刚保存完的刷新）：光标、撤销记录都不动
        self._fc = fc
        self._expected = fc.raw
        self._show_info()
        self._render(keep_scroll)

    @staticmethod
    def result_signature(fc: FileContent) -> object:
        return (fc.message, fc.is_binary, fc.size, fc.encoding, fc.asked, fc.write_protected, hash(fc.raw))

    def set_mode(self, mode: str) -> None:
        pass

    def apply_font_size(self, size: int) -> None:
        self.view.apply_ui_size(size)           # 只换字体，不重新填内容：可能有没保存的修改
        self.view.settle()

    def set_wrap(self, on: bool) -> None:
        self.view.set_wrap(on)

    def goto_change(self, forward: bool = True) -> None:
        pass

    # ---- 编辑 / 保存 ----
    def is_modified(self) -> bool:
        return self._fc is not None and self.view.document().isModified()

    def discard_edits(self) -> None:
        self._discard = True

    def save(self, force: bool = False) -> None:
        fc = self._fc
        if fc is None or not self.is_modified():
            return
        lines = self.view.lines()
        data = encode_text(lines, fc)
        save_file(fc.path, data, self._expected, force=force)
        self._saved_as(lines, data)

    def _saved_as(self, lines: list[str], data: bytes) -> None:
        """磁盘上的内容现在和编辑器里的一样了。"""
        assert self._fc is not None
        self._fc = after_save(self._fc, lines, data)
        self._expected = data
        self._notify("")
        self._show_info()
        self._set_modified(False)

    def _merge_external(self, fc: FileContent) -> None:
        """有没保存的修改时，自动刷新读到了磁盘上的内容。"""
        assert self._fc is not None
        if fc.missing:
            self._expected = None
            self._notify("磁盘上的这个文件已被删除。你的修改还在，保存会重新创建它。")
        elif fc.message and not fc.is_binary:
            self._notify(fc.message)
        elif fc.same_disk(self._fc.raw):        # 没变，或者又变回去了
            self._expected = self._fc.raw
            self._notify("")
        elif self._expected is not None and fc.same_disk(self._expected):
            self._notify("")                    # 已经选过“保留我的”
        else:
            lines = self.view.lines()
            data = encode_text(lines, self._fc)
            if fc.same_disk(data):              # 外部改成了和我一样的内容
                self._saved_as(lines, data)
                return
            self._disk = fc
            self._notify("这个文件被别的程序修改过，和你未保存的修改冲突。", choose=True)

    def _keep_mine(self) -> None:
        if self._disk is not None:
            self._expected = self._disk.raw
        self._notify("")

    def _notify(self, text: str, choose: bool = False) -> None:
        if not choose:
            self._disk = None
        self.notice_text.setText(text)
        self.reload_btn.setVisible(choose)
        self.keep_btn.setVisible(choose)
        self.notice.setVisible(bool(text))

    def _on_modification(self, on: bool) -> None:
        if not self._loading:
            self.modifiedChanged.emit(on)

    def _set_modified(self, on: bool) -> None:
        self.view.document().setModified(on)

    # ---- 内部 ----
    def _readonly_reason(self) -> str:
        fc = self._fc
        if fc is None:
            return ""
        if not fc.readonly and len(fc.editor_lines) > MAX_ROWS:
            return f"超过 {MAX_ROWS} 行"
        return fc.readonly or ("文件有只读属性" if fc.write_protected else "")

    def _show_info(self, reason: str = "") -> None:
        fc = self._fc
        if fc is None:
            return
        parts = [f"{len(fc.lines)} 行", _fmt_size(fc.size), fc.encoding]
        if not fc.truncated and len(fc.editor_lines) > MAX_ROWS:
            parts.append(f"只显示前 {MAX_ROWS} 行")
        reason = reason or self._readonly_reason()
        if reason:
            parts.append(f"只读：{reason}")
        self.info.setText(" · ".join(p for p in parts if p))
        self.info.setToolTip("保存后没法保证其余内容原样不变，所以不能编辑。\n编码识别错了的话，"
                             "可以在“查看 → 文件编码”里指定。" if fc.readonly and not fc.truncated else "")

    def _render(self, keep_scroll: bool) -> None:
        if not self.isVisible():                # 没显示出来的标签页先不渲染，切过去时再画
            self._dirty = True
            self._keep = keep_scroll
            return
        self._dirty = False
        if self._fc is None:
            self.msg_label.setText(self._msg)
            self.stack.setCurrentIndex(0)
            return
        bar = self.view.verticalScrollBar()
        saved = bar.value() if keep_scroll else 0
        cur = self.view.textCursor()
        caret = (cur.blockNumber(), cur.positionInBlock()) if keep_scroll else (0, 0)
        lines = self._fc.editor_lines
        blocks = [Blk(t, None, None, (str(i + 1),), False) for i, t in enumerate(lines[:MAX_ROWS])]
        if len(lines) > MAX_ROWS:
            blocks.append(Blk(f"… 已省略后面 {len(lines) - MAX_ROWS} 行", None, None, ("",), False))
        editable = not self._readonly_reason()
        self._loading = True
        self.view.load(blocks, editable)
        if editable and self.view.lines() != lines:     # 有编辑器会改掉的控制字符：保存会丢，只能看
            self.view.setReadOnly(True)
            self._show_info("含有特殊控制字符")
        self._loading = False
        block = self.view.document().findBlockByNumber(caret[0])
        if block.isValid():
            cur = self.view.textCursor()
            cur.setPosition(block.position() + min(caret[1], block.length() - 1))
            self.view.setTextCursor(cur)
        self.stack.setCurrentIndex(1)
        self.view.settle()
        if keep_scroll:
            QTimer.singleShot(0, lambda: bar.setValue(saved))

    def showEvent(self, event):
        super().showEvent(event)
        if self._dirty:
            self._render(self._keep)


# ---------------------------------------------------------------- 文件树
class _HideGitFilter(QSortFilterProxyModel):
    """文件树里不显示 .git 目录（其它以点开头的文件，比如 .gitignore，照常显示）。"""

    def __init__(self, fs: QFileSystemModel, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._fs = fs
        self.setSourceModel(fs)

    def filterAcceptsRow(self, row: int, parent: QModelIndex | QPersistentModelIndex) -> bool:
        return self._fs.fileName(self._fs.index(row, 0, parent)) != ".git"


class _FileInfoDelegate(QStyledItemDelegate):
    """文件名右边的空位里靠右显示“尺寸 YY-MM-DD HH:MM”，文件夹只显示时间。

    文件名优先：放不下时从左边省略（先省尺寸，再省日期），连时间都放不下就不显示。
    """
    GAP = 14            # 和文件名至少隔开这么多
    RIGHT = 8

    def __init__(self, path_of: Callable[[QModelIndex | QPersistentModelIndex], str], parent: QObject) -> None:
        super().__init__(parent)
        self._path_of = path_of
        # 不用 QFileSystemModel 里的尺寸和时间：文件被原地改写时它不会更新
        self._cache: dict[str, str] = {}

    def clear(self) -> None:
        self._cache.clear()

    def info(self, path: str) -> str:
        text = self._cache.get(path)
        if text is None:
            try:
                st = os.stat(path)
                when = time.strftime("%y-%m-%d %H:%M", time.localtime(st.st_mtime))
                text = when if stat.S_ISDIR(st.st_mode) else f"{_fmt_size(st.st_size)}  {when}"
            except (OSError, ValueError, OverflowError):
                text = ""
            self._cache[path] = text
        return text

    def fitted(self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> str:
        """这一行实际显示的文字（按剩余宽度省略过）。"""
        text = self.info(self._path_of(index))
        if not text:
            return ""
        fm = option.fontMetrics
        room = option.rect.width() - self.sizeHint(option, index).width() - self.GAP - self.RIGHT
        if room < fm.horizontalAdvance("…" + text[-5:]):
            return ""
        return fm.elidedText(text, Qt.TextElideMode.ElideLeft, room)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem,
              index: QModelIndex | QPersistentModelIndex) -> None:
        super().paint(painter, option, index)
        text = self.fitted(option, index)
        if not text:
            return
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        painter.save()
        painter.setFont(option.font)
        painter.setPen(QColor(theme.TEXT if selected else theme.TEXT_FAINT))
        painter.drawText(option.rect.adjusted(0, 0, -self.RIGHT, 0),
                         Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, text)
        painter.restore()


class FileTreePanel(QWidget):
    fileActivated = Signal(str)         # 点击 / 回车选中了一个文件：它的绝对路径
    workModeToggleRequested = Signal()  # 点了“版本管理”：切回 git 模式

    def __init__(self, root: str, parent=None):
        super().__init__(parent)
        self.root = os.path.normpath(root)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        hdr = QFrame()
        hdr.setObjectName("fileTreeHeader")
        hl = QHBoxLayout(hdr)
        hl.setContentsMargins(10, 6, 10, 6)      # 和 git 模式的状态行一致，切换按钮位置不跳
        title = QLabel("文件查看")
        f = title.font()
        f.setBold(True)
        title.setFont(f)
        title.setObjectName("sectionTitle")
        title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        title.setToolTip(self.root)
        hl.addWidget(title, 1)
        self.mode_btn = tool_button("⇄ 版本管理", "切换到 git 模式：提交图 + diff (Alt+F)")
        self.mode_btn.clicked.connect(self.workModeToggleRequested)
        keep = self.mode_btn.sizePolicy()
        keep.setRetainSizeWhenHidden(True)      # 普通目录不显示这个按钮，标题栏高度不变
        self.mode_btn.setSizePolicy(keep)
        hl.addWidget(self.mode_btn)
        lay.addWidget(hdr)

        self.fs = QFileSystemModel(self)
        self.fs.setReadOnly(True)
        self.fs.setFilter(QDir.Filter.AllEntries | QDir.Filter.NoDotAndDotDot | QDir.Filter.Hidden)
        self.fs.setRootPath(self.root)
        self.proxy = _HideGitFilter(self.fs, self)

        self.tree = QTreeView()
        self.tree.setModel(self.proxy)
        self.tree.setRootIndex(self.proxy.mapFromSource(self.fs.index(self.root)))
        for col in (1, 2, 3):                   # 只留“名称”列
            self.tree.hideColumn(col)
        self.tree.setHeaderHidden(True)
        self.tree.setFrameShape(QFrame.Shape.NoFrame)
        self.tree.setUniformRowHeights(True)
        self.tree.setAnimated(False)
        self.tree.setExpandsOnDoubleClick(False)
        self.tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.file_info = _FileInfoDelegate(self._path_of, self)
        self.tree.setItemDelegateForColumn(0, self.file_info)
        lay.addWidget(self.tree, 1)

        self.fs.directoryLoaded.connect(self.refresh_info)      # 目录里增删、替换了文件
        self.tree.clicked.connect(self._on_clicked)
        self.tree.activated.connect(self._on_activated)
        self.tree.customContextMenuRequested.connect(self._menu)

    def refresh_info(self, *_: object) -> None:
        """重新读取显示着的文件的尺寸和修改时间。"""
        self.file_info.clear()
        self.tree.viewport().update()

    def _path_of(self, idx) -> str:
        return os.path.normpath(self.fs.filePath(self.proxy.mapToSource(idx)))

    def _is_dir(self, idx) -> bool:
        return self.fs.isDir(self.proxy.mapToSource(idx))

    def _on_clicked(self, idx):
        if self._is_dir(idx):                   # 点目录：展开 / 收起
            self.tree.setExpanded(idx, not self.tree.isExpanded(idx))
        else:                                   # 点文件：打开预览
            self.fileActivated.emit(self._path_of(idx))

    def _on_activated(self, idx):               # 回车 / 双击
        if not self._is_dir(idx):
            self.fileActivated.emit(self._path_of(idx))

    def _menu(self, pos):
        idx = self.tree.indexAt(pos)
        if not idx.isValid():
            return
        path = self._path_of(idx)
        menu = QMenu(self)
        a_open = menu.addAction("打开")
        a_open.setEnabled(not self._is_dir(idx))
        a_rel = menu.addAction("复制相对路径")
        a_abs = menu.addAction("复制完整路径")
        chosen = menu.exec(self.tree.viewport().mapToGlobal(pos))
        if chosen == a_open:
            self.fileActivated.emit(path)
        elif chosen == a_rel:
            QGuiApplication.clipboard().setText(os.path.relpath(path, self.root).replace("\\", "/"))
        elif chosen == a_abs:
            QGuiApplication.clipboard().setText(path)
