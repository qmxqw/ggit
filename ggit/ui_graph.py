"""提交图：每个提交一行，左边画分支线和节点，右边是说明和分支/远端/标签标签。
点一个提交，它修改的文件就地展开在它下面（分支线继续穿过文件行），再点一次收起。"""
from __future__ import annotations

import html
import itertools
import re
from dataclasses import dataclass
from typing import cast

from PySide6.QtCore import (
    QAbstractListModel,
    QEvent,
    QModelIndex,
    QObject,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QKeyEvent,
    QKeySequence,
    QPainter,
    QPalette,
    QPen,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QLabel,
    QListView,
    QScrollArea,
    QSplitter,
    QStyle,
    QStyledItemDelegate,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from . import theme
from .gitcore import Commit, Ref
from .graph import lane_metrics
from .items import FileRow, ItemList
from .ui_common import colored
from .utils import LruCache, ago, fmt_time

ROW_H = 26
LANE_W = 14
PAD = 8
GRAPH_MAX_W = 10 * LANE_W   # 分支线区域最宽这么多；线多时压窄列宽
MIN_LANE_W = 5              # 列宽最窄压到这么多，再多的线才挤在最后一列
TOOLTIP_BODY_LINES = 500    # 悬停提示里最多显示多少行提交正文：框里放不下的滚动着看，再多才截断（免得拖慢悬停）
TOOLTIP_MAX_W = 560         # 悬停提示最宽多少（逻辑像素），更长的行在这个宽度内折行；行太长读着累
TOOLTIP_MAX_H = 0.6         # 悬停提示最高占屏幕可用高度的多少，更高的内容在框里滚动
TOOLTIP_GAP = 8             # 悬停提示里段落之间的间距
TOOLTIP_ITEM_GAP = 3        # 列表项之间的间距（比折行的行距稍大，一眼分得清是新的一项）
TOOLTIP_LINE_HEIGHT = 140   # 悬停提示的行高（%），比默认的松一点
TOOLTIP_INDENT = 16         # 列表的悬挂缩进：项目符号那一列的宽度
TIP_GAP = 4                 # 悬停提示和正文区左边的间隔
TIP_GRACE_MS = 300          # 鼠标离开提交行 / 提示框后等这么久再收起或换内容：留时间把鼠标移进提示框
FILE_INDENT = 22    # 文件行相对提交说明再缩进多少
STATS_CACHE_MAX = 2000      # 悬停提示里的行数统计最多记住多少个提交的

_LIST_ITEM = re.compile(r"^(\s*)([-*•]|\d{1,3}[.)])\s+(\S.*)$")       # “- 文字”“* 文字”“1. 文字”
_TRAILER = re.compile(r"^[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)+:\s")   # Co-Authored-By: / Signed-off-by: 这类尾注
_CODE = re.compile(r"`([^`]+)`")
_EMAIL = re.compile(r"&lt;([^\s&]+@[^\s&]+)&gt;")                     # 转义过的 <邮箱>


def _tooltip(item, stat: tuple[int, int] | None = None) -> str:
    """stat：提交改了多少行 (增加, 删除)，显示在时间后面；还没读到就是 None。"""
    if isinstance(item, FileRow):
        f = item.file
        return f"<p style='white-space:pre'>{html.escape(f.path)}" + \
               (f"<br>（重命名自 {html.escape(f.old_path)}）" if f.old_path else "") + "</p>"
    # 照 VS Code 的提交悬停框：作者和时间 / 标题 / 正文（列表悬挂缩进，尾注变暗）/ 分隔线 / 引用标签和提交 id。
    # 全部常规字重，层次靠颜色和留白
    c: Commit = item.commit
    fm = QFontMetrics(QToolTip.font())
    measure: list[tuple[int, str]] = []         # 显示出来的每一行：(缩进, 文字)，用来定宽

    when, stamp = ago(c.time), fmt_time(c.time)
    stamp = "" if when == stamp else f"（{stamp}）"     # 两个月以前的提交，ago() 给的就是日期
    lines, lines_html = "", ""
    if stat and any(stat):          # 时间后面：这个提交增删了多少行
        lines = f"  +{stat[0]} −{stat[1]}"
        lines_html = "  " + colored(f"+{stat[0]}", theme.ADDED) + " " + colored(f"−{stat[1]}", theme.DELETED)
    s = _para(colored(html.escape(c.author), theme.TIP_LINK) + colored(f" · {when}", theme.TIP_TEXT)
              + colored(stamp, theme.TIP_TEXT_DIM) + lines_html, 0)
    s += _para(_inline(c.subject), TOOLTIP_GAP // 2, theme.TIP_TITLE)
    measure += [(0, f"{c.author} · {when}{stamp}{lines}"), (0, c.subject)]

    body = c.body.split("\n") if c.body else []     # 多行的提交说明：标题下面接着显示正文，最多 TOOLTIP_BODY_LINES 行
    s += _body_html(body[:TOOLTIP_BODY_LINES], fm, measure)
    if len(body) > TOOLTIP_BODY_LINES:
        s += _para(f"…（还有 {len(body) - TOOLTIP_BODY_LINES} 行）", TOOLTIP_GAP, theme.TIP_TEXT_DIM)

    # 分隔线下面：左边引用标签，右边提交 id
    line = f"border-top:1px solid {theme.TIP_BORDER}; padding-top:{TOOLTIP_GAP - 2}px"
    commit_id = colored(c.short, theme.TIP_LINK)
    if c.refs:
        chips = "&nbsp; ".join(_ref_chip_html(r) for r in c.refs)
        cells = f"<td style='{line}'>{chips}</td><td style='{line}' align=right>{commit_id}</td>"
        labels = "  ".join(f" {theme.CLOUD + ' ' if r.kind == 'remote' else ''}{_ref_style(r)[0]} " for r in c.refs)
        measure.append((24, labels + c.short))      # 24：标签和 id 的间隔
    else:
        cells = f"<td style='{line}'>{commit_id}</td>"
    # 上一段的行高已经在底下留了空，分隔线上方只再空一点，和下方差不多
    footer = f"cellspacing=0 cellpadding=0 style='margin-top:{TOOLTIP_GAP // 2}px'"
    s += f"<table width=100% {footer}><tr>{cells}</tr></table>"
    # Qt 给富文本提示框定宽是往 5:3 的宽高比上凑，长行会被压窄、在奇怪的地方折行；
    # 套一个定宽的表格，宽度按内容来定：最长一行的宽度，但不超过 TOOLTIP_MAX_W
    w = max(indent + fm.horizontalAdvance(text) for indent, text in measure)
    width = min(w + 2, TOOLTIP_MAX_W)           # +2：度量取整的余量，免得刚好放得下的一行被折开
    return f"<table width={width} cellspacing=0 cellpadding=0><tr><td>{s}</td></tr></table>"


def _para(content: str, gap: int, color: str = "") -> str:
    """悬停提示里的一段（content 是转义过的 HTML）：保留换行和空格，行高放松一点。
    gap：和上一块的间距。间距一律放在上面：Qt 在表格前面、表格格子里会把段落的下边距丢掉。"""
    style = (f"white-space:pre-wrap; margin-top:{gap}px; margin-bottom:0; line-height:{TOOLTIP_LINE_HEIGHT}%"
             + (f"; color:{color}" if color else ""))
    return f"<p style='{style}'>{content}</p>"


def _inline(text: str) -> str:
    """转义一行文字，`反引号` 里的代码换个颜色（去掉反引号）。"""
    return _CODE.sub(lambda m: colored(m.group(1), theme.TIP_CODE), html.escape(text))


def _body_html(lines: list[str], fm: QFontMetrics, measure: list[tuple[int, str]]) -> str:
    """提交正文：空行分段；“- ”“* ”“1. ”开头的行排成悬挂缩进的列表（缩进的续行跟着上一项）；
    最后一段如果全是尾注（Co-Authored-By: … 这类）就变暗，邮箱用链接色。"""
    paras: list[list[str]] = [[]]
    for line in lines:
        if line.strip():
            paras[-1].append(line.rstrip())
        elif paras[-1]:
            paras.append([])
    paras = [p for p in paras if p]
    out = []
    for i, para in enumerate(paras):
        if i == len(paras) - 1 and all(_TRAILER.match(t) for t in para):
            measure.extend((0, t) for t in para)
            trailers = "\n".join(_EMAIL.sub(lambda m: colored(m.group(1), theme.TIP_LINK), html.escape(t))
                                 for t in para)
            out.append(_para(trailers, TOOLTIP_GAP, theme.TIP_TEXT_DIM))
            continue
        # 一段里可能是普通文字和列表交替：[("text", 行)] / [("list", [(层级, 符号, 行)])]
        segs: list[tuple[str, list]] = []
        for t in para:
            m = _LIST_ITEM.match(t)
            if m:
                if not segs or segs[-1][0] != "list":
                    segs.append(("list", []))
                segs[-1][1].append((min(len(m.group(1).expandtabs(4)) // 2, 3), m.group(2), [m.group(3)]))
            elif segs and segs[-1][0] == "list" and t[0].isspace():
                segs[-1][1][-1][2].append(t.strip())        # 列表项缩进的续行
            elif segs and segs[-1][0] == "text":
                segs[-1][1].append(t)
            else:
                segs.append(("text", [t]))
        for j, (kind, content) in enumerate(segs):
            gap = TOOLTIP_GAP if j == 0 else TOOLTIP_ITEM_GAP
            if kind == "text":
                measure.extend((0, t) for t in content)
                out.append(_para("\n".join(_inline(t) for t in content), gap))
            else:
                out.append(_list_html(content, gap, fm, measure))
    return "".join(out)


def _list_html(items: list, gap: int, fm: QFontMetrics, measure: list[tuple[int, str]]) -> str:
    """列表：项目符号单独一列，折行的文字和第一行对齐（悬挂缩进）。嵌套的列表多缩进一格。
    gap：和上一块的间距（表格的上边距）；列表项之间的间距用格子的上内边距。"""
    out = []
    groups = [(level, list(run)) for level, run in itertools.groupby(items, key=lambda it: it[0])]
    for k, (level, run) in enumerate(groups):
        marks = [mark if mark[0].isdigit() else ("•" if level == 0 else "◦") for _, mark, _ in run]
        mark_w = max(TOOLTIP_INDENT, max(fm.horizontalAdvance(mk) for mk in marks) + 6)
        indent = level * TOOLTIP_INDENT
        rows = []
        for n, ((_, _, texts), mark) in enumerate(zip(run, marks, strict=True)):
            measure.extend((indent + mark_w, t) for t in texts)
            text = "\n".join(_inline(t) for t in texts)
            pad = f" style='padding-top:{TOOLTIP_ITEM_GAP}px'" if n else ""
            spacer = f"<td width={indent}{pad}></td>" if indent else ""
            rows.append(f"<tr>{spacer}<td width={mark_w}{pad}>{_para(mark, 0, theme.TIP_TEXT_DIM)}</td>"
                        f"<td{pad}>{_para(text, 0)}</td></tr>")
        top = gap if k == 0 else TOOLTIP_ITEM_GAP
        out.append(f"<table cellspacing=0 cellpadding=0 style='margin-top:{top}px'>{''.join(rows)}</table>")
    return "".join(out)


def _ref_style(ref: Ref) -> tuple[str, QColor, bool]:
    """引用标签的 (文字, 颜色, 是否当前分支)：当前分支前面加 ◎；远端分支是紫色（云朵图标另外画）。"""
    if ref.kind == "remote":
        return ref.name, theme.REF_REMOTE, False
    if ref.kind == "tag":
        return ref.name, theme.REF_TAG, False
    if ref.kind == "head":
        return "HEAD", theme.REF_BRANCH, True
    if ref.is_head:
        return "◎ " + ref.name, theme.REF_BRANCH, True
    return ref.name, theme.REF_BRANCH, False


def _ref_chip_html(ref: Ref) -> str:
    """悬停提示里的引用标签（富文本没有半透明，底色直接混到提示框的底色上）。"""
    label, color, current = _ref_style(ref)
    fg, fill, _ = theme.ref_chip(color, current)
    bg = theme.mix(QColor(theme.TIP_BG), color, fill.alphaF())
    text = html.escape(label).replace(" ", "&nbsp;")
    if ref.kind == "remote":
        text = f"<span style=\"font-family:'{theme.ICON_FONT}'\">{theme.CLOUD}</span>&nbsp;{text}"
    return f"<span style='color:{fg.name()}; background-color:{bg.name()}'>&nbsp;{text}&nbsp;</span>"


def row_refs(refs: list[Ref]) -> list[tuple[str, QColor, bool, bool]]:
    """提交行右侧要画的引用标签 (文字, 颜色, 是否当前分支, 是否画云朵图标)。
    远端分支和同名的本地分支在同一个提交上（已同步）时只画一朵云，全名看悬停提示。"""
    local = {r.name for r in refs if r.kind == "local"}
    out = []
    for r in refs:
        label, color, current = _ref_style(r)
        remote = r.kind == "remote"
        if remote and r.name.partition("/")[2] in local:
            label = ""
        out.append((label, color, current, remote))
    return out


class CommitModel(QAbstractListModel):
    moreRequested = Signal()        # 滚动到底部、还有更多提交时发出

    def __init__(self, parent=None):
        super().__init__(parent)
        self.list = ItemList()
        self.more = False
        self.head_oid = ""
        self.stats: LruCache[str, tuple[int, int]] = LruCache(STATS_CACHE_MAX)    # 提交 id -> (增加, 删除) 行数

    @property
    def lanes(self) -> int:
        return self.list.lanes

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.list.items)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self.list.items)):
            return None
        item = self.list.items[index.row()]
        if role == Qt.ItemDataRole.UserRole:
            return item
        if role == Qt.ItemDataRole.DisplayRole:
            return item.file.path if isinstance(item, FileRow) else item.commit.subject
        if role == Qt.ItemDataRole.ToolTipRole:
            return _tooltip(item, None if isinstance(item, FileRow) else self.stats.peek(item.commit.oid))
        return None

    def canFetchMore(self, parent=QModelIndex()):
        return (not parent.isValid()) and self.more

    def fetchMore(self, parent=QModelIndex()):
        self.moreRequested.emit()

    # ---- 查询 ----
    def row_at(self, i: int):
        return self.list.items[i] if 0 <= i < len(self.list.items) else None

    def index_of(self, oid: str) -> QModelIndex:
        i = self.list.pos_of(oid)
        return self.index(i, 0) if i >= 0 else QModelIndex()

    def file_index(self, oid: str, path: str) -> QModelIndex:
        i = self.list.file_pos(oid, path)
        return self.index(i, 0) if i >= 0 else QModelIndex()

    # ---- 修改 ----
    def reset(self, rows: list, head_oid: str, more: bool, files_by_oid=None) -> None:
        self.beginResetModel()
        self.list.reset(rows, files_by_oid)
        self.head_oid = head_oid
        self.more = more
        self.endResetModel()

    def append(self, rows: list, more: bool, files_by_oid=None) -> None:
        """追加一页提交（已展开的提交会带上它的文件行）。"""
        self.more = more
        if not rows:
            return
        count = len(rows)
        if files_by_oid:
            count += sum(len(files_by_oid[r.commit.oid]) for r in rows if r.commit.oid in files_by_oid)
        start = len(self.list.items)
        self.beginInsertRows(QModelIndex(), start, start + count - 1)
        self.list.extend(rows, files_by_oid)
        self.endInsertRows()

    def expand(self, oid: str, files: list) -> None:
        pos = self.list.pos_of(oid)
        if pos < 0:
            return
        a, b = self._peek_expand(oid, files)
        if b >= a:
            self.beginInsertRows(QModelIndex(), a, b)
            self.list.expand(oid, files)
            self.endInsertRows()
        else:
            self.list.expand(oid, files)
        i = self.index(pos, 0)
        self.dataChanged.emit(i, i)

    def collapse(self, oid: str) -> None:
        pos = self.list.pos_of(oid)
        if pos < 0:
            return
        a, b = self._peek_collapse(oid)
        if b >= a:
            self.beginRemoveRows(QModelIndex(), a, b)
            self.list.collapse(oid)
            self.endRemoveRows()
        else:
            self.list.collapse(oid)
        i = self.index(pos, 0)
        self.dataChanged.emit(i, i)

    # 先“预演”要插入 / 删除的范围，再调用 begin*Rows（Qt 要求先通知再改数据）
    def _peek_expand(self, oid: str, files: list) -> tuple:
        pos = self.list.pos_of(oid)
        if pos < 0 or self.list.items[pos].expanded or not files:
            return (0, -1)
        return (pos + 1, pos + len(files))

    def _peek_collapse(self, oid: str) -> tuple:
        pos = self.list.pos_of(oid)
        if pos < 0:
            return (0, -1)
        j = pos + 1
        items = self.list.items
        while j < len(items) and isinstance(items[j], FileRow) and items[j].parent is items[pos]:
            j += 1
        return (pos + 1, j - 1) if j > pos + 1 else (0, -1)


@dataclass
class _RowGeom:
    """一行里绘制要用到的尺寸和颜色。"""
    rect: QRect
    top: float
    mid: float
    bot: float
    lane_w: float       # 每列宽度（线多时会被压窄）
    cols: int           # 能画出的列数
    text_x: float       # 说明文字从哪里开始
    text_pen: QColor
    bg: QColor
    selected: bool

    def lx(self, col: int) -> float:
        """第 col 列分支线的 x 坐标（放不下的挤在最后一列）。"""
        return self.rect.left() + PAD + min(col, self.cols - 1) * self.lane_w + self.lane_w / 2.0

    @property
    def pen_w(self) -> float:
        return 2.0 if self.lane_w >= 8 else 1.5


class CommitDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        fm = option.fontMetrics
        h = max(24, fm.height() + 8)
        return QSize(0, h)

    def paint(self, painter, option, index):
        item = index.data(Qt.ItemDataRole.UserRole)
        if item is None:
            return super().paint(painter, option, index)
        model = index.model()
        rect = option.rect
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        # 悬停提示开着时，高亮的是提示框对应的那一行：鼠标移进提示框、或斜着经过别的行时也一眼看得出在看哪个提交
        tip_row = cast(GraphView, self.parent()).tip_row()
        hovered = not selected and (index.row() == tip_row if tip_row is not None
                                    else bool(option.state & QStyle.StateFlag.State_MouseOver))
        palette = option.palette
        # 窗口不在前台时选中行用灰色（和其它列表一样；QListView 交给代理的调色板总是“前台”那一组）
        active = bool(option.state & QStyle.StateFlag.State_Active)
        cg = QPalette.ColorGroup.Active if active else QPalette.ColorGroup.Inactive
        bg = (palette.color(cg, QPalette.ColorRole.Highlight) if selected
              else theme.ROW_HOVER if hovered else palette.color(QPalette.ColorRole.Base))

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setClipRect(rect)
        if selected or hovered:
            painter.fillRect(rect, bg)
        if hovered:     # 左边一道细蓝条：标出提示框正在讲的是这一行
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(theme.ROW_HOVER_BAR))
            painter.drawRoundedRect(QRectF(rect.left() + 1, rect.top() + 4, 3, rect.height() - 8), 1.5, 1.5)

        lane_w, cols = lane_metrics(model.lanes, LANE_W, GRAPH_MAX_W, MIN_LANE_W)
        top = float(rect.top())
        g = _RowGeom(rect=rect, top=top, mid=top + rect.height() / 2.0, bot=float(rect.bottom() + 1),
                     lane_w=lane_w, cols=cols, text_x=rect.left() + PAD * 2 + cols * lane_w + 2,
                     text_pen=(palette.color(cg, QPalette.ColorRole.HighlightedText) if selected
                               else QColor(theme.ROW_HOVER_TEXT) if hovered
                               else palette.color(cg, QPalette.ColorRole.Text)),
                     bg=bg, selected=selected)
        if isinstance(item, FileRow):
            self._paint_file(painter, option, item, g)
        else:
            self._paint_commit(painter, option, item, model, g)
        painter.restore()

    # ------------------------------------------------------------ 文件行
    def _paint_file(self, painter, option, item, g: _RowGeom):
        rect = g.rect
        # 提交的分支线继续穿过文件行（只画“下半格”各条线的终点那一列，竖直线）
        seen = set()
        for _a, b, color in item.parent.graph.bottom:
            if b in seen:
                continue
            seen.add(b)
            painter.setPen(QPen(theme.lane_color(color), g.pen_w))
            painter.drawLine(QPointF(g.lx(b), g.top), QPointF(g.lx(b), g.bot))

        font = QFont(option.font)
        painter.setFont(font)
        fm = painter.fontMetrics()
        f = item.file
        x = g.text_x + FILE_INDENT
        base = g.mid + (fm.ascent() - fm.descent()) / 2.0

        # 小文件图标
        painter.setPen(QPen(QColor(theme.FILE_ICON_SELECTED if g.selected else theme.FILE_ICON), 1.2))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QRectF(x - 17, g.mid - 6.5, 10, 13), 1.5, 1.5)
        painter.drawLine(QPointF(x - 15, g.mid - 1.5), QPointF(x - 9, g.mid - 1.5))
        painter.drawLine(QPointF(x - 15, g.mid + 2.5), QPointF(x - 9, g.mid + 2.5))

        letter = f.status
        letter_w = fm.horizontalAdvance(letter)
        right_limit = rect.right() - 14 - letter_w - 8
        directory, _, name = f.path.rpartition("/")
        avail = max(0, int(right_limit - x))
        name_el = fm.elidedText(name, Qt.TextElideMode.ElideMiddle, avail)
        painter.setPen(g.text_pen)
        painter.drawText(QPointF(x, base), name_el)
        used = fm.horizontalAdvance(name_el)
        if directory and avail - used > 40:
            small = QFont(option.font)
            if option.font.pointSizeF() > 0:
                small.setPointSizeF(max(7.0, option.font.pointSizeF() - 1))
            painter.setFont(small)
            sfm = painter.fontMetrics()
            painter.setPen(QColor(theme.TEXT_HEADER if g.selected else theme.TEXT_FAINT))
            painter.drawText(QPointF(x + used + 8, base),
                             sfm.elidedText(directory, Qt.TextElideMode.ElideMiddle, avail - used - 8))
            painter.setFont(font)
        bold = QFont(option.font)
        bold.setBold(True)
        painter.setFont(bold)
        painter.setPen(QColor(theme.status_color(letter)))
        painter.drawText(QPointF(rect.right() - 14 - letter_w, base), letter)

    # ------------------------------------------------------------ 提交行
    def _paint_commit(self, painter, option, row, model, g: _RowGeom):
        rect, mid = g.rect, g.mid
        gr = row.graph
        for a, b, color in gr.top:
            painter.setPen(QPen(theme.lane_color(color), g.pen_w))
            painter.drawLine(QPointF(g.lx(a), g.top), QPointF(g.lx(b), mid))
        for a, b, color in gr.bottom:
            painter.setPen(QPen(theme.lane_color(color), g.pen_w))
            painter.drawLine(QPointF(g.lx(a), mid), QPointF(g.lx(b), g.bot))

        cx = g.lx(gr.col)
        node_color = theme.lane_color(gr.color)
        is_head = row.commit.oid == model.head_oid
        if is_head:        # 当前位置：空心圆
            painter.setPen(QPen(node_color, 2))
            painter.setBrush(QBrush(g.bg))
            r = min(5.5, g.lane_w / 2.0 + 0.5)
        else:
            painter.setPen(QPen(g.bg, 1))
            painter.setBrush(QBrush(node_color))
            r = min(4.5, g.lane_w / 2.0 - 0.5)
        painter.drawEllipse(QPointF(cx, mid), r, r)

        # ---------- 右侧：引用标签 ----------
        pill_font = QFont(option.font)
        ps = option.font.pointSizeF()
        if ps > 0:
            pill_font.setPointSizeF(max(7.0, ps - 1))
        painter.setFont(pill_font)
        pfm = painter.fontMetrics()

        icon_font = QFont(theme.ICON_FONT)              # 远端分支的云朵图标，比标签文字稍大
        icon_font.setPixelSize(max(8, round(pfm.height() * 0.85)))
        cloud = QFontMetrics(icon_font).tightBoundingRect(theme.CLOUD)     # 按字形的实际轮廓对齐
        icon_w = cloud.width()
        pills = []
        for label, color, current, remote in row_refs(row.commit.refs):
            icon = (icon_w + (4 if label else 0)) if remote else 0    # 图标和文字之间空 4
            if label:
                label = pfm.elidedText(label, Qt.TextElideMode.ElideMiddle, 150 - icon)
            pills.append((label, color, current, icon, icon + pfm.horizontalAdvance(label) + 14))

        max_w = rect.width() * 0.6
        shown: list[tuple[str, QColor, bool, int, int]] = []
        used = 0
        for label, color, current, icon, w in pills:
            if used + w > max_w and shown:
                extra = len(pills) - len(shown)
                ew = pfm.horizontalAdvance(f"+{extra}") + 14
                shown.append((f"+{extra}", theme.REF_MORE, False, 0, ew))
                used += ew + 4
                break
            shown.append((label, color, current, icon, w))
            used += w + 4

        x = rect.right() - 6 - used + 4
        ph = pfm.height() + 2
        py = mid - ph / 2.0
        for label, color, current, icon, w in shown:    # 圆头的淡色标签：半透明底 + 细边框 + 同色字
            fg, fill, border = theme.ref_chip(color, current)
            painter.setPen(QPen(border, 1))
            painter.setBrush(QBrush(fill))
            painter.drawRoundedRect(QRectF(x + 0.5, py + 0.5, w - 1, ph - 1), (ph - 1) / 2, (ph - 1) / 2)
            painter.setPen(fg)
            if icon:
                painter.setFont(icon_font)
                painter.drawText(QPointF(x + 7 - cloud.left(), mid - cloud.top() - cloud.height() / 2.0), theme.CLOUD)
                painter.setFont(pill_font)
            painter.drawText(QPointF(x + 7 + icon, py + 1 + pfm.ascent()), label)
            x += w + 4
        pills_left = rect.right() - 6 - used

        # ---------- 提交说明 ----------
        font = QFont(option.font)
        font.setBold(is_head)
        painter.setFont(font)
        fm = painter.fontMetrics()
        avail = max(0, int(pills_left - g.text_x - 6))
        text = fm.elidedText(row.commit.subject, Qt.TextElideMode.ElideRight, avail)
        painter.setPen(g.text_pen)
        painter.drawText(QPointF(g.text_x, mid + (fm.ascent() - fm.descent()) / 2.0), text)


