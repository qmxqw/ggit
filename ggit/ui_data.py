"""file 模式：用表格预览数据文件（SQLite / DuckDB / Parquet / CSV），SQLite 和 CSV 可以直接改。

  * 表格按块取数，只读看得到的那一段；数据库里的表平铺在标题栏上，点一下就切换
  * 修改先记在 EditLog 里（每个表一份，能撤销），按 Ctrl+S 才写进文件；写之前核对磁盘上的文件有没有变
  * 改过的单元格、新增的行、要删除的行用颜色标出来
"""
from __future__ import annotations

import csv
import io
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QGuiApplication, QKeyEvent, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemDelegate,
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QMenu,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QTableView,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import datafile, theme
from .async_runner import AsyncRunner
from .datafile import HEADER, Cell, Changes, DataFile, Key, Partial, Row, Table
from .fileutil import FileConflict
from .options import ViewOptions
from .ui_common import NoticeBar
from .ui_docs import DocView
from .ui_files import fmt_size

BLOCK = 512                     # 一次取这么多行
MAX_CACHED_CELLS = 400_000      # 最多缓存这么多个单元格
MAX_ROWS = 40_000_000           # Qt 的表格总高度有上限（像素数是 32 位整数）
MAX_COPY_ROWS = 50_000
MAX_EDIT_ROWS = 5_000           # 一次最多粘贴 / 清空 / 删除这么多行
MIN_COL, MAX_COL = 60, 420      # 自动列宽的范围
FLASH_MS = 4000

_RIGHT = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
_LEFT = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
_ONE_LINE = str.maketrans({"\n": "⏎", "\r": None, "\t": " "})

Range = tuple[int, int, int, int]       # 选中的一块：上、下、左、右（都包含）


class _Unset:
    """这个单元格没有改过。"""


UNSET = _Unset()


# ---------------------------------------------------------------- 没保存的修改
@dataclass
class _Step:
    """一步操作（撤销的单位）。"""
    cells: list[tuple[Key, int, Cell | _Unset, Cell | _Unset]] = field(default_factory=list)    # 行, 列, 旧, 新
    added: list[Key] = field(default_factory=list)
    toggled: set[Key] = field(default_factory=set)          # 删除 / 恢复的行


class EditLog:
    """一个表里还没保存的修改，加上撤销 / 重做。"""

    def __init__(self, table: Table) -> None:
        self.ch = Changes(table)
        self.done: list[_Step] = []
        self.undone: list[_Step] = []
        self._new = 0

    def new_key(self) -> Key:
        self._new += 1
        return f"new{self._new}"

    def step(self, cells: list[tuple[Row, int, Cell]], added: list[Key], toggled: set[Key]) -> _Step:
        """准备一步操作：改这些单元格（和原来一样就等于没改）、加这些行、删除 / 恢复这些行。"""
        out = []
        for row, col, value in cells:
            before = self.ch.before.setdefault(row.key, row.cells)
            old = self.ch.edits.get(row.key, {}).get(col, UNSET)
            out.append((row.key, col, old, UNSET if before[col] == value else value))
        self.undone.clear()
        return _Step(out, added, toggled)

    def apply(self, step: _Step, forward: bool) -> None:
        ch = self.ch
        if forward:
            ch.added += step.added
        elif step.added:
            del ch.added[-len(step.added):]
        for key, col, old, new in step.cells if forward else reversed(step.cells):
            value = new if forward else old
            row = ch.edits.setdefault(key, {})
            if isinstance(value, _Unset):
                row.pop(col, None)
            else:
                row[col] = value
        ch.removed ^= step.toggled
        (self.done if forward else self.undone).append(step)


