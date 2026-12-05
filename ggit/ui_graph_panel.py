"""“图形”面板：提交图。

  * 右上角的分支菜单选显示范围：全部分支，或只看某一个分支；切换分支后自动跟到新分支
  * 每次读 LOG_PAGE 个提交，滚到底部自动接着读
  * 点提交行就地展开它修改的文件，再点一次收起；点文件行请求打开它的 diff
  * 提交行右键：新建分支 / 标签、切换到它上面的分支、检出、拣选、撤销、把当前分支重置到这里
"""
from __future__ import annotations

import html
import time

from PySide6.QtCore import QModelIndex, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QAbstractItemView, QApplication, QMenu, QToolButton, QVBoxLayout, QWidget

from . import gitcore, theme
from .async_runner import AsyncRunner
from .gitcore import Commit, CommitFile, Snapshot
from .graph import GraphLayout
from .items import FileRow, Row
from .ui_branches import style_branch_menu
from .ui_common import colored, commit_info_html, section_header
from .ui_graph import CommitModel, GraphView
from .utils import LruCache

FILES_CACHE_MAX = 300           # 最多缓存这么多个提交的文件列表（提交不可变，缓存永远有效）
STAT_DELAY_MS = 150             # 悬停提示在一个提交上停这么久，才去读它改了多少行


def _short_ref(ref: str) -> str:
    """refs/heads/main → main，refs/remotes/origin/x → origin/x。"""
    for prefix in ("refs/heads/", "refs/remotes/"):
        if ref.startswith(prefix):
            return ref[len(prefix):]
    return ref


