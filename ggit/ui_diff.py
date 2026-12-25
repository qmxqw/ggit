"""diff 显示，两种模式（Alt+D 切换）：

  unified：上下合并——只看改动处，红底 = 删除行，绿底 = 新增行
  split  ：左右对照——左边修改前、右边修改后，显示整个文件，两侧行对齐，短的一侧补灰色空行

两种模式都用加宽的垂直滚动条：条上用红 / 绿色块标出每一处改动的位置，点色块直接跳过去；
也可以用 F3 / F4（或标题栏的 ↑ ↓）逐处跳转。

自动换行（Alt+Z）：QPlainTextEdit 的滚动条按“显示行”计数，一行折成几行就占几格，所以改动位置要从
行号换算成显示行；Qt 又只在画到时才排版，换算前得先把会折行的那些行排好（CodeView.force_layout）。
左右对照时，折行少的一侧在行尾补空的显示行，两侧才能继续对齐。
"""
from __future__ import annotations

import re
import sys

from PySide6.QtCore import QMimeData, QPointF, QRect, Qt, QTimer
from PySide6.QtGui import QBrush, QFont, QFontDatabase, QPainter, QTextBlockFormat, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QScrollBar,
    QSizePolicy,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import theme
from .difftools import build_split, change_groups, trim_context
from .options import FONT_DEFAULT
from .ui_common import colored
from .ui_docs import DocView

MAX_ROWS = 30000            # 超过就截断，避免一次塞太多行卡住界面
MODE_UNIFIED = "unified"
MODE_SPLIT = "split"
RELAYOUT_MS = 30            # 宽度连续变化（拖动窗口 / 分隔条）时，停下来这么久才重新排版
LINE_SEP = "\u2028"         # 段内换行符：补在行尾，凑够显示行数

def code_font(ui_pt: int) -> QFont:
    """代码视图用的等宽字体：比界面字体大 1 号，最小 8 pt。"""
    pt = max(8, ui_pt + 1)
    if sys.platform == "win32":
        return QFont("Consolas", pt)
    font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
    font.setPointSize(pt)
    return font


def _n(x) -> str:
    return "" if x is None else str(x)


def text_cells(text: str) -> int:
    """一行文字最多占几个半角字符宽（宁多勿少）。"""
    return (len(text) + 3 * text.count("\t")) * (1 if text.isascii() else 2)


class Blk:
    """一行要显示的内容：文字、底色、前景色、行号栏的数字、是否改动行。"""
    __slots__ = ("text", "bg", "fg", "nums", "changed")

    def __init__(self, text, bg=None, fg=None, nums=(), changed=False):
        self.text, self.bg, self.fg, self.nums, self.changed = text, bg, fg, nums, changed