class DataModel(QAbstractTableModel):
    """只保存取到的那几块行；画到还没取的行时调用 need(块号)，取到后由外面 put 进来。

    显示的是文件里的内容叠加 log 里没保存的修改；新增的行接在最后，要删除的行保存之前还留在原处。
    """

    def __init__(self, need: Callable[[int], None], edit: Callable[[int, int, str], bool]) -> None:
        super().__init__()
        self._need = need
        self._edit = edit
        self._faint = QColor(theme.TEXT_FAINT)
        self._changed = QColor(theme.MODIFIED)
        self._added = QColor(theme.ADDED)
        self._strike = QFont()
        self._strike.setStrikeOut(True)
        self._cache: OrderedDict[int, list[Row]] = OrderedDict()
        self.table = Table("")
        self.log = EditLog(self.table)

    def set_table(self, table: Table, log: EditLog) -> None:
        self.beginResetModel()
        self.table = table
        self.log = log
        self._cache.clear()
        self.endResetModel()

    def stored(self) -> int:
        """文件里已有的行数（不算新增的）。"""
        return min(self.table.total, MAX_ROWS)

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else self.stored() + len(self.log.ch.added)

    def columnCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.table.columns)

    # ---- 取数 ----
    def block(self, block: int) -> list[Row] | None:
        return self._cache.get(block)

    def put(self, block: int, rows: list[Row]) -> None:
        self._cache[block] = rows
        limit = max(4, MAX_CACHED_CELLS // (BLOCK * max(1, self.columnCount())))
        while len(self._cache) > limit:
            self._cache.popitem(last=False)
        self._touch(block * BLOCK, min(block * BLOCK + BLOCK, self.stored()) - 1)

    def _touch(self, first: int, last: int) -> None:
        if last >= first and self.columnCount():
            self.dataChanged.emit(self.index(first, 0), self.index(last, self.columnCount() - 1))

    def new_row(self, key: Key) -> Row:
        return Row(key, (self.table.blank,) * len(self.table.columns))

    def row(self, r: int) -> Row | None:
        """第 r 行在文件里的内容（不含修改）；还没取到是 None。"""
        if r >= self.stored():
            return self.new_row(self.log.ch.added[r - self.stored()])
        rows = self._cache.get(r // BLOCK)
        return rows[r % BLOCK] if rows is not None and r % BLOCK < len(rows) else None

    def current(self, row: Row) -> list[Cell]:
        """加上没保存的修改之后，这一行的内容。"""
        cells = list(row.cells)
        for c, v in self.log.ch.edits.get(row.key, {}).items():
            cells[c] = v
        return cells

    # ---- 修改 ----
    def apply(self, step: _Step, forward: bool = True) -> None:
        n = self.rowCount()
        k = len(step.added)
        if k and forward:
            self.beginInsertRows(QModelIndex(), n, n + k - 1)
        elif k:
            self.beginRemoveRows(QModelIndex(), n - k, n - 1)
        self.log.apply(step, forward)
        if k and forward:
            self.endInsertRows()
        elif k:
            self.endRemoveRows()
        self._touch(0, self.rowCount() - 1)
        self.headerDataChanged.emit(Qt.Orientation.Horizontal, 0, max(0, self.columnCount() - 1))

    def why_readonly(self, index: QModelIndex) -> str:
        """这个单元格不能改的原因；空字符串 = 能改。"""
        if self.table.readonly:
            return self.table.readonly
        if not self.table.columns[index.column()].editable:
            return "计算列"
        row = self.row(index.row())
        if row is None:
            return "还没加载完"
        if row.key in self.log.ch.removed:
            return "这一行要删除"
        return "内容太长或是二进制" if isinstance(row.cells[index.column()], Partial) else ""

    def flags(self, index):
        flags = super().flags(index)
        if index.isValid() and not self.why_readonly(index):
            flags |= Qt.ItemFlag.ItemIsEditable
        return flags

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole):
        # 打开编辑框又原样关上不算修改（NULL 不会变成空字符串）
        if role != Qt.ItemDataRole.EditRole or value == self.data(index, role):
            return False
        return self._edit(index.row(), index.column(), value)

    # ---- 显示 ----
    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        R = Qt.ItemDataRole
        if not index.isValid():
            return None
        r, c = index.row(), index.column()
        if role == R.TextAlignmentRole:
            return _RIGHT if self.table.columns[c].numeric else _LEFT
        if role not in (R.DisplayRole, R.EditRole, R.ForegroundRole, R.FontRole, R.ToolTipRole):
            return None
        row = self.row(r)
        if row is None:                         # 数行数之后文件变短了也会这样，下次刷新会更正
            if r // BLOCK not in self._cache:
                self._need(r // BLOCK)
            return None
        ch = self.log.ch
        if role == R.FontRole:
            return self._strike if row.key in ch.removed else None
        edited = ch.edits.get(row.key, {})
        value = edited.get(c, row.cells[c])
        if role == R.DisplayRole:
            if r < self.stored():
                self._cache.move_to_end(r // BLOCK)
            return "NULL" if value is None else value.translate(_ONE_LINE)
        if role == R.EditRole:
            return value or ""
        if role == R.ForegroundRole:
            if row.key in ch.removed:
                return self._faint
            if r >= self.stored() and value is not None:
                return self._added
            return self._changed if c in edited else self._faint if value is None else None
        return value if value and len(value) > 40 else None

    def column_name(self, col: int) -> str:
        return self.log.ch.edits.get(HEADER, {}).get(col) or self.table.columns[col].name

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        R = Qt.ItemDataRole
        if orientation == Qt.Orientation.Vertical:
            return str(section + 1) if role == R.DisplayRole else _RIGHT if role == R.TextAlignmentRole else None
        if not 0 <= section < len(self.table.columns):
            return None
        col = self.table.columns[section]
        if role == R.DisplayRole:
            return self.column_name(section)
        if role == R.ToolTipRole:
            return f"{col.name}\n{col.type}" if col.type else col.name
        if role == R.ForegroundRole:
            return self._changed if section in self.log.ch.edits.get(HEADER, {}) else None
        return (_RIGHT if col.numeric else _LEFT) if role == R.TextAlignmentRole else None


class DataGrid(QTableView):
    def __init__(self) -> None:
        super().__init__()
        T = QAbstractItemView.EditTrigger
        self.setObjectName("dataGrid")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setEditTriggers(T.DoubleClicked | T.EditKeyPressed | T.AnyKeyPressed)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setWordWrap(False)
        self.setCornerButtonEnabled(False)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.verticalHeader().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.horizontalHeader().setHighlightSections(False)
        self.verticalHeader().setHighlightSections(False)
        self.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        self.fit_rows()

    def finish(self) -> None:
        """正在输入的内容算输入完了。"""
        editor = self.indexWidget(self.currentIndex())
        if editor is not None:
            self.commitData(editor)
            self.closeEditor(editor, QAbstractItemDelegate.EndEditHint.NoHint)

    def ranges(self) -> list[Range]:
        # 只看选中的范围，不逐个列出单元格：全选几百万行时会卡死
        sel = self.selectionModel().selection()
        return [(r.top(), r.bottom(), r.left(), r.right()) for r in (sel.at(i) for i in range(sel.count()))]

    def fit_rows(self) -> None:
        h = QFontMetrics(self.font()).height() + 6
        self.verticalHeader().setMinimumSectionSize(h)
        self.verticalHeader().setDefaultSectionSize(h)

    def fit_columns(self, table: Table, rows: list[Row]) -> None:
        """按列名和前面的一些行估算列宽。"""
        fm = QFontMetrics(self.font())
        for i, col in enumerate(table.columns):
            longest = sorted({(r.cells[i] or "NULL")[:200] for r in rows[:200]}, key=len)[-4:]
            width = max(fm.horizontalAdvance(t.translate(_ONE_LINE)) for t in [col.name, *longest]) + 18
            self.setColumnWidth(i, max(MIN_COL, min(width, MAX_COL)))

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key, model = event.key(), self.model()
        if key in (Qt.Key.Key_Home, Qt.Key.Key_End) and not event.modifiers() and model.rowCount():
            # 大表里最常用的是到第一行 / 最后一行，而不是这一行的第一列
            row = 0 if key == Qt.Key.Key_Home else model.rowCount() - 1
            self.setCurrentIndex(model.index(row, max(0, self.currentIndex().column())))
            return
        super().keyPressEvent(event)


class TableTabs(QScrollArea):
    """数据库里的所有表，平铺成一个个小按钮，一行放不下就换行；表特别多时在里面滚动。"""
    picked = Signal(str)
    GAP = 4
    MAX_LINES = 5

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("tableTabs")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._box = QWidget()
        self._box.setObjectName("tableTabsBox")
        self.setWidget(self._box)
        self.buttons: dict[str, QToolButton] = {}
        self.current = ""

    def set_names(self, names: list[str], current: str) -> None:
        if list(self.buttons) != names:
            for b in self.buttons.values():
                b.hide()
                b.deleteLater()
            self.buttons = {n: self._button(n) for n in names}
        self.set_current(current)
        self.relayout()

    def _button(self, name: str) -> QToolButton:
        b = QToolButton(self._box)
        b.setObjectName("tableTab")
        b.setText(name)
        b.setCheckable(True)
        b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        b.clicked.connect(lambda: self._clicked(name))
        b.show()
        return b

    def _clicked(self, name: str) -> None:
        changed = name != self.current
        self.set_current(name)                  # 再点一次当前的表，也要保持选中
        if changed:
            self.picked.emit(name)

    def set_current(self, name: str) -> None:
        self.current = name
        for n, b in self.buttons.items():
            b.setChecked(n == name)
        if name in self.buttons:
            self.ensureWidgetVisible(self.buttons[name], 0, 0)

    def mark(self, modified: set[str]) -> None:
        """有没保存的修改的表，名字前面加圆点（和文档标签一样）。"""
        for n, b in self.buttons.items():
            b.setText(f"● {n}" if n in modified else n)
        self.relayout()

    def relayout(self) -> None:
        x = y = line = 0
        width = self.viewport().width()
        for b in self.buttons.values():
            size = b.sizeHint()
            if x and x + size.width() > width:
                x, y = 0, y + line + self.GAP
            b.setGeometry(x, y, min(size.width(), width), size.height())
            x, line = x + size.width() + self.GAP, size.height()
        self._box.resize(width, y + line)
        self.setFixedHeight(min(y + line, self.MAX_LINES * (line + self.GAP)))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.relayout()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.relayout()


class DataDocument(DocView):
    """一个标签页里的数据文件：标题栏（数据库是平铺的表名，其它是路径；右边是行列数）+ 提示条 + 表格。

    和 FileDocument 一样：没有未保存的修改时，磁盘上的文件变了就直接换成新内容；有修改时只提示，由用户决定。
    """

    def __init__(self, runner: AsyncRunner) -> None:
        super().__init__()
        self._runner = runner
        self._df: DataFile | None = None
        self._disk: DataFile | None = None      # 有没保存的修改时，外部改成了什么
        self._logs: dict[str, EditLog] = {}     # 每个表没保存的修改
        self._was_modified = False
        self._discard = False
        self._describe_task: int | None = None
        self._fetch_task: int | None = None
        self._copy_task: int | None = None
        self._wanted: int | None = None         # 最近一次画到、还没取的块；中途滚过去的不用取
        self._fitted: list[str] | None = None   # 已经按哪些列名排过列宽
        self._info = ""
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        bar = QFrame()
        bar.setObjectName("fileBar")
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(8, 4, 8, 4)
        self.tabs = TableTabs()
        self.tabs.setVisible(False)
        self.tabs.picked.connect(self.switch_table)
        self.title = QLabel()
        self.title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.info = QLabel()
        self.info.setObjectName("fileInfo")
        bl.addWidget(self.tabs, 1)
        bl.addWidget(self.title, 1)
        bl.addWidget(self.info)
        lay.addWidget(bar)
        self._flash_timer = QTimer(self)
        self._flash_timer.setSingleShot(True)
        self._flash_timer.setInterval(FLASH_MS)
        self._flash_timer.timeout.connect(lambda: self.info.setText(self._info))

        self.notice = NoticeBar()
        self.notice.reload_btn.clicked.connect(self.reloadRequested)
        self.notice.keep_btn.clicked.connect(self._keep_mine)
        lay.addWidget(self.notice)

        self.stack = QStackedWidget()
        self.msg_label = QLabel()
        self.msg_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.msg_label.setWordWrap(True)
        self.msg_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.msg_label.setObjectName("placeholder")
        self.model = DataModel(self._need, self._edit_cell)
        self.grid = DataGrid()
        self.grid.setModel(self.model)
        self.grid.installEventFilter(self)
        self.grid.customContextMenuRequested.connect(lambda p: self._menu(self.grid.viewport().mapToGlobal(p)))
        self.grid.verticalHeader().customContextMenuRequested.connect(
            lambda p: self._menu(self.grid.verticalHeader().mapToGlobal(p)))
        self.grid.horizontalHeader().sectionDoubleClicked.connect(self._ask_column_name)
        self.grid.doubleClicked.connect(self._explain_readonly)
        self.stack.addWidget(self.msg_label)    # 0
        self.stack.addWidget(self.grid)         # 1
        lay.addWidget(self.stack, 1)

    # ---- DocView 接口 ----
    def set_title(self, text: str) -> None:
        self.title.setText(text)
        self.title.setToolTip(text)

    def set_message(self, text: str) -> None:
        if self.is_modified():                  # 读取出错也不能把没保存的修改盖掉
            self.notice.say(text)
        else:
            self._show_message(text)

    def _show_message(self, text: str) -> None:
        self.dispose()
        self.msg_label.setText(text)
        self._set_info("")
        self.stack.setCurrentIndex(0)

    def show_result(self, df: DataFile, keep_scroll: bool = False) -> None:
        self.finish_editing()
        discard, self._discard = self._discard, False
        if discard:
            self._logs.clear()
            self._changed()
        if self.is_modified():
            self._merge_external(df)
            return
        self.notice.say("")
        shown = self._df if self.stack.currentIndex() == 1 else None
        if shown is not None and shown.key == df.key and not df.message and not discard:
            return                              # 就是现在显示的内容（比如刚保存完的刷新）
        named = bool(df.tables and df.tables[0])
        self.tabs.setVisible(named)             # 文档标签上已经有文件名了，表名旁边不再重复
        self.title.setVisible(not named)
        if df.message or not df.tables:
            self._df = None
            self._show_message(df.message or "数据库里没有表。")
            return
        old = self.tabs.current
        name = old if old in df.tables else df.tables[0]
        self.tabs.set_names(df.tables if named else [], name)
        self._show_table(df, name, keep=keep_scroll and shown is not None and name == old)

    @staticmethod
    def result_signature(df: DataFile) -> object:
        return (df.key, df.message)

    def apply_font_size(self, size: int) -> None:
        self.tabs.relayout()
        self.grid.fit_rows()
        self._fitted = None
        self._fit_columns()

    def set_wrap(self, on: bool) -> None:
        pass

    def dispose(self) -> None:
        for task in (self._describe_task, self._fetch_task, self._copy_task):
            self._runner.cancel(task)
        self._describe_task = self._fetch_task = self._copy_task = self._wanted = None

    # ---- 取数 ----
    def switch_table(self, name: str) -> None:
        """换一个表看；没保存的修改各自留在原来的表里。"""
        self.finish_editing()
        self.tabs.set_current(name)
        if self._df is not None:
            self._show_table(self._df, name, keep=False)

    def _show_table(self, df: DataFile, name: str, keep: bool) -> None:
        if not keep:
            self._show_message("加载中…")
        self.dispose()
        self._describe_task = self._runner.submit(
            lambda: df.describe(name), lambda t: self._on_described(df, t, keep), self._on_error)

    def _on_described(self, df: DataFile, table: Table, keep: bool) -> None:
        self._describe_task = None
        self.finish_editing()
        if df is not self._df and self.is_modified():       # 等待期间开始修改了
            self._merge_external(df)
            return
        self._apply(df, table, keep)

    def _apply(self, df: DataFile, table: Table, keep: bool) -> None:
        # 等待期间旧内容还能滚动，可能又开始取数了：换表之后那些结果不能再放进来
        self.dispose()
        if df is not self._df:
            self._logs.clear()                  # 都是空的（或刚保存完），但撤销记录对不上新内容了
        self._df = df
        if not table.columns:
            self._show_message("空文件。")
            return
        bars = (self.grid.verticalScrollBar(), self.grid.horizontalScrollBar())
        saved = [b.value() for b in bars]
        current = self.grid.currentIndex()
        cell = (current.row(), current.column())
        names = [c.name for c in table.columns]
        self.model.set_table(table, self._logs.setdefault(table.name, EditLog(table)))
        if names != self._fitted:
            self._fitted = None
        parts = [f"{table.total:,} 行", f"{len(names)} 列", fmt_size(df.size), df.kind]
        if self.model.stored() < table.total:
            parts.append(f"只显示前 {MAX_ROWS:,} 行")
        parts += [t for t in (df.note, f"只读：{table.readonly}" if table.readonly else "") if t]
        self._set_info(" · ".join(parts))
        self.stack.setCurrentIndex(1)
        if keep:
            index = self.model.index(*cell)
            if index.isValid():
                self.grid.setCurrentIndex(index)
            self.grid.updateGeometries()        # 滚动条的范围要先按新的行数更新
            for b, v in zip(bars, saved, strict=True):
                b.setValue(v)
        else:
            self.grid.scrollToTop()
            self.grid.horizontalScrollBar().setValue(0)
        if table.total and self._fitted is None:
            self._need(0)                       # 列宽按开头的行算

    def _need(self, block: int) -> None:
        self._wanted = block
        if self._fetch_task is None:
            self._fetch()

    def _fetch(self) -> None:
        block, self._wanted = self._wanted, None
        df, table = self._df, self.model.table
        if block is None or df is None or self.model.block(block) is not None:
            return
        self._fetch_task = self._runner.submit(
            lambda: df.fetch(table, block * BLOCK, BLOCK), lambda rows: self._on_rows(block, rows),
            lambda e: self._on_fetch_error(block, e))

    def _on_rows(self, block: int, rows: list[Row]) -> None:
        self._fetch_task = None
        self.model.put(block, rows)             # 会触发重画，还缺的块会再要一次
        if self._fitted is None:
            self._fit_columns()
        if self._wanted is not None and self._fetch_task is None:
            self._fetch()

    def _on_fetch_error(self, block: int, err: BaseException) -> None:
        self._fetch_task = None
        self.model.put(block, [])               # 不要一重画就再试一次
        self._on_error(err)

    def _fit_columns(self) -> None:
        table = self.model.table
        if table.columns:
            self._fitted = [c.name for c in table.columns]
            self.grid.fit_columns(table, self.model.block(0) or [])

    def _on_error(self, err: BaseException) -> None:
        self.set_message(f"出错了：{err}")

    def _set_info(self, text: str) -> None:
        self._flash_timer.stop()
        self._info = text
        self.info.setText(text)

    def _flash(self, text: str) -> None:
        """在标题栏右边显示一会儿。"""
        self.info.setText(text)
        self._flash_timer.start()

    # ---- 编辑 ----
    def is_modified(self) -> bool:
        return any(not log.ch.empty for log in self._logs.values())

    def finish_editing(self) -> None:
        self.grid.finish()

    def discard_edits(self) -> None:
        self._discard = True

    def _changed(self) -> None:
        self.tabs.mark({n for n, log in self._logs.items() if not log.ch.empty})
        on = self.is_modified()
        if on != self._was_modified:
            self._was_modified = on
            self.modifiedChanged.emit(on)

    def _push(self, cells: list[tuple[Row, int, Cell]], added: Iterable[Key] = (), toggled: Iterable[Key] = ()) -> bool:
        if self._df is None or self.model.table.readonly:
            return False
        try:
            self._df.begin_edit()
        except FileConflict:
            self._flash("文件刚被别的程序修改过，已重新载入")
            self.reloadRequested.emit()
            return False
        except OSError as e:
            self._flash(f"不能编辑：{e}")
            return False
        self.model.apply(self.model.log.step(cells, list(added), set(toggled)))
        self._changed()
        return True

    def _edit_cell(self, r: int, c: int, value: str) -> bool:
        row = self.model.row(r)
        return row is not None and self._push([(row, c, value)])

    def undo(self, redo: bool = False) -> None:
        log = self.model.log
        steps = log.undone if redo else log.done
        if steps:
            self.model.apply(steps.pop(), forward=redo)
            self._changed()

    def _load(self, wanted: Iterable[int]) -> dict[int, Row] | None:
        """这些行的内容，还没取到的现在就取。出错返回 None。"""
        out: dict[int, Row] = {}
        blocks: dict[int, list[Row]] = {}
        for r in wanted:
            row = self.model.row(r)
            if row is None and self._df is not None:
                n = r // BLOCK
                if n not in blocks:
                    try:
                        blocks[n] = self._df.fetch(self.model.table, n * BLOCK, BLOCK)
                    except Exception as e:              # 各种数据库的异常没有共同的基类
                        self._flash(f"读取失败：{e}")
                        return None
                row = blocks[n][r % BLOCK] if r % BLOCK < len(blocks[n]) else None
            if row is not None:
                out[r] = row
        return out

    def _selected_rows(self) -> dict[int, Row] | None:
        ranges = self.grid.ranges()
        if self.model.table.readonly:
            self._flash(f"只读：{self.model.table.readonly}")
            return None
        if sum(b - t + 1 for t, b, _, _ in ranges) > MAX_EDIT_ROWS:
            self._flash(f"一次最多修改 {MAX_EDIT_ROWS:,} 行")
            return None
        return self._load(sorted({r for t, b, _, _ in ranges for r in range(t, b + 1)}))

    def _fill(self, value: Cell) -> None:
        """选中的单元格都改成 value。"""
        rows = self._selected_rows()
        if rows:
            cells = {(r, c) for t, b, left, right in self.grid.ranges()
                     for r in range(t, b + 1) for c in range(left, right + 1)}
            self._set_cells([(rows[r], c, value) for r, c in sorted(cells) if r in rows])

    def _set_cells(self, cells: list[tuple[Row, int, Cell]], added: Iterable[Key] = ()) -> None:
        columns, removed = self.model.table.columns, self.model.log.ch.removed
        ok = [(row, c, v) for row, c, v in cells
              if columns[c].editable and row.key not in removed and not isinstance(row.cells[c], Partial)]
        added = list(added)
        if (ok or added) and self._push(ok, added) and len(ok) < len(cells):
            self._flash(f"有 {len(cells) - len(ok)} 个单元格不能修改，已跳过")

    def clear_cells(self) -> None:
        self._fill(self.model.table.blank)

    def paste(self) -> None:
        """从选中区域的左上角开始粘贴（Excel 复制出来的格式）；只有一个值时填满选中的单元格。"""
        text = QGuiApplication.clipboard().text()
        ranges = self.grid.ranges()
        if not text or not ranges:
            return
        body = text.replace("\r\n", "\n").removesuffix("\n")
        if "\t" not in body and "\n" not in body:
            self._fill(body)
            return
        data = [rec or [""] for rec in csv.reader(io.StringIO(body, newline=""), delimiter="\t")]
        if len(data) == 1 and len(data[0]) == 1:            # 一个带换行的单元格
            self._fill(data[0][0])
            return
        if self.model.table.readonly or len(data) > MAX_EDIT_ROWS:
            self._flash(f"只读：{self.model.table.readonly}" if self.model.table.readonly
                        else f"一次最多粘贴 {MAX_EDIT_ROWS:,} 行")
            return
        top, left = min(x[0] for x in ranges), min(x[2] for x in ranges)
        n, width = self.model.rowCount(), self.model.columnCount()
        rows = self._load(range(top, min(top + len(data), n)))
        if rows is None:
            return
        added = [self.model.log.new_key() for _ in range(top + len(data) - n)]      # 超出末尾的部分新增行
        rows.update({n + i: self.model.new_row(k) for i, k in enumerate(added)})
        self._set_cells([(rows[top + i], left + j, v) for i, rec in enumerate(data) if top + i in rows
                         for j, v in enumerate(rec) if left + j < width], added)

    def add_row(self) -> None:
        if self._push([], [self.model.log.new_key()]):
            index = self.model.index(self.model.rowCount() - 1, max(0, self.grid.currentIndex().column()))
            self.grid.setCurrentIndex(index)
            self.grid.scrollTo(index)

    def toggle_removed(self) -> None:
        """删除选中的行；已经全都标成删除了就恢复。"""
        rows = self._selected_rows()
        if rows:
            keys = {row.key for row in rows.values()}
            self._push([], toggled=keys - self.model.log.ch.removed or keys)

    def rename_column(self, col: int, name: str) -> None:
        """改 CSV 的表头。"""
        row = Row(HEADER, tuple(c.name for c in self.model.table.columns))
        self._push([(row, col, name)])

    def _ask_column_name(self, col: int) -> None:
        if self.model.table.header and not self.model.table.readonly:
            name, ok = QInputDialog.getText(self, "修改列名", "列名：", text=self.model.column_name(col))
            if ok and name:
                self.rename_column(col, name)

    def _explain_readonly(self, index: QModelIndex) -> None:
        why = self.model.why_readonly(index)
        if why:
            self._flash(f"不能编辑：{why}")

    # ---- 保存、外部修改 ----
    def save(self, force: bool = False) -> None:
        self.finish_editing()
        df = self._df
        if df is None or not self.is_modified():
            return
        QGuiApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            df.save([log.ch for log in self._logs.values() if not log.ch.empty], force)
            self._logs.clear()
            self.notice.say("")
            self._changed()
            self._reopen(df)
        finally:
            QGuiApplication.restoreOverrideCursor()

    def _reopen(self, old: DataFile) -> None:
        """保存之后马上换成磁盘上的新内容，表格留在原来的位置。"""
        df = datafile.open_data(old.path, old.encoding)
        if df.message:
            self._show_message(df.message)
            return
        try:
            table = df.describe(self.model.table.name)
            self._apply(df, table, keep=True)
            # 看得见的行现在就取好：不闪一下，也能马上接着改
            top = max(0, self.grid.rowAt(0))
            bottom = self.grid.rowAt(self.grid.viewport().height() - 1)
            last = self.model.stored() - 1 if bottom < 0 else min(bottom, self.model.stored() - 1)
            for block in range(top // BLOCK, last // BLOCK + 1):
                self.model.put(block, df.fetch(table, block * BLOCK, BLOCK))
        except Exception as e:                  # 已经存好了，只是没能重新显示
            self._on_error(e)

    def _merge_external(self, df: DataFile) -> None:
        """有没保存的修改时，自动刷新读到了磁盘上的内容。"""
        assert self._df is not None
        self._disk = None
        if self._df.matches(df):                # 没变，或者已经选过“保留我的”
            self.notice.say("")
        elif df.missing:
            self.notice.say("磁盘上的这个文件已被删除。你的修改还在，" +
                            ("保存会重新创建它。" if datafile.is_csv(df.path) else "但没法保存到数据库里了。"))
        elif df.message:
            self.notice.say(df.message)
        else:
            self._disk = df
            self.notice.say("这个文件被别的程序修改过，你还有没保存的修改。", choose=True)

    def _keep_mine(self) -> None:
        df, disk = self._df, self._disk
        self._disk = None
        self.notice.say("")
        if df is not None and disk is not None:
            df.accept(disk)
            if not datafile.is_csv(df.path):    # 数据库按行更新，别人改的那些行现在就能看到
                self._show_table(df, self.model.table.name, keep=True)

    # ---- 键盘、右键菜单 ----
    def eventFilter(self, obj, event) -> bool:
        if obj is self.grid and isinstance(event, QKeyEvent) and event.type() == event.Type.KeyPress:
            K = QKeySequence.StandardKey
            for key, fn in ((K.Copy, self.copy_selection), (K.Paste, self.paste), (K.Undo, self.undo),
                            (K.Redo, lambda: self.undo(redo=True)), (K.Delete, self.clear_cells)):
                if event.matches(key):
                    fn()
                    return True
        return super().eventFilter(obj, event)

    def _menu(self, pos: QPoint) -> None:
        self.finish_editing()
        ranges, table = self.grid.ranges(), self.model.table
        menu = QMenu(self)
        if ranges:
            menu.addAction("复制", self.copy_selection)
            menu.addAction("复制（含列名）", lambda: self.copy_selection(header=True))
        if not table.readonly:
            if ranges:
                menu.addAction("粘贴", self.paste)
                menu.addAction("设为 NULL" if table.blank is None else "清空", self.clear_cells)
                menu.addSeparator()
            menu.addAction("在末尾添加行", self.add_row)
            if ranges:
                menu.addAction("删除 / 恢复选中的行", self.toggle_removed)
            menu.addSeparator()
            menu.addAction("撤销", self.undo).setEnabled(bool(self.model.log.done))
            menu.addAction("重做", lambda: self.undo(redo=True)).setEnabled(bool(self.model.log.undone))
        if not menu.isEmpty():
            menu.exec(pos)

    # ---- 复制 ----
    def copy_selection(self, header: bool = False) -> None:
        """把选中的单元格复制成制表符分隔的文字，可以直接粘贴到 Excel。"""
        ranges, df, table = self.grid.ranges(), self._df, self.model.table
        if not ranges or df is None:
            return
        top, bottom = min(r[0] for r in ranges), max(r[1] for r in ranges)
        if bottom - top >= MAX_COPY_ROWS:
            self._flash(f"一次最多复制 {MAX_COPY_ROWS:,} 行")
            return
        stored = self.model.stored()
        self._runner.cancel(self._copy_task)
        self._copy_task = self._runner.submit(
            lambda: df.fetch(table, top, min(bottom + 1, stored) - top, full=True) if top < stored else [],
            lambda rows: self._on_copied(rows, top, bottom, ranges, header),
            lambda e: self._flash(f"复制失败：{e}"))

    def _on_copied(self, rows: list[Row], top: int, bottom: int, ranges: list[Range], header: bool) -> None:
        self._copy_task = None
        n = self.model.rowCount()
        new = [self.model.row(r) for r in range(max(top, self.model.stored()), min(bottom + 1, n))]
        cells = [self.model.current(row) for row in [*rows, *new] if row is not None]
        names = [self.model.column_name(c) for c in range(self.model.columnCount())] if header else None
        QGuiApplication.clipboard().setText(_to_tsv(cells, top, ranges, names))


def _to_tsv(rows: list[list[Cell]], top: int, ranges: list[Range], header: list[str] | None) -> str:
    cols = sorted({c for r in ranges for c in range(r[2], r[3] + 1)})
    if len(ranges) == 1 and len(rows) == 1 and len(cols) == 1 and header is None:
        return rows[0][cols[0]] or ""           # 单个单元格：原样，不加引号
    out = io.StringIO()
    writer = csv.writer(out, delimiter="\t", lineterminator="\n")
    if header is not None:
        writer.writerow([header[c] for c in cols])
    for n, row in enumerate(rows, top):
        hit = [r for r in ranges if r[0] <= n <= r[1]]
        if hit:
            writer.writerow([row[c] if any(r[2] <= c <= r[3] for r in hit) else "" for c in cols])
    return out.getvalue().removesuffix("\n")


def data_loader(path: str) -> Callable[[ViewOptions], Any]:
    """给 DocArea 用的读取函数：文件没变时沿用上次的结果，不重新扫描。"""
    last: DataFile | None = None

    def load(o: ViewOptions) -> Any:
        nonlocal last
        # 编码设置只对 CSV 有意义
        last = datafile.open_data(path, o.encoding if datafile.is_csv(path) else "auto", last)
        return last
    return load