class GraphPanel(QWidget):
    commitSelected = Signal(object)             # 选中了提交行或它下面的文件行：gitcore.Commit
    fileOpenRequested = Signal(object, object)  # 要打开提交里某个文件的 diff：(Commit, CommitFile)
    historyRequested = Signal(str)              # 右键 → 查看文件历史：文件路径
    infoRequested = Signal(str)                 # 要在说明栏显示的话（HTML）
    filesLoaded = Signal(object)                # 某个提交的文件列表读完了：gitcore.Commit
    loadFailed = Signal(str)                    # 读取提交图失败：错误信息
    scopeChanged = Signal(str)                  # 显示范围变了：SCOPE_ALL / SCOPE_AUTO / "ref:完整引用名"
    commitActionRequested = Signal(str, object, str)    # 提交行右键的操作：(操作, Commit, 参数)，见 commit_actions

    def __init__(self, runner: AsyncRunner, repo: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._runner = runner
        self._repo = repo
        self._alive = True
        self._snap: Snapshot | None = None
        self._fp: str | None = None             # 引用指纹：没变就不重新加载提交图
        self._scope = gitcore.SCOPE_ALL         # 默认显示所有本地 / 远端分支和标签；"ref:完整引用名" = 只看这个分支
        self._layout = GraphLayout()
        self._gen = 0                           # 加载序号：只接受最新一次的结果
        self._task: int | None = None
        self._loading = False
        self._files: LruCache[str, list[CommitFile]] = LruCache(FILES_CACHE_MAX)
        self._expanded: set[str] = set()        # 展开着的提交
        self._files_loading: set[str] = set()
        self._sel: tuple[str, str | None] | None = None    # 选中的 (提交 id, 文件路径或 None)
        self._last_toggle = ("", 0.0)
        self._stat_oid = ""                     # 正在后台读行数统计的提交
        self._stat_task: int | None = None
        self._stat_timer = QTimer(self)
        self._stat_timer.setSingleShot(True)
        self._stat_timer.setInterval(STAT_DELAY_MS)
        self._stat_timer.timeout.connect(self._load_stat)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        hdr, _, hl = section_header("图形")
        self.scope_btn = QToolButton()
        self.scope_btn.setObjectName("scopeButton")
        self.scope_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.scope_btn.setToolTip("提交图显示哪些分支：全部分支，或只看某一个分支（随时可以换）\n"
                                  "左上角切换分支后，这里自动跟到新分支")
        self.scope_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.scope_menu = QMenu(self.scope_btn)
        self.scope_menu.setObjectName("branchMenu")
        self.scope_menu.aboutToShow.connect(self._rebuild_scope_menu)
        self.scope_btn.setMenu(self.scope_menu)
        self._update_scope_button()
        hl.addWidget(self.scope_btn)
        lay.addWidget(hdr)
        self.model = CommitModel(self)
        self.view = GraphView()
        self.view.setModel(self.model)
        lay.addWidget(self.view)

        self.view.selectionModel().currentChanged.connect(self._on_current)
        self.view.clicked.connect(self._on_clicked)
        self.view.expandRequested.connect(self._on_expand_requested)
        self.view.tipShown.connect(self._on_tip_shown)
        self.view.customContextMenuRequested.connect(self._menu)
        self.model.moreRequested.connect(self.load_more)

    # ================================================================ 对外接口
    @property
    def scope(self) -> str:
        return self._scope

    def set_snapshot(self, snap: Snapshot, force: bool = False) -> bool:
        """项目状态刷新了。引用有变化（或 force）就重新加载提交图；返回是否重新加载了。"""
        prev = self._snap
        first = prev is None
        self._snap = snap
        self.model.head_oid = snap.status.head_oid
        self.view.viewport().update()
        branch = snap.status.branch
        if (prev is not None and branch and branch != prev.status.branch
                and f"refs/heads/{branch}" in snap.refs):
            # 切换了分支（左上角或别处）：提交图跟到新分支
            self._set_scope(f"ref:refs/heads/{branch}")
            force = True
        elif self._scope.startswith("ref:") and self._scope[4:] not in snap.refs:
            # “只看”的那个分支已经被删掉了：回到全部分支，免得提交图一直报错
            gone = _short_ref(self._scope[4:])
            self._set_scope(gitcore.SCOPE_ALL)
            self.infoRequested.emit(colored(f"分支 {html.escape(gone)} 已不存在，已切回“全部分支”。", theme.TEXT_DIM))
            force = True
        if force or first or snap.fingerprint != self._fp:
            self._fp = snap.fingerprint
            self._reload()
            return True
        return False

    def choose_branch(self, value: str) -> None:
        """只看某个分支：gitcore.SCOPE_ALL（回到全部分支），或要单独查看的分支的完整引用名。"""
        self._set_scope(value if value == gitcore.SCOPE_ALL else "ref:" + value)
        if self._snap is not None:
            self._reload()

    def commit_count(self) -> int:
        """已经加载的提交数（不含展开出来的文件行）。"""
        return sum(1 for it in self.model.list.items if isinstance(it, Row))

    @property
    def loading(self) -> bool:
        return self._loading

    @property
    def has_more(self) -> bool:
        return self.model.more

    def load_more(self) -> None:
        """接着读下一页提交（滚到底部时自动调用）。"""
        if self._loading or self._snap is None or not self.model.more:
            return
        self._cancel_task()
        self._loading = True
        gen = self._gen
        snap, repo, scope, skip = self._snap, self._repo, self._scope, self.commit_count()
        self._task = self._runner.submit(
            lambda: gitcore.get_log(repo, snap, scope, skip, gitcore.LOG_PAGE),
            lambda r: self._on_log(gen, r, False),
            lambda e: self._on_log_error(gen, e),
        )

    def expand(self, oid: str) -> None:
        """展开一个提交（文件列表没读过就先在后台读）。"""
        row = self.model.row_at(self.model.index_of(oid).row())
        if isinstance(row, Row) and not row.expanded:
            self._expand(row)

    def collapse(self, oid: str) -> None:
        row = self.model.row_at(self.model.index_of(oid).row())
        if isinstance(row, Row) and row.expanded:
            self._collapse(row)

    def is_expanded(self, oid: str) -> bool:
        return oid in self._expanded

    def selected_commit_oid(self) -> str | None:
        return self._sel[0] if self._sel else None

    def clear_selection(self) -> None:
        self._sel = None
        sm = self.view.selectionModel()
        sm.blockSignals(True)
        self.view.setCurrentIndex(QModelIndex())
        self.view.clearSelection()
        sm.blockSignals(False)
        self.view.viewport().update()

    def apply_font_size(self) -> None:
        """全局字号变了：按新的行高重新排版。"""
        self._update_scope_button()
        self.model.layoutChanged.emit()
        self.view.viewport().update()

    def dispose(self) -> None:
        self._alive = False
        self._cancel_task()
        self._stat_timer.stop()
        self._runner.cancel(self._stat_task)

    # ================================================================ 悬停提示里的行数统计
    def _on_tip_shown(self, idx: QModelIndex) -> None:
        """弹出了某个提交的悬停提示：还不知道它改了多少行，就等提示在这一行停一会儿再到后台读。
        鼠标扫过一串提交时不起 git 进程，也不会在移动中途因为补行数把提示框再排版一遍。换行就取消上一个。"""
        row = self.model.row_at(idx.row())
        oid = row.commit.oid if isinstance(row, Row) else ""
        if oid == self._stat_oid:       # 正在等 / 正在读的就是它
            return
        self._runner.cancel(self._stat_task)
        self._stat_task = None
        self._stat_oid = oid if oid and self.model.stats.peek(oid) is None else ""
        if self._stat_oid:
            self._stat_timer.start()
        else:
            self._stat_timer.stop()

    def _load_stat(self) -> None:
        oid, repo = self._stat_oid, self._repo
        if oid and self._alive:
            self._stat_task = self._runner.submit(lambda: gitcore.get_commit_stat(repo, oid),
                                                  lambda st: self._on_stat(oid, st),
                                                  lambda _e: self._on_stat(oid, None))

    def _on_stat(self, oid: str, stat: tuple[int, int] | None) -> None:
        if oid == self._stat_oid:
            self._stat_oid, self._stat_task = "", None
        if not self._alive or stat is None:     # 读不出来就不显示，不打扰
            return
        self.model.stats.put(oid, stat)
        self.view.refresh_tip()

    # ================================================================ 加载提交图
    def _set_scope(self, scope: str) -> None:
        self._scope = scope
        self._update_scope_button()
        self.scopeChanged.emit(scope)

    def _update_scope_button(self) -> None:
        if self._scope.startswith("ref:"):
            ref = self._scope[4:]
            icon = theme.CLOUD if ref.startswith("refs/remotes/") else "⎇"
            text = f"{icon} {_short_ref(ref)}"
        else:
            text = "全部分支"
        self.scope_btn.setFont(theme.with_icon_font(QApplication.font()))     # 远端分支前面的云朵图标
        self.scope_btn.setText(text + " ▾")

    def _rebuild_scope_menu(self) -> None:
        """右上角的分支菜单：全部分支 + 所有本地 / 远端分支，正在显示的那一项打勾高亮。"""
        m = self.scope_menu
        style_branch_menu(m)
        m.clear()
        self._add_scope_item("★  全部分支（本地 + 远端 + 标签）", gitcore.SCOPE_ALL)
        refs = self._snap.refs if self._snap else {}
        head = f"refs/heads/{self._snap.status.branch}" if self._snap and self._snap.status.branch else ""
        local = sorted((r for r in refs if r.startswith("refs/heads/")), key=lambda r: (r != head, r.lower()))
        remote = sorted((r for r in refs if r.startswith("refs/remotes/") and not r.endswith("/HEAD")), key=str.lower)
        for title, group, icon in (("── 本地分支 ──", local, "⎇"), ("── 远端分支 ──", remote, theme.CLOUD)):
            if group:
                m.addSeparator()
                m.addAction(title).setEnabled(False)
                for r in group:
                    self._add_scope_item(f"{icon}  {_short_ref(r)}", r)

    def _add_scope_item(self, text: str, value: str) -> None:
        act = self.scope_menu.addAction(text)
        act.setCheckable(True)
        act.setChecked(self._scope == (value if value == gitcore.SCOPE_ALL else "ref:" + value))
        act.triggered.connect(lambda _=False, v=value: self.choose_branch(v))

    def _cancel_task(self) -> None:
        if self._task is not None:
            self._runner.cancel(self._task)
            self._task = None

    def _reload(self) -> None:
        snap = self._snap
        if snap is None:
            return
        self._cancel_task()
        self._gen += 1
        gen = self._gen
        self._loading = True
        repo, scope = self._repo, self._scope
        self._task = self._runner.submit(
            lambda: gitcore.get_log(repo, snap, scope, 0, gitcore.LOG_PAGE),
            lambda r: self._on_log(gen, r, True),
            lambda e: self._on_log_error(gen, e),
        )

    def _expanded_files(self) -> dict[str, list[CommitFile]]:
        out = {}
        for oid in self._expanded:
            files = self._files.peek(oid)
            if files is not None:
                out[oid] = files
        return out

    def _on_log(self, gen: int, commits: list[Commit], reset: bool) -> None:
        if not self._alive or gen != self._gen:
            return
        self._task = None
        self._loading = False
        more = len(commits) >= gitcore.LOG_PAGE
        if not reset:
            rows = [Row(c, self._layout.add(c.oid, c.parents)) for c in commits]
            self.model.append(rows, more, self._expanded_files())
            return
        scroll = self.view.verticalScrollBar().value()
        self._layout = GraphLayout()
        rows = [Row(c, self._layout.add(c.oid, c.parents)) for c in commits]
        self.model.reset(rows, self._snap.status.head_oid if self._snap else "", more, self._expanded_files())
        if self._sel:                           # 刷新后选回原来选中的提交 / 文件
            oid, path = self._sel
            idx = self.model.file_index(oid, path) if path else QModelIndex()
            if not idx.isValid():
                idx = self.model.index_of(oid)
            if idx.isValid():
                sm = self.view.selectionModel()
                sm.blockSignals(True)
                self.view.setCurrentIndex(idx)
                sm.blockSignals(False)
                self.view.viewport().update()
        QTimer.singleShot(0, lambda: self.view.verticalScrollBar().setValue(scroll))

    def _on_log_error(self, gen: int, err: BaseException) -> None:
        if not self._alive or gen != self._gen:
            return
        self._task = None
        self._loading = False
        self.model.more = False
        self.loadFailed.emit(str(err))

    # ================================================================ 选中 / 点击 / 右键
    def _on_current(self, cur: QModelIndex, _prev: QModelIndex) -> None:
        item = self.model.row_at(cur.row()) if cur.isValid() else None
        if isinstance(item, FileRow):
            self._sel = (item.parent.commit.oid, item.file.path)
            self.commitSelected.emit(item.parent.commit)
        elif isinstance(item, Row):
            self._sel = (item.commit.oid, None)
            self.commitSelected.emit(item.commit)

    def _on_clicked(self, index: QModelIndex) -> None:
        item = self.model.row_at(index.row())
        if isinstance(item, FileRow):           # 点文件：打开它的 diff（已经开着就切过去）
            self.fileOpenRequested.emit(item.parent.commit, item.file)
            return
        if not isinstance(item, Row):
            return
        oid, now = item.commit.oid, time.monotonic()
        last_oid, last_t = self._last_toggle
        if oid == last_oid and now - last_t < QApplication.doubleClickInterval() / 1000.0:
            return                              # 双击的第二下：不要再切换一次
        self._last_toggle = (oid, now)
        self._toggle(item, 0)

    def _on_expand_requested(self, index: QModelIndex, mode: int) -> None:
        item = self.model.row_at(index.row())
        if isinstance(item, FileRow):
            if mode == -1:                      # 在文件上按 ←：收起所属提交并回到提交行
                self._collapse(item.parent, select_commit=True)
            elif mode == 0:                     # 回车：打开这个文件
                self.fileOpenRequested.emit(item.parent.commit, item.file)
        elif isinstance(item, Row):
            self._toggle(item, mode)

    def _menu(self, pos: QPoint) -> None:
        idx = self.view.indexAt(pos)
        item = self.model.row_at(idx.row()) if idx.isValid() else None
        if item is None:
            return
        menu = QMenu(self)
        clipboard = QGuiApplication.clipboard()
        if isinstance(item, FileRow):
            a_hist = menu.addAction("查看文件历史")
            a_copy = menu.addAction("复制路径")
            chosen = menu.exec(self.view.viewport().mapToGlobal(pos))
            if chosen == a_hist:
                self.historyRequested.emit(item.file.path)
            elif chosen == a_copy:
                clipboard.setText(item.file.path)
        else:
            a_id = menu.addAction("复制提交 ID")
            a_subject = menu.addAction("复制提交说明")
            menu.addSeparator()
            ops = {}
            reset_menu: QMenu | None = None
            for op, arg, text in self.commit_actions(item.commit):
                if op == "-":
                    menu.addSeparator()
                    continue
                target = menu
                if op.startswith("reset-"):
                    if reset_menu is None:
                        reset_menu = menu.addMenu("把当前分支重置到这里")
                    target = reset_menu
                ops[target.addAction(text)] = (op, arg)
            chosen = menu.exec(self.view.viewport().mapToGlobal(pos))
            if chosen == a_id:
                clipboard.setText(item.commit.oid)
            elif chosen == a_subject:
                clipboard.setText(item.commit.subject)
            elif chosen in ops:
                op, arg = ops[chosen]
                self.commitActionRequested.emit(op, item.commit, arg)

    @staticmethod
    def commit_actions(c: Commit) -> list[tuple[str, str, str]]:
        """提交行右键菜单里的写操作：[(操作, 参数, 显示文字)]；操作为 "-" 表示分隔线。"""
        res = [(("switch", r.name, f"切换到分支 {r.name}")) for r in c.refs if r.kind == "local" and not r.is_head]
        if res:
            res.append(("-", "", ""))
        res += [("branch", "", "在此新建分支…"), ("tag", "", "在此新建标签…"),
                ("checkout", "", "检出此提交（HEAD 分离）…"), ("-", "", ""),
                ("cherry-pick", "", "拣选到当前分支（cherry-pick）…"), ("revert", "", "撤销此提交（revert）…"),
                ("reset-soft", "", "--soft：保留改动并暂存"), ("reset-mixed", "", "--mixed：保留改动，不暂存"),
                ("reset-hard", "", "--hard：丢掉所有改动…")]
        return res

    # ================================================================ 展开 / 收起提交
    def _toggle(self, row: Row, mode: int) -> None:
        """mode：1 展开，-1 收起，0 切换。"""
        want = (not row.expanded) if mode == 0 else (mode == 1)
        if want == row.expanded:
            return
        if want:
            self._expand(row)
        else:
            self._collapse(row)

    def _expand(self, row: Row) -> None:
        oid = row.commit.oid
        files = self._files.get(oid)
        if files is not None:
            self._apply_expand(row.commit, files)
            return
        if oid in self._files_loading:
            return
        self._files_loading.add(oid)
        self.infoRequested.emit("加载文件列表…")
        repo, commit = self._repo, row.commit
        self._runner.submit(lambda: gitcore.get_commit_files(repo, oid),
                            lambda fs: self._on_files_loaded(commit, fs),
                            lambda e: self._on_files_error(oid, e))

    def _on_files_loaded(self, commit: Commit, files: list[CommitFile]) -> None:
        self._files_loading.discard(commit.oid)
        if not self._alive:
            return
        self._files.put(commit.oid, files, keep=self._expanded)
        self.filesLoaded.emit(commit)
        self._apply_expand(commit, files)

    def _on_files_error(self, oid: str, err: BaseException) -> None:
        self._files_loading.discard(oid)
        if self._alive:
            self.infoRequested.emit(colored(f"出错了：{html.escape(str(err))}", theme.ERROR))

    def _apply_expand(self, commit: Commit, files: list[CommitFile]) -> None:
        oid = commit.oid
        if not self.model.index_of(oid).isValid():
            return
        self.model.expand(oid, files)
        self._expanded.add(oid)
        if not files:
            self.infoRequested.emit(commit_info_html(commit) + "<br>"
                                    + colored("这个提交没有文件改动。", theme.TEXT_DIM))
            return
        # 展开后让文件清单露出来；文件多到一屏放不下就不滚动，免得提交行被推出视口、停在清单中间
        idx = self.model.index_of(oid)
        last = self.model.index(idx.row() + len(files), 0)
        if self.view.visualRect(last).bottom() - self.view.visualRect(idx).top() < self.view.viewport().height():
            self.view.scrollTo(last, QAbstractItemView.ScrollHint.EnsureVisible)

    def _collapse(self, row: Row, select_commit: bool = False) -> None:
        oid = row.commit.oid
        in_files = self._sel is not None and self._sel[0] == oid and self._sel[1] is not None
        self.model.collapse(oid)
        self._expanded.discard(oid)
        if in_files or select_commit:           # 选中的文件行被收起了：选回提交行
            idx = self.model.index_of(oid)
            if idx.isValid():
                self.view.setCurrentIndex(idx)
