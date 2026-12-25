"""内容区上方的“文档标签页”：同时打开多个文档（diff 或文件预览），用标签切换 / 关闭。

  * 点击一个文件 = 新开一个标签；已经打开的文件再点只会切换过去，旧的标签不会被关掉
  * 关闭：标签上的 ×、鼠标中键、Ctrl+W；右键标签有“关闭其他 / 关闭全部”；标签可以拖动换顺序
  * 能编辑的文档（FileDocument）：标题前的圆点 = 有未保存的修改；关闭前询问，保存前检查磁盘上的文件有没有变
每个项目、每种工作模式（git / file）都有自己的一套标签页，切换项目或模式时各自保留。
"""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QAbstractButton,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QStackedWidget,
    QTabBar,
    QVBoxLayout,
    QWidget,
)

from .async_runner import AsyncRunner
from .fileutil import FileConflict
from .options import ViewOptions
from .ui_dialogs import conflict_box, error_box, unsaved_box


class DocView(QWidget):
    """一个标签页里显示的内容（DiffDocument、FileDocument、DataDocument…）都要实现的接口。"""
    modeToggleRequested = Signal()      # diff 视图里“切换模式”按钮被点了（文件预览不会发出）
    modifiedChanged = Signal(bool)      # 有没有未保存的修改
    reloadRequested = Signal()          # 放弃修改，重新载入磁盘上的内容

    def set_title(self, text: str) -> None:
        raise NotImplementedError

    def set_message(self, text: str) -> None:
        """不显示内容，只在中间显示一句话（加载中、出错了…）。"""
        raise NotImplementedError

    def show_result(self, result: Any, keep_scroll: bool = False) -> None:
        """显示后台读到的结果（FileDiff / FileContent）。"""
        raise NotImplementedError

    @staticmethod
    def result_signature(result: Any) -> object:
        """结果的签名：自动刷新时签名没变就不重绘。"""
        raise NotImplementedError

    def apply_font_size(self, size: int) -> None:
        raise NotImplementedError

    def set_wrap(self, on: bool) -> None:
        """长行自动换行 / 不换行（横向滚动）。"""
        raise NotImplementedError

    def set_mode(self, mode: str) -> None:
        """切换 diff 模式（上下合并 / 左右对照）；没有模式的视图什么也不做。"""

    def goto_change(self, forward: bool = True) -> None:
        """跳到下一处 / 上一处改动；没有改动概念的视图什么也不做。"""

    def dispose(self) -> None:
        """标签要关了：取消视图自己发起的后台读取。"""

    # ---- 编辑（只读的视图用默认实现） ----
    def is_modified(self) -> bool:
        return False

    def finish_editing(self) -> None:
        """正在单元格里输入、还没回车的内容也算数：保存、关闭、检查有没有修改之前调用。"""

    def save(self, force: bool = False) -> None:
        """写回磁盘。磁盘上的文件变了抛 FileConflict（force：直接覆盖），写不进去抛 OSError。"""

    def discard_edits(self) -> None:
        """下一次 show_result 不管有没有未保存的修改，直接换成新内容。"""


@dataclass(eq=False)
class Doc:
    key: str
    title: str
    tip: str
    kind: str                      # commit / work / file
    fn: Callable[[ViewOptions], Any] | None     # fn(options) -> 结果对象，在后台线程里调用
    info: str                      # 显示在内容区上方的说明（HTML，只有 git 模式用）
    view: DocView                  # DiffDocument、FileDocument、DataDocument…
    data: object = None
    token: int = 0                 # 每次加载 +1，用来丢弃过期的结果
    sig: object = None             # 上次显示内容的签名：自动刷新时内容没变就不重绘
    task_id: int | None = None  # 正在运行的后台任务 ID（读完后清空）
    loaded_at: float = 0.0         # 最近一次读取完成的时间（time.monotonic）


RELOAD_GAP = 1.0                   # 再次打开同一个文档时，距上次读取不到这么久就不重读（比如双击）