# ---------------------------------------------------------------- 滚动条与改动导航
class MarkerScrollBar(QScrollBar):
    """加宽的垂直滚动条：条上画红 / 绿色块标出改动位置；点色块跳到那一处，点空白处跳到对应位置。"""

    def __init__(self, parent=None):
        super().__init__(Qt.Orientation.Vertical, parent)
        self.setFixedWidth(18)
        self.setStyleSheet(theme.MARKER_SCROLLBAR_CSS)
        self._markers: list = []       # [(起始行, 结束行, 含删除, 含新增)]

    def set_markers(self, groups: list) -> None:
        self._markers = groups
        self.update()

    def _total(self) -> int:
        return max(1, self.maximum() + self.pageStep())

    def paintEvent(self, event):
        p = QPainter(self)
        w, h, total = self.width(), self.height(), self._total()
        p.fillRect(0, 0, w, h, theme.MARKER_BAR_BG)
        for s, e, has_del, has_add in self._markers:
            y0 = int(s / total * h)
            hh = max(4, int((e + 1) / total * h) - y0)
            x0, x1 = 3, w - 3
            if has_del and has_add:
                mid = (x0 + x1) // 2
                p.fillRect(x0, y0, mid - x0, hh, theme.DEL_MARK)
                p.fillRect(mid, y0, x1 - mid, hh, theme.ADD_MARK)
            else:
                p.fillRect(x0, y0, x1 - x0, hh, theme.DEL_MARK if has_del else theme.ADD_MARK)
        p.end()
        super().paintEvent(event)      # 滑块（半透明）画在色块上面

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.maximum() > 0:
            h, total = max(1, self.height()), self._total()
            y = event.position().y()
            top = self.value() / total * h
            if not (top <= y <= top + max(28.0, self.pageStep() / total * h)):    # 没点在滑块上：直接跳转
                row = None
                for s, e, _d, _a in self._markers:                                 # 点在色块附近：对准这一处改动
                    if int(s / total * h) - 4 <= y <= int((e + 1) / total * h) + 4:
                        row = s
                        break
                if row is None:
                    self.setValue(int(y / h * total - self.pageStep() / 2))
                else:
                    self.setValue(max(0, row - self.pageStep() // 3))
                event.accept()
                return
        super().mousePressEvent(event)


class ChangeNavigator:
    """“下一处 / 上一处改动”：在每段改动的起始行之间跳转（到头后回绕）。"""

    def __init__(self, bar: QScrollBar) -> None:
        self.bar = bar
        self.starts: list[int] = []
        self.cur: int | None = None
        self._busy = False
        bar.valueChanged.connect(self._on_scroll)

    def _on_scroll(self, _v):
        if not self._busy:
            self.cur = None            # 用户自己滚动过了，下次从当前位置重新找

    def go(self, forward: bool) -> None:
        if not self.starts:
            return
        if self.cur is None:
            center = self.bar.value() + self.bar.pageStep() // 2
            if forward:
                idx = next((i for i, s in enumerate(self.starts) if s > center), 0)
            else:
                idx = next((i for i in range(len(self.starts) - 1, -1, -1) if self.starts[i] < center),
                           len(self.starts) - 1)
        else:
            idx = (self.cur + (1 if forward else -1)) % len(self.starts)
        self.cur = idx
        self._busy = True
        self.bar.setValue(max(0, self.starts[idx] - self.bar.pageStep() // 3))
        self._busy = False


# ---------------------------------------------------------------- 代码视图
class _Relayout(QTimer):
    """等待中的重新排版：记住排版前最上面是哪一行，排完滚回那一行。"""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setSingleShot(True)
        self.setInterval(RELAYOUT_MS)
        self.row: int | None = None

    def mark(self, row: int) -> None:
        if self.row is None:            # 连续变化时只有第一次的位置是准的
            self.row = row
        self.start()

    def take(self, default: int) -> int:
        self.stop()
        row, self.row = self.row, None
        return default if row is None else row


class _Gutter(QWidget):
    def __init__(self, view):
        super().__init__(view)
        self._view = view

    def paintEvent(self, event):
        self._view.paint_gutter(event)


class CodeView(QPlainTextEdit):
    """只读代码视图：整行底色 + 左侧行号栏（1 列或 2 列）。

    relayout：左右对照时两侧共用一个，由 SplitView 统一排版；不传就自己管自己。
    """

    def __init__(self, cols: int, marker_bar: MarkerScrollBar | None = None, parent: QWidget | None = None,
                 relayout: _Relayout | None = None) -> None:
        super().__init__(parent)
        self.wrap = False
        self._cells: list[int] = []         # 每行最多占几个半角字符宽，用来挑出可能折行的行
        self._pads: dict[int, int] = {}     # 行 -> 行尾补了几个空的显示行
        self._own_relayout = relayout is None
        self._relayout = relayout or _Relayout(self)
        if self._own_relayout:
            self._relayout.timeout.connect(self.settle)
        self._cols = cols
        self._nums: list = []
        self._chg: list = []
        self._digits = 3
        if marker_bar is not None:                 # 用加宽、带改动色块的滚动条
            self.setVerticalScrollBar(marker_bar)
        self.setReadOnly(True)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self._gutter = _Gutter(self)
        self.blockCountChanged.connect(self._update_margin)
        self.updateRequest.connect(self._on_update_request)
        ui_pt = QApplication.font().pointSize()
        self.apply_ui_size(ui_pt if ui_pt > 0 else FONT_DEFAULT)

    def apply_ui_size(self, ui_pt: int) -> None:
        """界面字号变了：代码字体（等宽，比界面字体大 1 号）跟着变。"""
        if self.wrap:
            self._relayout.mark(self.top_row())
        self.setFont(code_font(ui_pt))
        self.setTabStopDistance(self.fontMetrics().horizontalAdvance(" ") * 4)
        self._update_margin()

    def set_blocks(self, blocks: list) -> None:
        self._nums = [b.nums for b in blocks]
        self._chg = [b.changed for b in blocks]
        mx = max([len(s) for n in self._nums for s in n] + [1])
        self._digits = max(3, mx)
        self._cells = [text_cells(b.text) for b in blocks]
        self._pads = {}
        self.setUpdatesEnabled(False)
        self.clear()
        cur = QTextCursor(self.document())
        cur.beginEditBlock()
        for i, b in enumerate(blocks):
            bf = QTextBlockFormat()
            cf = QTextCharFormat()
            if b.bg is not None:
                bf.setBackground(QBrush(b.bg))
            if b.fg is not None:
                cf.setForeground(QBrush(b.fg))
            if i == 0:
                cur.setBlockFormat(bf)
                cur.setBlockCharFormat(cf)
            else:
                cur.insertBlock(bf, cf)
            cur.insertText(b.text, cf)
        cur.endEditBlock()
        self.setUpdatesEnabled(True)
        self._update_margin()
        self.moveCursor(QTextCursor.MoveOperation.Start)
        self._relayout.row = 0              # 新内容从头显示；调用方接着调 settle()

    # ---- 自动换行 ----
    def set_wrap(self, on: bool) -> None:
        if on == self.wrap:
            return
        self._relayout.mark(self.top_row())
        self.wrap = on
        mode = QPlainTextEdit.LineWrapMode
        self.setLineWrapMode(mode.WidgetWidth if on else mode.NoWrap)
        if self._own_relayout:
            self.settle()

    def top_row(self) -> int:
        return max(0, self.firstVisibleBlock().blockNumber())

    def first_line(self, row: int) -> int:
        """第 row 行从第几个显示行开始（没有折行时两者相等）。"""
        return max(0, self.document().findBlockByNumber(row).firstLineNumber())

    def last_line(self, row: int) -> int:
        block = self.document().findBlockByNumber(row)
        return max(0, block.firstLineNumber() + block.lineCount() - 1)

    def settle(self) -> None:
        """排好版，滚回原来的那一行。没显示出来时宽度不准，等显示时再排。"""
        if self.wrap and not self.isVisible():
            return
        row = self._relayout.take(self.top_row())
        self.force_layout()
        self.verticalScrollBar().setValue(self.first_line(row))

    def long_rows(self) -> set[int]:
        """可能折行的行（宁多勿少），以及补过空行的行。"""
        rows = set(self._pads)
        if self.wrap:
            fm = self.fontMetrics()
            unit = max(fm.horizontalAdvance("9"), fm.horizontalAdvance("中") / 2, 1)
            limit = (self.viewport().width() - 2 * self.document().documentMargin()) / unit
            rows.update(i for i, c in enumerate(self._cells) if c > limit)
        return rows

    def force_layout(self) -> None:
        rows = self.long_rows()
        if not rows:
            return
        doc = self.document()
        layout = doc.documentLayout()
        layout.blockSignals(True)           # 每排一行都会重算滚动范围：攒到最后只算一次
        for i in rows:
            self.blockBoundingRect(doc.findBlockByNumber(i))
        layout.blockSignals(False)
        layout.documentSizeChanged.emit(layout.documentSize())

    def text_lines(self, row: int) -> int:
        """第 row 行的文字占几个显示行（不算补的空行）。"""
        return self.document().findBlockByNumber(row).lineCount() - self._pads.get(row, 0)

    def set_pads(self, pads: dict[int, int]) -> None:
        """让这些行的行尾各补几个空的显示行，其余行不补。"""
        changed = [(i, pads.get(i, 0) - self._pads.get(i, 0)) for i in pads.keys() | self._pads.keys()]
        changed = [(i, d) for i, d in changed if d]
        if not changed:
            return
        cur = QTextCursor(self.document())
        cur.beginEditBlock()
        for i, d in changed:
            block = self.document().findBlockByNumber(i)
            end = block.position() + block.length() - 1
            cur.setPosition(end)
            if d > 0:
                cur.insertText(LINE_SEP * d)
            else:
                cur.setPosition(end + d, QTextCursor.MoveMode.KeepAnchor)
                cur.removeSelectedText()
        cur.endEditBlock()
        self._pads = dict(pads) | {i: 0 for i, _ in changed if i not in pads}    # 去掉空行的也要重排一次
        self.force_layout()
        self._pads = dict(pads)

    def createMimeDataFromSelection(self) -> QMimeData:
        if not self._pads:
            return super().createMimeDataFromSelection()
        text = re.sub(LINE_SEP + "+(?=\u2029|$)", "", self.textCursor().selectedText())     # 补的空行不复制
        data = QMimeData()
        data.setText(text.replace("\u2029", "\n").replace(LINE_SEP, "\n"))
        return data

    def showEvent(self, event):
        super().showEvent(event)
        if self._own_relayout and self._relayout.row is not None:
            self.settle()

    # ---- 行号栏 ----
    def gutter_row(self, row: int) -> tuple[tuple, bool] | None:
        """第 row 行在行号栏里的 (各列数字, 是否改动行)。"""
        return (self._nums[row], self._chg[row]) if row < len(self._nums) else None

    def gutter_width(self) -> int:
        if not self._nums:
            return 0
        col_w = self.fontMetrics().horizontalAdvance("9") * self._digits
        return 8 + self._cols * col_w + (self._cols - 1) * 8 + 8

    def _update_margin(self, *_):
        self.setViewportMargins(self.gutter_width(), 0, 0, 0)
        self._place_gutter()

    def _place_gutter(self):
        cr = self.contentsRect()
        w = self.gutter_width()
        self._gutter.setGeometry(QRect(cr.left(), cr.top(), w, cr.height()))
        self._gutter.setVisible(w > 0)

    def _on_update_request(self, rect, dy):
        if dy:
            self._gutter.scroll(0, dy)
        else:
            self._gutter.update(0, rect.y(), self._gutter.width(), rect.height())
        if rect.contains(self.viewport().rect()):
            self._update_margin()

    def resizeEvent(self, event):
        if self.wrap and event.oldSize().width() != event.size().width():
            self._relayout.mark(self.top_row())
        super().resizeEvent(event)
        self._place_gutter()

    def paint_gutter(self, event):
        p = QPainter(self._gutter)
        p.fillRect(event.rect(), theme.GUTTER_BG)
        fm = self.fontMetrics()
        col_w = fm.horizontalAdvance("9") * self._digits
        block = self.firstVisibleBlock()
        n = block.blockNumber()
        top = round(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
        bottom = top + round(self.blockBoundingRect(block).height())
        while block.isValid() and top <= event.rect().bottom():
            row = self.gutter_row(n)
            if block.isVisible() and bottom >= event.rect().top() and row is not None:
                nums, changed = row
                p.setPen(theme.GUTTER_FG_CHANGED if changed else theme.GUTTER_FG)
                line_h = round(self.blockBoundingRect(block).height() / max(1, block.lineCount()))
                base = top + fm.ascent() + (line_h - fm.height()) // 2      # 折行时行号对着第一行
                for k, s in enumerate(nums):
                    if s:
                        right = 8 + col_w + k * (col_w + 8)
                        p.drawText(QPointF(right - fm.horizontalAdvance(s), base), s)
            block = block.next()
            top = bottom
            bottom = top + round(self.blockBoundingRect(block).height())
            n += 1
        p.end()


def place_changes(view: CodeView, bar: MarkerScrollBar, nav: ChangeNavigator, groups: list) -> None:
    """把每处改动的起止行换算成显示行，交给滚动条色块和逐处跳转。"""
    lines = [(view.first_line(s), view.last_line(e), d, a) for s, e, d, a in groups]
    bar.set_markers(lines)
    nav.starts = [g[0] for g in lines]
    nav.cur = None


class UnifiedView(CodeView):
    """上下合并模式。"""

    def __init__(self, parent=None):
        self.bar = MarkerScrollBar()
        self._groups: list = []
        super().__init__(2, self.bar, parent)
        self.nav = ChangeNavigator(self.bar)

    def set_lines(self, lines: list) -> None:
        extra = 0
        if len(lines) > MAX_ROWS:
            extra = len(lines) - MAX_ROWS
            lines = lines[:MAX_ROWS]
        blocks, flags = [], []
        for dl in lines:
            if dl.kind == "add":
                blocks.append(Blk("+ " + dl.text, theme.ADD_BG, None, ("", _n(dl.new_no)), True))
            elif dl.kind == "del":
                blocks.append(Blk("- " + dl.text, theme.DEL_BG, None, (_n(dl.old_no), ""), True))
            elif dl.kind in ("hunk", "note"):
                blocks.append(Blk(dl.text, theme.HUNK_BG, theme.HUNK_FG, ("", ""), False))
            else:
                blocks.append(Blk("  " + dl.text, None, None, (_n(dl.old_no), _n(dl.new_no)), False))
            flags.append((dl.kind == "del", dl.kind == "add"))
        if extra:
            blocks.append(Blk(f"… 已省略后面 {extra} 行（改动太多，只显示前 {MAX_ROWS} 行）",
                              None, theme.HUNK_FG, ("", ""), False))
            flags.append((False, False))
        self.set_blocks(blocks)
        self._groups = change_groups(flags)
        place_changes(self, self.bar, self.nav, self._groups)
        self.settle()

    def settle(self) -> None:
        super().settle()
        place_changes(self, self.bar, self.nav, self._groups)


class SplitView(QWidget):
    """左右对照模式：两个编辑器、一根共用的垂直滚动条，行号和滚动位置始终对齐。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        grid = QGridLayout(self)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(0)
        self._groups: list = []
        self._relayout = _Relayout(self)
        self._relayout.timeout.connect(self.settle)
        self.left = CodeView(1, relayout=self._relayout)
        self.right = CodeView(1, relayout=self._relayout)
        for v in (self.left, self.right):
            v.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.left.setObjectName("splitLeft")
        self.bar = MarkerScrollBar()
        self.nav = ChangeNavigator(self.bar)
        for text, col in (("修改前", 0), ("修改后", 1)):
            lab = QLabel(text)
            lab.setContentsMargins(10, 2, 0, 2)
            lab.setObjectName("splitCaption")
            grid.addWidget(lab, 0, col)
        grid.addWidget(self.left, 1, 0)
        grid.addWidget(self.right, 1, 1)
        grid.addWidget(self.bar, 0, 2, 2, 1)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)

        self._syncing = False
        lsb, rsb = self.left.verticalScrollBar(), self.right.verticalScrollBar()
        for sb in (lsb, rsb, self.bar):
            sb.valueChanged.connect(self._on_value)
        rsb.rangeChanged.connect(self._sync_range)

    def _on_value(self, v):
        if self._syncing:
            return
        self._syncing = True
        for sb in (self.left.verticalScrollBar(), self.right.verticalScrollBar(), self.bar):
            if sb.value() != v:
                sb.setValue(v)
        self._syncing = False

    def _sync_range(self, *_):
        rsb = self.right.verticalScrollBar()
        self.bar.setRange(rsb.minimum(), rsb.maximum())
        self.bar.setPageStep(rsb.pageStep())
        self.bar.update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_range()

    def showEvent(self, event):
        super().showEvent(event)
        if self._relayout.row is not None:
            self.settle()

    def set_wrap(self, on: bool) -> None:
        for v in (self.left, self.right):
            v.set_wrap(on)
        self.settle()

    def settle(self) -> None:
        """两侧一起排版：每一行折得少的一侧补空行，让两侧一样高；最后滚回原来的那一行。"""
        left, right = self.left, self.right
        if right.wrap and not self.isVisible():
            return
        row = self._relayout.take(right.top_row())
        self._syncing = True
        for v in (left, right):
            v.force_layout()
        lp, rp = {}, {}
        for i in left.long_rows() | right.long_rows():
            d = left.text_lines(i) - right.text_lines(i)
            if d < 0:
                lp[i] = -d
            elif d > 0:
                rp[i] = d
        left.set_pads(lp)
        right.set_pads(rp)
        self._sync_range()
        for sb in (left.verticalScrollBar(), right.verticalScrollBar(), self.bar):
            sb.setValue(right.first_line(row))
        self._syncing = False
        place_changes(right, self.bar, self.nav, self._groups)

    def set_rows(self, rows: list) -> None:
        extra = 0
        if len(rows) > MAX_ROWS:
            extra = len(rows) - MAX_ROWS
            rows = rows[:MAX_ROWS]
        lb, rb, flags = [], [], []
        for r in rows:
            a, b = r.left, r.right
            if a is not None and a.kind == "note":
                lb.append(Blk(a.text, theme.HUNK_BG, theme.HUNK_FG, ("",), False))
                rb.append(Blk(a.text, theme.HUNK_BG, theme.HUNK_FG, ("",), False))
                flags.append((False, False))
                continue
            if a is None:
                lb.append(Blk("", theme.FILL_BG, None, ("",), False))
            elif a.kind == "del":
                lb.append(Blk(a.text, theme.DEL_BG, None, (_n(a.old_no),), True))
            else:
                lb.append(Blk(a.text, None, None, (_n(a.old_no),), False))
            if b is None:
                rb.append(Blk("", theme.FILL_BG, None, ("",), False))
            elif b.kind == "add":
                rb.append(Blk(b.text, theme.ADD_BG, None, (_n(b.new_no),), True))
            else:
                rb.append(Blk(b.text, None, None, (_n(b.new_no),), False))
            flags.append((a is not None and a.kind == "del", b is not None and b.kind == "add"))
        if extra:
            msg = f"… 已省略后面 {extra} 行"
            lb.append(Blk(msg, None, theme.HUNK_FG, ("",), False))
            rb.append(Blk(msg, None, theme.HUNK_FG, ("",), False))
            flags.append((False, False))
        self.left.set_blocks(lb)
        self.right.set_blocks(rb)
        self._groups = change_groups(flags)
        place_changes(self.right, self.bar, self.nav, self._groups)
        self._sync_range()
        self.settle()


# ---------------------------------------------------------------- 一个“文档”（一个标签页里显示的内容）
class DiffDocument(DocView):

    def __init__(self, mode: str = MODE_UNIFIED, parent=None):
        super().__init__(parent)
        self.mode = mode
        self.fd = None
        self.msg = ""
        self._dirty = True
        self._keep = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        bar = QFrame()
        bar.setObjectName("diffBar")
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(8, 4, 6, 4)
        self.title = QLabel()
        self.title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.stats = QLabel()
        self.mode_btn = QToolButton()
        self.mode_btn.setToolTip("切换 diff 模式：上下合并 / 左右对照 (Alt+D)")
        self.prev_btn = QToolButton()
        self.prev_btn.setText("↑")
        self.prev_btn.setToolTip("上一处改动 (F3)")
        self.next_btn = QToolButton()
        self.next_btn.setText("↓")
        self.next_btn.setToolTip("下一处改动 (F4)")
        bl.addWidget(self.title, 1)
        for btn in (self.stats, self.mode_btn, self.prev_btn, self.next_btn):
            bl.addWidget(btn)
        lay.addWidget(bar)

        self.stack = QStackedWidget()
        self.msg_label = QLabel()
        self.msg_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.msg_label.setWordWrap(True)
        self.msg_label.setObjectName("placeholder")
        self.unified = UnifiedView()
        self.split = SplitView()
        self.stack.addWidget(self.msg_label)    # 0
        self.stack.addWidget(self.unified)      # 1
        self.stack.addWidget(self.split)        # 2
        lay.addWidget(self.stack, 1)

        self.mode_btn.clicked.connect(self.modeToggleRequested)
        self.prev_btn.clicked.connect(lambda: self.goto_change(False))
        self.next_btn.clicked.connect(lambda: self.goto_change(True))
        self._update_mode_button()

    # ---- 对外接口 ----
    def set_title(self, text: str) -> None:
        self.title.setText(text)
        self.title.setToolTip(text)

    def set_message(self, text: str) -> None:
        self.fd = None
        self.msg = text
        self.stats.setText("")
        self._render(False)

    def set_diff(self, fd, keep_scroll: bool = False) -> None:
        if fd.is_binary:
            return self.set_message("二进制文件已变化，不显示内容。")
        if fd.message:
            return self.set_message(fd.message)
        if not fd.added and not fd.deleted:
            return self.set_message("没有可显示的差异。\n（内容相同，或差异只是被忽略的空白 / 换行符。）")
        self.fd = fd
        stats = [colored(f"+{fd.added}", theme.ADDED), colored(f"−{fd.deleted}", theme.DELETED)]
        if fd.truncated:
            stats.append(colored("（已截断）", theme.MODIFIED))
        self.stats.setText("&nbsp;&nbsp;".join(stats))
        self._render(keep_scroll)

    def show_result(self, fd, keep_scroll: bool = False) -> None:
        self.set_diff(fd, keep_scroll)

    def apply_font_size(self, size: int) -> None:
        for v in (self.unified, self.split.left, self.split.right):
            v.apply_ui_size(size)
        if self.fd is not None:
            self._render(True)

    def set_wrap(self, on: bool) -> None:
        self.unified.set_wrap(on)
        self.split.set_wrap(on)

    @staticmethod
    def result_signature(fd):
        return (fd.added, fd.deleted, len(fd.lines), fd.is_binary, fd.message,
                hash(tuple((dl.kind, dl.text) for dl in fd.lines)))

    def set_mode(self, mode: str) -> None:
        if mode != self.mode:
            self.mode = mode
            self._update_mode_button()
            if self.fd is not None:
                self._render(False)

    def goto_change(self, forward: bool = True) -> None:
        if self.fd is None:
            return
        (self.split if self.mode == MODE_SPLIT else self.unified).nav.go(forward)

    # ---- 内部 ----
    def _update_mode_button(self):
        self.mode_btn.setText("⇄ 对照" if self.mode == MODE_UNIFIED else "☰ 合并")

    def _active_bar(self):
        return (self.split if self.mode == MODE_SPLIT else self.unified).bar

    def _render(self, keep_scroll: bool) -> None:
        if not self.isVisible():                # 没显示出来的标签页先不渲染，切过去时再画
            self._dirty = True
            self._keep = keep_scroll
            return
        self._dirty = False
        if self.fd is None:
            self.msg_label.setText(self.msg)
            self.stack.setCurrentIndex(0)
            return
        saved = self._active_bar().value() if keep_scroll else 0
        if self.mode == MODE_SPLIT:
            self.split.set_rows(build_split(self.fd.lines))
            self.stack.setCurrentIndex(2)
        else:
            self.unified.set_lines(trim_context(self.fd.lines))
            self.stack.setCurrentIndex(1)
        if keep_scroll and saved:
            bar = self._active_bar()
            QTimer.singleShot(0, lambda: bar.setValue(saved))

    def showEvent(self, event):
        super().showEvent(event)
        if self._dirty:
            self._render(self._keep)