class CommitTip(QFrame):
    """提交图的悬停提示。QToolTip 只会出现在鼠标旁边、挡住提交图，所以自己做一个提示框：
    贴在 git 树右边那一栏（正文区）的左侧，顶边和鼠标所在的行对齐。样式见 theme.py（#commitTip）。
    鼠标可以移进来选文字（Ctrl+C 复制），内容太高时在框里滚动。不接受焦点：点它主窗口也一直是激活的。"""
    hovered = Signal(bool)      # 鼠标移进（True）/ 移出（False）提示框

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, Qt.WindowType.ToolTip | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setObjectName("commitTip")
        self.inside = False         # 鼠标在提示框里
        self.label = QLabel()
        self.label.setObjectName("commitTipText")
        self.label.setTextFormat(Qt.TextFormat.RichText)
        self.label.setWordWrap(True)
        self.label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.label.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)    # Qt 自带的是英文菜单；复制用 Ctrl+C
        self.area = QScrollArea()
        self.area.setFrameShape(QFrame.Shape.NoFrame)
        self.area.setWidgetResizable(True)
        self.area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.area.setWidget(self.label)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.area)

    def text(self) -> str:
        return self.label.text()

    def show_at(self, text: str, x: int, top: int) -> None:
        """左上角放在 (x, top)（全局坐标）；太高就限高、在框里滚动；屏幕放不下就往左 / 往上挪。"""
        self.label.setText(text)
        self._place(x, top)
        self.area.verticalScrollBar().setValue(0)
        self.show()

    def set_text(self, text: str) -> None:
        """就地换内容（比如行数统计读回来了）：位置和滚动位置不动，大小跟着内容变。"""
        bar = self.area.verticalScrollBar()
        scroll = bar.value()
        self.label.setText(text)
        self._place(self.x(), self.y())
        bar.setValue(scroll)

    def _place(self, x: int, top: int) -> None:
        self.ensurePolished()
        screen = QGuiApplication.screenAt(QPoint(x, top)) or self.screen()
        area = screen.availableGeometry()
        hint, m = self.label.sizeHint(), self.contentsMargins()
        w, h = hint.width() + m.left() + m.right(), hint.height() + m.top() + m.bottom()
        max_h = int(area.height() * TOOLTIP_MAX_H)
        if h > max_h:               # 放不下：限高，右边让出滚动条，文字不会被挤得重新折行
            h = max_h
            w += self.area.verticalScrollBar().sizeHint().width()
        self.resize(w, h)
        self.move(max(area.left(), min(x, area.right() + 1 - w)), max(area.top(), min(top, area.bottom() + 1 - h)))

    def enterEvent(self, event):
        self._set_inside(True)
        self.hovered.emit(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._set_inside(False)
        self.hovered.emit(False)
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._set_inside(False)
        super().hideEvent(event)

    def _set_inside(self, inside: bool) -> None:
        # 选中文字后按 Ctrl+C：提示框不接受焦点，按键还是发给主窗口，所以鼠标在框里时在整个程序层面截下来
        if inside == self.inside:
            return
        self.inside = inside
        app = QGuiApplication.instance()
        if app is not None:
            (app.installEventFilter if inside else app.removeEventFilter)(self)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        kind = event.type()
        if kind in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress) and isinstance(event, QKeyEvent) \
                and event.matches(QKeySequence.StandardKey.Copy) and self.label.hasSelectedText():
            if kind == QEvent.Type.KeyPress:        # ShortcutOverride 先接下来，免得被别处的 Ctrl+C 快捷键抢走
                text = self.label.selectedText()
                QGuiApplication.clipboard().setText(
                    text.replace(" ", "\n").replace(" ", "\n").replace("\xa0", " "))
            event.accept()
            return True
        return super().eventFilter(obj, event)