class DocTabBar(QTabBar):
    middleClicked = Signal(int)
    CLOSE_GAP = 6                  # 关闭按钮离标签右边的距离

    def tabInserted(self, index: int) -> None:
        # 样式表挪不动关闭按钮，套一层带右边距的容器；按钮的点击仍由 Qt 自己处理
        super().tabInserted(index)
        side = QTabBar.ButtonPosition.RightSide
        btn = self.tabButton(index, side)
        if not isinstance(btn, QAbstractButton):
            return
        self.setTabButton(index, side, None)   # 先摘下来（Qt 会把它藏起来）
        box = QWidget()
        bl = QHBoxLayout(box)
        bl.setContentsMargins(0, 0, self.CLOSE_GAP, 0)
        bl.setSpacing(0)
        bl.addWidget(btn)
        btn.show()
        box.adjustSize()
        self.setTabButton(index, side, box)
        btn.clicked.connect(lambda: self._close_from(box))

    def _close_from(self, box: QWidget) -> None:
        side = QTabBar.ButtonPosition.RightSide
        for i in range(self.count()):
            if self.tabButton(i, side) is box:
                self.tabCloseRequested.emit(i)
                return

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.MiddleButton:
            i = self.tabAt(event.position().toPoint())
            if i >= 0:
                self.middleClicked.emit(i)
                return
        super().mouseReleaseEvent(event)