_MODIFIER_KEYS = (Qt.Key.Key_Control, Qt.Key.Key_Shift, Qt.Key.Key_Alt, Qt.Key.Key_Meta)


class GraphView(QListView):
    # 键盘 / 点击请求展开或收起：mode = 1 展开，-1 收起，0 切换
    expandRequested = Signal(QModelIndex, int)
    tipShown = Signal(QModelIndex)      # 弹出了这一行的悬停提示（面板据此在后台读行数统计）

    def __init__(self, parent=None):
        super().__init__(parent)
        self._delegate = CommitDelegate(self)
        self.setItemDelegate(self._delegate)
        self.setUniformItemSizes(True)
        self.setMouseTracking(True)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.verticalScrollBar().setSingleStep(ROW_H)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tip = CommitTip(self)
        self.tip.hovered.connect(self._on_tip_hovered)
        self._last_hover_row = -1
        self._hover_pos: QPoint | None = None   # 鼠标在视口里的位置；移出视口就是 None
        # 离开提交行 / 视口 / 提示框后不马上收起或换内容，过一会儿再按鼠标所在的地方决定（_sync_tip）
        self._tip_timer = QTimer(self)
        self._tip_timer.setSingleShot(True)
        self._tip_timer.setInterval(TIP_GRACE_MS)
        self._tip_timer.timeout.connect(self._sync_tip)

    def mouseMoveEvent(self, event):
        super().mouseMoveEvent(event)
        pos = event.position().toPoint()
        rightward = self._hover_pos is not None and pos.x() > self._hover_pos.x()
        self._hover_pos = pos
        idx = self.indexAt(pos)
        if (idx.row() if idx.isValid() else -1) == self._last_hover_row:
            self._tip_timer.stop()
            return
        if rightward and self._toward_tip(pos):
            self._tip_timer.start()     # 正往右移向提示框、斜着经过了别的行：先不换，停下来还在这一行再换
            return
        self._tip_timer.stop()
        self._show_tip(idx)

    def _toward_tip(self, pos: QPoint) -> bool:
        """提示框开着，鼠标在它的上下范围里：再往右就移进去了。"""
        if not self.tip.isVisible():
            return False
        y = self.viewport().mapToGlobal(pos).y()
        return self.tip.geometry().top() <= y <= self.tip.geometry().bottom()

    def _show_tip(self, idx: QModelIndex) -> None:
        self._update_row(self._last_hover_row)      # 高亮跟着提示框换行：只重绘换下来和换上去的两行
        self._last_hover_row = idx.row() if idx.isValid() else -1
        self._update_row(self._last_hover_row)
        tip = self.model().data(idx, Qt.ItemDataRole.ToolTipRole) if idx.isValid() and self.model() else None
        if tip:     # 0 延迟弹出，不挡提交图：贴在正文区左侧，和这一行顶边对齐
            top = self.viewport().mapToGlobal(self.visualRect(idx).topLeft()).y()
            self.tip.show_at(tip, self._content_left() + TIP_GAP, top)
            self.tipShown.emit(idx)
        else:
            self.tip.hide()

    def _update_row(self, row: int) -> None:
        if row >= 0 and self.model() is not None:
            self.viewport().update(self.visualRect(self.model().index(row, 0)))

    def tip_row(self) -> int | None:
        """提示框正在显示哪一行；没开着就是 None（这时高亮跟着鼠标走）。"""
        return self._last_hover_row if self.tip.isVisible() else None

    def refresh_tip(self) -> None:
        """提示内容可能变了（行数统计读回来了）：开着的提示框就地换成最新的。"""
        model = self.model()
        if not self.tip.isVisible() or self._last_hover_row < 0 or model is None:
            return
        tip = model.data(model.index(self._last_hover_row, 0), Qt.ItemDataRole.ToolTipRole)
        if tip and tip != self.tip.text():
            self.tip.set_text(tip)

    def _sync_tip(self) -> None:
        """宽限时间到了：鼠标在提示框里就留着；回到提交图上就换成那一行的；都不在就收起。"""
        if self.tip.inside:
            return
        if self._hover_pos is None:
            self.hide_tip()
            return
        idx = self.indexAt(self._hover_pos)
        if (idx.row() if idx.isValid() else -1) != self._last_hover_row or not self.tip.isVisible():
            self._show_tip(idx)

    def _on_tip_hovered(self, inside: bool) -> None:
        if inside:
            self._tip_timer.stop()
        else:
            self._tip_timer.start()

    def _content_left(self) -> int:
        """正文区左边的全局 x：沿父控件找到左右分栏，取 git 树右边那一栏的左边；不在分栏里就取列表的右边。"""
        w: QWidget = self
        while (p := w.parentWidget()) is not None:
            if isinstance(p, QSplitter) and p.orientation() == Qt.Orientation.Horizontal:
                right = p.widget(p.indexOf(w) + 1)
                if right is not None:
                    return right.mapToGlobal(QPoint(0, 0)).x()
            w = p
        return self.mapToGlobal(QPoint(self.width(), 0)).x()

    def hide_tip(self) -> None:
        self._tip_timer.stop()
        self._update_row(self._last_hover_row)
        self._last_hover_row = -1
        self.tip.hide()

    def mousePressEvent(self, event):
        self.hide_tip()
        super().mousePressEvent(event)

    def wheelEvent(self, event):
        self.hide_tip()
        super().wheelEvent(event)

    def leaveEvent(self, event):
        self._hover_pos = None
        self._tip_timer.start()         # 不马上收起：鼠标可能正往右移进提示框
        super().leaveEvent(event)

    def hideEvent(self, event):
        self.hide_tip()                 # 切换项目 / 工作模式、窗口隐藏到后台
        super().hideEvent(event)

    def changeEvent(self, event):
        if event.type() == QEvent.Type.ActivationChange and not self.isActiveWindow():
            self.hide_tip()             # 切到别的程序：提示框是置顶的小窗口，不能留在别人上面
        super().changeEvent(event)

    def viewportEvent(self, event):
        if event.type() == QEvent.Type.ToolTip:
            # 屏蔽 Qt 系统默认 ~700ms 滞后 QHelpEvent，避免重复二次触发
            return True
        if event.type() == QEvent.Type.Leave:
            self._hover_pos = None
            self._tip_timer.start()
        return super().viewportEvent(event)

    def keyPressEvent(self, event):
        if event.key() not in _MODIFIER_KEYS:   # 单按 Ctrl 不收起：可能要按 Ctrl+C 复制提示框里选中的字
            self.hide_tip()
        idx = self.currentIndex()
        if idx.isValid():
            key = event.key()
            if key == Qt.Key.Key_Right:
                self.expandRequested.emit(idx, 1)
                return
            if key == Qt.Key.Key_Left:
                self.expandRequested.emit(idx, -1)
                return
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.expandRequested.emit(idx, 0)
                return
        super().keyPressEvent(event)