class DocArea(QWidget):
    infoChanged = Signal(str)          # 当前文档变了：把它的说明交给上层显示
    saved = Signal(str)                # 一个文档写回磁盘了：它的路径（tip）
    modeToggleRequested = Signal()

    def __init__(self, runner: AsyncRunner, options: ViewOptions, view_factory: Callable[[], DocView],
                 empty_text: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.runner = runner
        self.options = options
        self._view_factory = view_factory
        self._docs: dict[str, Doc] = {}
        # 对话框（测试时替换）
        self.ask_unsaved: Callable[[QWidget, str, list[str]], str] = unsaved_box
        self.ask_conflict: Callable[[QWidget, str, bool], str] = conflict_box
        self.show_error: Callable[[QWidget, str, str], None] = error_box

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.bar_frame = QFrame()
        self.bar_frame.setObjectName("docBar")
        bl = QHBoxLayout(self.bar_frame)
        bl.setContentsMargins(4, 4, 4, 0)
        self.tabbar = DocTabBar()
        self.tabbar.setTabsClosable(True)
        self.tabbar.setMovable(True)
        self.tabbar.setExpanding(False)
        self.tabbar.setDrawBase(False)
        self.tabbar.setUsesScrollButtons(True)
        self.tabbar.setElideMode(Qt.TextElideMode.ElideMiddle)
        self.tabbar.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.tabbar.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        bl.addWidget(self.tabbar)
        bl.addStretch(1)
        lay.addWidget(self.bar_frame)
        self.bar_frame.setVisible(False)

        self.stack = QStackedWidget()
        self.empty = QLabel(empty_text)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setObjectName("placeholder")
        self.stack.addWidget(self.empty)
        lay.addWidget(self.stack, 1)

        self.tabbar.currentChanged.connect(self._on_current)
        self.tabbar.tabCloseRequested.connect(self.close_index)
        self.tabbar.middleClicked.connect(self.close_index)
        self.tabbar.customContextMenuRequested.connect(self._menu)

    # ------------------------------------------------------------ 查询
    def _key_at(self, i: int) -> str | None:
        return self.tabbar.tabData(i) if 0 <= i < self.tabbar.count() else None

    def _index_of(self, key: str) -> int:
        for i in range(self.tabbar.count()):
            if self.tabbar.tabData(i) == key:
                return i
        return -1

    def doc_at(self, i: int) -> Doc | None:
        key = self._key_at(i)
        return self._docs.get(key) if key is not None else None

    def current_doc(self) -> Doc | None:
        return self.doc_at(self.tabbar.currentIndex())

    def get(self, key: str) -> Doc | None:
        return self._docs.get(key)

    def all_docs(self) -> list[Doc]:
        return list(self._docs.values())

    def docs_of_kind(self, kind: str) -> list[Doc]:
        return [d for d in self._docs.values() if d.kind == kind]

    def count(self) -> int:
        return len(self._docs)

    # ------------------------------------------------------------ 打开
    def open_doc(self, key: str, title: str, tip: str, kind: str, fn: Callable[[ViewOptions], Any] | None,
                 info: str, data: object = None, view_factory: Callable[[], DocView] | None = None) -> Doc:
        """打开一个文档：已经开着就切过去，没开就新开一个标签。从不关闭别的标签。

        view_factory：这个文档不用默认的视图（比如数据文件用表格显示）。
        """
        doc = self._docs.get(key)
        if doc is not None:
            if fn is not None:
                doc.fn = fn
            doc.info = info
            if self._needs_reload(doc):
                self.load(doc, quiet=True)
            i = self._index_of(key)
            self.tabbar.setCurrentIndex(i)
            self._on_current(i)
            return doc

        view = (view_factory or self._view_factory)()
        view.modeToggleRequested.connect(self.modeToggleRequested)
        doc = Doc(key, title, tip, kind, fn, info, view, data)
        view.modifiedChanged.connect(lambda _on: self._update_tab(doc))
        view.reloadRequested.connect(lambda: self.reload_discarding(doc))
        view.set_title(tip)
        view.set_wrap(self.options.wrap)
        self.stack.addWidget(view)
        i = self.tabbar.addTab(title)
        self.tabbar.setTabData(i, key)
        self.tabbar.setTabToolTip(i, tip)
        self._docs[key] = doc
        self.bar_frame.setVisible(True)
        self.tabbar.setCurrentIndex(i)
        self._on_current(i)
        self.load(doc, quiet=False)
        return doc

    # ------------------------------------------------------------ 加载
    @staticmethod
    def _needs_reload(doc: Doc) -> bool:
        """已经打开的文档被再次打开时要不要重读。

        正在读、或刚读完（双击会连着触发两次打开）：不重读；
        没读成功过的：重读；工作区 / 磁盘文件：内容可能变了，重读；提交里的文件：永远不变，不重读。
        """
        if doc.task_id is not None or time.monotonic() - doc.loaded_at < RELOAD_GAP:
            return False
        return doc.sig is None or doc.kind in ("work", "file")

    def load(self, doc: Doc, quiet: bool) -> None:
        """在后台读取内容并显示。quiet=True（自动刷新）：不显示“加载中”，内容没变就不重绘，保持滚动位置。"""
        if doc.fn is None:
            return
        if doc.task_id is not None:
            self.runner.cancel(doc.task_id)
            doc.task_id = None
        doc.token += 1
        tok, fn, opts = doc.token, doc.fn, self.options.copy()
        if not quiet:
            doc.sig = None
            doc.view.set_message("加载中…")
        doc.task_id = self.runner.submit(
            lambda: fn(opts),
            lambda res: self._on_loaded(doc, tok, res, quiet),
            lambda e: self._on_error(doc, tok, e),
        )

    def _alive(self, doc: Doc, tok: int) -> bool:
        return self._docs.get(doc.key) is doc and doc.token == tok

    def _on_loaded(self, doc: Doc, tok: int, result: Any, quiet: bool) -> None:
        if not self._alive(doc, tok):
            return
        doc.task_id = None
        doc.loaded_at = time.monotonic()
        sig = doc.view.result_signature(result)
        if quiet and sig == doc.sig:
            return
        doc.sig = sig
        doc.view.show_result(result, keep_scroll=quiet)

    def _on_error(self, doc: Doc, tok: int, err: BaseException) -> None:
        if self._alive(doc, tok):
            doc.task_id = None
            doc.sig = None                  # 再次打开时重试
            doc.view.set_message(f"出错了：{err}")

    def reload_all(self) -> None:
        """显示选项（忽略空白、编码…）变化，或需要刷新时：重新读取所有已打开的文档。"""
        for doc in list(self._docs.values()):
            self.load(doc, quiet=True)

    def cancel_all(self) -> None:
        """取消所有文档正在进行的后台读取（项目被移除时调用）。"""
        for doc in self._docs.values():
            if doc.task_id is not None:
                self.runner.cancel(doc.task_id)
                doc.task_id = None
            doc.token += 1
            doc.view.dispose()

    def set_mode(self, mode: str) -> None:
        for doc in self._docs.values():
            doc.view.set_mode(mode)

    def set_wrap(self, on: bool) -> None:
        for doc in self._docs.values():
            doc.view.set_wrap(on)

    # ------------------------------------------------------------ 保存
    def _update_tab(self, doc: Doc) -> None:
        i = self._index_of(doc.key)
        if i >= 0:
            self.tabbar.setTabText(i, f"● {doc.title}" if doc.view.is_modified() else doc.title)

    def unsaved(self) -> list[Doc]:
        return self._modified(self.all_docs())

    @staticmethod
    def _modified(docs: list[Doc]) -> list[Doc]:
        for d in docs:
            d.view.finish_editing()
        return [d for d in docs if d.view.is_modified()]

    def reload_discarding(self, doc: Doc) -> None:
        """放弃没保存的修改，重新载入磁盘上的内容。"""
        doc.view.discard_edits()
        doc.sig = None
        self.load(doc, quiet=True)

    def save_doc(self, doc: Doc) -> bool:
        """保存一个文档；没有修改也算成功。用户取消、或写不进去返回 False（修改都还在）。"""
        if not self._modified([doc]):
            return True
        if doc.task_id is not None:         # 正在读的是保存之前的内容，读回来会被当成外部修改
            self.runner.cancel(doc.task_id)
            doc.task_id = None
        doc.token += 1
        doc.sig = None
        force = False
        while True:
            try:
                doc.view.save(force)
                break
            except FileConflict as e:
                choice = self.ask_conflict(self, doc.tip, e.deleted)
                if choice == "reload":
                    self.reload_discarding(doc)
                if choice != "overwrite":
                    return False
                force = True
            except (OSError, UnicodeError) as e:
                self.show_error(self, "保存失败", f"{doc.tip}\n\n{e}\n\n修改还在编辑器里，没有丢。")
                return False
        self.saved.emit(doc.tip)
        return True

    def save_all(self, docs: list[Doc] | None = None) -> bool:
        """依次保存（默认所有没保存的）；有一个没存成就停下，返回 False。"""
        return all(self.save_doc(d) for d in (self.unsaved() if docs is None else docs))

    def save_current(self) -> bool:
        doc = self.current_doc()
        return doc is not None and bool(self._modified([doc])) and self.save_doc(doc)

    def _may_close(self, docs: list[Doc]) -> bool:
        """关闭这些文档之前：有没保存的就问一次。返回能不能关。"""
        docs = self._modified(docs)
        if not docs:
            return True
        choice = self.ask_unsaved(self, "关闭文档", [d.tip for d in docs])
        return choice == "discard" or (choice == "save" and self.save_all(docs))

    # ------------------------------------------------------------ 关闭 / 切换
    def close_index(self, i: int) -> None:
        doc = self.doc_at(i)
        if doc is not None and self._may_close([doc]):
            self._close(self._index_of(doc.key))

    def _close(self, i: int) -> None:
        key = self._key_at(i)
        if key is None:
            return
        doc = self._docs.pop(key, None)
        self.tabbar.removeTab(i)
        if doc is not None:
            if doc.task_id is not None:
                self.runner.cancel(doc.task_id)
                doc.task_id = None
            doc.token += 1
            doc.view.dispose()
            self.stack.removeWidget(doc.view)
            doc.view.deleteLater()
        if self.tabbar.count() == 0:
            self.bar_frame.setVisible(False)
            self.stack.setCurrentWidget(self.empty)
            self.infoChanged.emit("")

    def close_current(self) -> None:
        if self.tabbar.count():
            self.close_index(self.tabbar.currentIndex())

    def close_others(self, keep: int) -> None:
        keep_key = self._key_at(keep)
        self._close_docs([d for d in self._docs.values() if d.key != keep_key])

    def close_all(self) -> None:
        self._close_docs(self.all_docs())

    def _close_docs(self, docs: list[Doc]) -> None:
        if self._may_close(docs):
            for d in docs:
                self._close(self._index_of(d.key))

    def step(self, delta: int) -> None:
        n = self.tabbar.count()
        if n:
            self.tabbar.setCurrentIndex((self.tabbar.currentIndex() + delta) % n)

    def goto_change(self, forward: bool) -> None:
        doc = self.current_doc()
        if doc is not None:
            doc.view.goto_change(forward)

    def _on_current(self, i: int) -> None:
        doc = self.doc_at(i)
        if doc is None:
            self.stack.setCurrentWidget(self.empty)
            self.infoChanged.emit("")
            return
        self.stack.setCurrentWidget(doc.view)
        self.infoChanged.emit(doc.info)

    def _menu(self, pos) -> None:
        i = self.tabbar.tabAt(pos)
        doc = self.doc_at(i)
        if doc is None:
            return
        menu = QMenu(self)
        a_save = menu.addAction("保存")
        a_save.setEnabled(doc.view.is_modified())
        menu.addSeparator()
        a_close = menu.addAction("关闭")
        a_others = menu.addAction("关闭其他")
        a_all = menu.addAction("关闭全部")
        menu.addSeparator()
        a_copy = menu.addAction("复制路径")
        chosen = menu.exec(self.tabbar.mapToGlobal(pos))
        if chosen == a_save:
            self.save_doc(doc)
        elif chosen == a_close:
            self.close_index(i)
        elif chosen == a_others:
            self.close_others(i)
        elif chosen == a_all:
            self.close_all()
        elif chosen == a_copy:
            QGuiApplication.clipboard().setText(doc.tip)
