"""零散的界面部件：搜索框、文档标签页的重读规则、diff 视图、状态行、提交图的悬停提示。"""
import os
import re
import unittest
from unittest import mock

import support
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QEnterEvent, QFontMetrics, QKeyEvent, QMouseEvent, QTextDocument
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QSplitter, QToolTip, QWidget
from support import TempDir, write

from ggit import fileutil, gitcore, theme, ui_docs
from ggit.async_runner import AsyncRunner
from ggit.gitcore import Commit, Ref, RepoStatus, Snapshot
from ggit.graph import GraphRow
from ggit.items import Row
from ggit.options import ViewOptions
from ggit.ui_dialogs import PickerDialog
from ggit.ui_diff import MODE_SPLIT, RELAYOUT_MS, DiffDocument
from ggit.ui_docs import CloseButton, DocArea
from ggit.ui_files import FileDocument
from ggit.ui_graph import (
    TIP_GAP,
    TIP_GRACE_MS,
    TOOLTIP_BODY_LINES,
    TOOLTIP_MAX_H,
    TOOLTIP_MAX_W,
    CommitModel,
    CommitTip,
    GraphView,
    row_refs,
)
from ggit.ui_status import ProjectStatusBar


def use_theme(case: support.QtTestCase) -> None:
    """套上程序的样式表（提示框的边框、内边距、滚动条宽度都来自它），测试完恢复。"""
    old = case.app.styleSheet()
    case.app.setStyleSheet(theme.stylesheet())
    case.addCleanup(case.app.setStyleSheet, old)


class PickerDialogTest(support.QtTestCase):
    def setUp(self):
        self.items = [(f"file{i}.txt", i) for i in range(1000)]
        self.dlg = PickerDialog("t", self.items)
        self.addCleanup(self.dlg.deleteLater)

    def shown(self):
        return [self.dlg.list.item(i).text() for i in range(self.dlg.list.count())]

    def expected(self, text):
        tokens = text.lower().split()
        return [d for d, _ in self.items if all(t in d.lower() for t in tokens)]

    def test_too_many_matches_shows_hint(self):
        self.assertEqual(self.dlg.list.count(), PickerDialog.MAX_SHOWN)
        self.assertEqual(self.dlg.match_count, 1000)
        self.assertFalse(self.dlg.hint.isHidden())
        self.assertIn("1000", self.dlg.hint.text())

    def test_incremental_filtering_matches_full_scan(self):
        for text in ("file1", "file12", "file12 ", "file12 9", "FILE", "file1 9", "zzz", ""):
            self.dlg.edit.setText(text)
            self.assertEqual(self.dlg.match_count, len(self.expected(text)), text)
            self.assertEqual(self.shown(), self.expected(text)[:PickerDialog.MAX_SHOWN], text)

    def test_no_match_hint(self):
        self.dlg.edit.setText("zzz")
        self.assertEqual(self.dlg.list.count(), 0)
        self.assertFalse(self.dlg.hint.isHidden())
        self.assertIn("没有匹配", self.dlg.hint.text())

    def test_enter_accepts(self):
        self.dlg.edit.setText("file999")
        QTest.keyClick(self.dlg.edit, Qt.Key.Key_Return)
        self.assertEqual(self.dlg.value, 999)
        self.assertEqual(self.dlg.result(), QDialog.DialogCode.Accepted)


class DocAreaTest(support.QtTestCase):
    def setUp(self):
        self.runner = AsyncRunner()
        self.addCleanup(self.runner.shutdown)
        self.area = DocArea(self.runner, ViewOptions(), FileDocument, "empty")
        self.addCleanup(self.area.deleteLater)
        self.tmp = TempDir()
        self.addCleanup(self.tmp.cleanup)
        write(self.tmp.path, "x.txt", "hello\n")
        self.calls = []

    def read(self, _opts):
        self.calls.append(1)
        return fileutil.read_text_file(self.tmp.sub("x.txt"))

    def open(self, kind):
        return self.area.open_doc("k", "x", "x", kind, self.read, "")

    def test_reopen_right_after_load_does_not_reload(self):
        doc = self.open("file")
        support.wait_until(lambda: doc.sig is not None)
        self.open("file")                       # 双击会连着打开两次：刚读完，不重读
        self.app.processEvents()
        self.assertEqual(len(self.calls), 1)

    def test_reopen_later_reloads_disk_files_only(self):
        old = ui_docs.RELOAD_GAP
        ui_docs.RELOAD_GAP = 0
        self.addCleanup(setattr, ui_docs, "RELOAD_GAP", old)
        doc = self.open("file")
        support.wait_until(lambda: doc.sig is not None)
        self.open("file")                       # 磁盘上的文件可能变了：重读
        support.wait_until(lambda: len(self.calls) == 2)
        self.area.close_all()
        doc = self.open("commit")
        support.wait_until(lambda: doc.sig is not None)
        self.open("commit")                     # 提交里的文件永远不变：不重读
        self.app.processEvents()
        self.assertEqual(len(self.calls), 3)


    def test_close_icon_is_colored_on_the_current_tab(self):
        self.area.show()
        for key in "abc":
            self.area.open_doc(key, key, key, "file", self.read, "")
        bar = self.area.tabbar

        def button(i) -> CloseButton:
            btn = bar.tabButton(i, bar.ButtonPosition.RightSide).findChild(CloseButton)
            assert btn is not None
            return btn

        def colored():
            return [button(i).colored() for i in range(bar.count())]
        self.assertEqual(colored(), [False, False, True])
        bar.setCurrentIndex(0)
        self.assertEqual(colored(), [True, False, False])
        bar.moveTab(0, 2)                       # 拖动换了位置
        self.assertEqual(colored(), [False, False, True])
        self.area.show_note("x")                # 正文区不是任何标签的内容
        self.assertEqual(colored(), [False, False, False])
        self.area.close_current()
        button(1).click()
        self.assertEqual(([bar.tabText(i) for i in range(bar.count())], colored()), (["b", "a"], [False, True]))


class EditFileTest(support.QtTestCase):
    """编辑、保存、外部修改：DocArea + FileDocument 一起测，磁盘上是真实文件。"""

    def setUp(self):
        self.runner = AsyncRunner()
        self.addCleanup(self.runner.shutdown)
        self.tmp = TempDir()
        self.addCleanup(self.tmp.cleanup)
        self.path = self.tmp.sub("x.txt")
        self.disk(b"one\r\ntwo\r\n")
        self.area = DocArea(self.runner, ViewOptions(), FileDocument, "empty")
        self.addCleanup(self.area.deleteLater)
        self.asked: list[tuple] = []
        self.answer = ""
        self.area.ask_unsaved = self.ask
        self.area.ask_conflict = self.ask
        self.area.show_error = lambda *a: self.asked.append(a[1:])
        self.area.resize(600, 300)
        self.area.show()
        self.doc = self.area.open_doc("k", "x.txt", "x.txt", "file",
                                      lambda o: fileutil.read_text_file(self.path, o.encoding), "")
        view = self.doc.view
        assert isinstance(view, FileDocument)
        self.view = view
        self.edit = self.view.view
        support.wait_until(lambda: self.doc.sig is not None)

    def ask(self, *args):
        self.asked.append(args[1:])
        return self.answer

    def disk(self, data=None):
        if data is None:
            with open(self.path, "rb") as f:
                return f.read()
        with open(self.path, "wb") as f:
            f.write(data)

    def refresh(self):
        self.area.reload_all()
        support.wait_until(lambda: self.doc.task_id is None)

    def type(self, text):
        QTest.keyClicks(self.edit, text)

    def text(self):
        return "\n".join(self.edit.lines())

    def test_edit_and_save(self):
        self.assertEqual(self.text(), "one\ntwo\n")
        self.edit.undo()
        self.assertEqual(self.text(), "one\ntwo\n")         # 载入的内容不会被撤销掉
        self.type("X")
        self.assertEqual(self.area.tabbar.tabText(0), "● x.txt")
        self.edit.undo()
        self.assertEqual(self.area.tabbar.tabText(0), "x.txt")     # 撤销回原样：不算有修改
        self.type("X")
        QTest.keyClick(self.edit, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
        QTest.keyClick(self.edit, Qt.Key.Key_Tab)
        self.assertTrue(self.area.save_current())
        self.assertEqual(self.disk(), b"X\r\n    one\r\ntwo\r\n")
        self.assertEqual(self.area.tabbar.tabText(0), "x.txt")
        self.refresh()                                           # 保存后的自动刷新不重绘：光标、撤销都还在
        self.assertEqual(self.edit.textCursor().position(), 6)
        self.assertTrue(self.edit.document().isUndoAvailable())
        self.disk(b"one\r\ntwo\r\n")                            # 外部又改回最初的内容：也要认出来
        self.refresh()
        self.assertEqual(self.text(), "one\ntwo\n")

    def test_external_change_without_edits_reloads(self):
        self.disk(b"new\r\n")
        self.refresh()
        self.assertEqual(self.text(), "new\n")
        self.assertTrue(self.view.notice.isHidden())

    def test_external_change_with_edits_asks(self):
        self.type("X")
        self.disk(b"other\r\n")
        self.refresh()
        self.assertEqual(self.text(), "Xone\ntwo\n")
        self.assertFalse(self.view.notice.isHidden())
        self.assertFalse(self.area.save_current())              # 没选之前直接保存：弹窗，取消
        self.assertEqual(self.disk(), b"other\r\n")
        self.view.keep_btn.click()
        self.assertTrue(self.view.notice.isHidden())
        self.assertTrue(self.area.save_current())               # 选过“保留我的”：不再问
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(self.disk(), b"Xone\r\ntwo\r\n")

        self.type("Y")
        self.disk(b"third\r\n")
        self.refresh()
        self.view.reload_btn.click()
        support.wait_until(lambda: self.text() == "third\n")
        self.assertFalse(self.view.is_modified())
        self.assertTrue(self.view.notice.isHidden())

    def test_notice_clears_when_disk_goes_back_or_matches(self):
        self.type("X")
        self.disk(b"other\r\n")
        self.refresh()
        self.disk(b"one\r\ntwo\r\n")
        self.refresh()
        self.assertTrue(self.view.notice.isHidden())
        self.assertTrue(self.view.is_modified())
        self.disk(b"Xone\r\ntwo\r\n")                          # 外部改成了和我一样
        self.refresh()
        self.assertFalse(self.view.is_modified())
        self.assertEqual(self.area.tabbar.tabText(0), "x.txt")

    def test_conflict_found_only_when_saving(self):
        self.type("X")
        self.disk(b"other\r\n")
        self.answer = "reload"
        self.assertFalse(self.area.save_current())
        support.wait_until(lambda: self.text() == "other\n")
        self.type("Z")
        self.disk(b"again\r\n")
        self.answer = "overwrite"
        self.assertTrue(self.area.save_current())
        self.assertEqual(self.disk(), b"oZther\r\n")         # 重新载入后光标还在原来的位置

    def test_deleted_file_can_be_recreated(self):
        self.type("X")
        os.remove(self.path)
        self.refresh()
        self.assertIn("已被删除", self.view.notice_text.text())
        self.assertEqual(self.text(), "Xone\ntwo\n")
        self.assertTrue(self.area.save_current())
        self.assertEqual(self.disk(), b"Xone\r\ntwo\r\n")

    def test_close_asks_when_unsaved(self):
        self.type("X")
        self.area.close_current()                               # 取消：不关
        self.area.close_all()
        self.assertEqual((self.area.count(), len(self.asked)), (1, 2))
        self.answer = "save"
        self.area.close_current()
        self.assertEqual(self.area.count(), 0)
        self.assertEqual(self.disk(), b"Xone\r\ntwo\r\n")

    def test_failed_save_keeps_edits(self):
        self.type("X")
        with mock.patch.object(fileutil, "_replace", side_effect=PermissionError("占用")):
            self.assertFalse(self.area.save_current())
        self.assertIn("占用", self.asked[0][1])
        self.assertTrue(self.view.is_modified())
        self.assertEqual(self.disk(), b"one\r\ntwo\r\n")

    def test_font_wrap_and_encoding_keep_edits(self):
        self.type("X")
        self.view.apply_font_size(14)
        self.view.set_wrap(True)
        self.area.options.encoding = gitcore.ENC_GBK
        self.refresh()
        self.assertEqual(self.text(), "Xone\ntwo\n")
        self.assertTrue(self.view.is_modified())

    def test_readonly_file_cannot_be_edited(self):
        self.disk(b"a\r\nb\n")
        self.refresh()
        self.type("X")
        self.assertEqual(self.text(), "a\nb\n")
        self.assertIn("只读", self.view.info.text())
        self.disk("a\u00a0b\u2028c\n".encode())                  # 不间断空格、行分隔符：原样保留
        self.refresh()
        self.type("X")
        self.assertTrue(self.area.save_current())
        self.assertEqual(self.disk(), "Xa\u00a0b\u2028c\n".encode())


class DiffDocumentTest(support.QtTestCase):
    def test_truncated_diff_shows_note_in_both_modes(self):
        old = gitcore.MAX_DIFF_PARSE_LINES
        gitcore.MAX_DIFF_PARSE_LINES = 5
        try:
            fd = gitcore.parse_diff(b"@@ -1,1 +1,9 @@\n" + b"+x\n" * 9)
        finally:
            gitcore.MAX_DIFF_PARSE_LINES = old
        doc = DiffDocument()
        self.addCleanup(doc.deleteLater)
        doc.show()
        doc.set_diff(fd)
        self.assertEqual(doc.unified.document().lastBlock().text(), gitcore.TRUNCATED_NOTE)
        self.assertIn("已截断", doc.stats.text())
        doc.set_mode(MODE_SPLIT)
        self.assertEqual(doc.split.right.document().lastBlock().text(), gitcore.TRUNCATED_NOTE)
        self.assertEqual(doc.split.left.document().lastBlock().text(), gitcore.TRUNCATED_NOTE)


class WrapTest(support.QtTestCase):
    """自动换行：滚动条按显示行计数，改动位置、左右对齐、滚动位置都要跟着换算。"""

    def setUp(self):
        rows = []
        for i in range(60):
            rows += [f" ctx {i}", f"-old {i}", f"+new {i} " + "长行 word " * (40 if i % 2 else 1)]
        rows.append("-" + "gone " * 100)
        self.fd = gitcore.parse_diff(("@@ -1,121 +1,120 @@\n" + "\n".join(rows) + "\n").encode())
        self.doc = DiffDocument()
        self.addCleanup(self.doc.deleteLater)
        self.doc.resize(700, 400)
        self.doc.set_wrap(True)
        self.doc.show()

    def assert_aligned(self):
        left, right = self.doc.split.left, self.doc.split.right
        n = left.blockCount()
        self.assertEqual(n, right.blockCount())
        self.assertEqual([left.first_line(i) for i in range(n)], [right.first_line(i) for i in range(n)])
        self.assertEqual(left.last_line(n - 1), right.last_line(n - 1))
        self.assertEqual(left.verticalScrollBar().maximum(), right.verticalScrollBar().maximum())
        self.assertEqual(left.top_row(), right.top_row())

    def test_unified_markers_and_navigation(self):
        self.doc.set_diff(self.fd)
        view = self.doc.unified
        self.assertEqual(view.horizontalScrollBar().maximum(), 0)
        self.assertGreater(view.last_line(view.blockCount() - 1), view.blockCount())
        self.assertEqual(view.nav.starts, [view.first_line(g[0]) for g in view._groups])
        for _ in range(30):
            self.doc.goto_change()
        assert view.nav.cur is not None
        row = view._groups[view.nav.cur][0]
        self.assertLessEqual(view.top_row(), row)
        self.assertLessEqual(view.first_line(row), view.bar.value() + view.bar.pageStep())

    def test_split_stays_aligned_after_resize_and_toggle(self):
        self.doc.set_mode(MODE_SPLIT)
        self.doc.set_diff(self.fd)
        self.assert_aligned()
        right = self.doc.split.right
        self.assertGreater(right.last_line(right.blockCount() - 1), right.blockCount())
        self.doc.split.bar.setValue(right.first_line(40))
        for width in (1000, 500):
            self.doc.resize(width, 400)
            QTest.qWait(RELAYOUT_MS * 4)
            self.assert_aligned()
            self.assertEqual(right.top_row(), 40)
        self.doc.set_wrap(False)
        self.assert_aligned()
        self.assertEqual(right.top_row(), 40)
        self.assertEqual(right.last_line(right.blockCount() - 1), right.blockCount() - 1)
        self.assertNotIn("\u2028", self.doc.split.left.document().toRawText())
        self.doc.set_wrap(True)
        self.assert_aligned()
        self.assertEqual(right.top_row(), 40)

    def test_copy_skips_padding(self):
        self.doc.set_mode(MODE_SPLIT)
        self.doc.set_diff(self.fd)
        left = self.doc.split.left
        self.assertIn("\u2028", left.document().toRawText())
        left.selectAll()
        lines = left.createMimeDataFromSelection().text().split("\n")
        self.assertEqual(len(lines), left.blockCount())


class StatusBarTest(support.QtTestCase):
    def test_snapshot_and_error(self):
        bar = ProjectStatusBar()
        self.addCleanup(bar.deleteLater)
        st = RepoStatus(head_oid="a" * 40, branch="main", upstream="origin/main", ahead=2, behind=1)
        refs = {"refs/heads/main": "a" * 40, "refs/remotes/origin/main": "b" * 40,
                "refs/remotes/origin/HEAD": "b" * 40}
        bar.show_snapshot(Snapshot(st, refs, "fp"), "repo", "/path/repo")
        self.assertEqual(bar.branch_btn.text(), "⎇ main ▾")
        self.assertIn("↑ 2", bar.sync_badge.text())
        self.assertIn("↓ 1", bar.sync_badge.text())
        self.assertIn("→ origin/main", bar.meta.text())
        self.assertIn("本地 1 · 远端 1", bar.meta.text())
        bar.show_error("boom <b>")
        self.assertIn("读取失败", bar.sync_badge.text())
        self.assertIn("boom &lt;b&gt;", bar.meta.text())


class CommitTooltipTest(support.QtTestCase):
    def tooltip(self, commit, stat=None):
        model = CommitModel()
        self.addCleanup(model.deleteLater)
        model.reset([Row(commit, GraphRow(col=0, color=0))], head_oid="", more=False)
        if stat is not None:
            model.stats.put(commit.oid, stat)
        return model.data(model.index(0, 0), Qt.ItemDataRole.ToolTipRole)

    def test_line_stat_after_time(self):
        """读到行数统计后，第一行时间后面显示增删了多少行（绿色 / 红色）；没读到就不显示。"""
        c = Commit("1" * 40, [], "alice", 1000, [], "标题")
        self.assertNotIn("+12", self.tooltip(c))
        doc = self.doc(self.tooltip(c, (12, 3)))     # 文档要留着：光标不会让它活下来
        first = doc.find("alice").block().text()
        self.assertTrue(first.endswith("+12 −3"), first)
        self.assertEqual(self.color_of(self.tooltip(c, (12, 3)), "+12"), theme.ADDED)
        self.assertEqual(self.color_of(self.tooltip(c, (12, 3)), "−3"), theme.DELETED)

    @staticmethod
    def width_of(tip):
        """提示框按内容定的宽度（外面那个表格的 width）。"""
        m = re.search(r"<table width=(\d+)", tip)
        assert m is not None, tip
        return int(m.group(1))

    @staticmethod
    def doc(tip):
        doc = QTextDocument()
        doc.setDefaultFont(QToolTip.font())
        doc.setHtml(tip)
        doc.size()                              # 排一次版，才能查每段折成了几行
        return doc

    def color_of(self, tip, text):
        doc = self.doc(tip)                     # 文档要留着：光标不会让它活下来
        return doc.find(text).charFormat().foreground().color().name()

    def test_single_line_message(self):
        tip = self.tooltip(Commit("1" * 40, [], "alice", 1000, [], "只有标题"))
        self.assertIn("只有标题", tip)
        self.assertEqual(self.color_of(tip, "alice"), theme.TIP_LINK)       # 作者、提交 id 用链接色
        self.assertEqual(self.color_of(tip, "1111111"), theme.TIP_LINK)

    def test_title_not_bold(self):
        """标题和正文同一种字体、常规字重，只是颜色亮一点。"""
        doc = self.doc(self.tooltip(Commit("1" * 40, [], "alice", 1000, [], "只有标题")))
        fmt = doc.find("只有标题").charFormat()
        self.assertEqual(fmt.fontWeight(), 400)
        self.assertEqual(fmt.foreground().color().name(), theme.TIP_TITLE)

    def test_body_list_and_trailers(self):
        """“- ”开头的行排成列表，续行和它在同一格（悬挂缩进）；末尾的尾注变暗、邮箱用链接色；`代码` 换颜色。"""
        body = "说明 `code`\n\n- 第一项\n  续行\n- 第二项\n\nCo-Authored-By: Bob <bob@x.org>"
        doc = self.doc(self.tooltip(Commit("1" * 40, [], "alice", 1000, [], "标题", body)))
        first, cont = doc.find("第一项"), doc.find("续行")
        table = first.currentTable()
        self.assertEqual(table.cellAt(first).column(), 1)                  # 第 0 列是项目符号
        self.assertEqual(table.cellAt(cont), table.cellAt(first))
        self.assertEqual(table.cellAt(doc.find("第二项")).row(), 1)
        self.assertEqual(doc.find("Co-Authored-By").charFormat().foreground().color().name(), theme.TIP_TEXT_DIM)
        self.assertEqual(doc.find("bob@x.org").charFormat().foreground().color().name(), theme.TIP_LINK)
        self.assertEqual(doc.find("code").charFormat().foreground().color().name(), theme.TIP_CODE)
        self.assertTrue(doc.find("`").isNull())                            # 反引号去掉了

    def test_synced_remote_collapses_to_icon(self):
        """提交行上：远端分支带云朵图标；和同名本地分支在同一个提交上时只画一朵云。"""
        refs = [Ref("main", "local", True), Ref("origin/main", "remote"), Ref("origin/dev", "remote")]
        self.assertEqual([(label, cloud) for label, _, _, cloud in row_refs(refs)],
                         [("◎ main", False), ("", True), ("origin/dev", True)])

    def test_width_follows_longest_line(self):
        line = "a much longer line in the commit message"
        tip = self.tooltip(Commit("1" * 40, [], "alice", 1000, [], "short", f"one\n{line}\ntwo"))
        self.assertGreaterEqual(self.width_of(tip), QFontMetrics(QToolTip.font()).horizontalAdvance(line))
        self.assertLess(self.width_of(tip), TOOLTIP_MAX_W)

    def test_width_capped(self):
        tip = self.tooltip(Commit("1" * 40, [], "alice", 1000, [], "标题", "word " * 300))
        self.assertEqual(self.width_of(tip), TOOLTIP_MAX_W)              # 再长的行在这个宽度内折行

    def test_refs_line_fits(self):
        """标题很短、引用很长：宽度要放得下引用标签那一行，不能把它挤成好几行。"""
        refs = [Ref("main", "local"), Ref("origin/feature/some-long-name", "remote"), Ref("v1.2.3", "tag")]
        doc = self.doc(self.tooltip(Commit("1" * 40, [], "alice", 1000, refs, "fix")))
        for name in ("main", "origin/feature/some-long-name", "v1.2.3"):
            self.assertFalse(doc.find(name).isNull(), name)
        self.assertEqual(doc.find("v1.2.3").block().layout().lineCount(), 1)

    def test_tip_label_not_squeezed(self):
        """真的弹出提示框：Qt 自己给富文本定的宽度会把长行压窄；按内容定宽后放得下最长的一行，也不出滚动条。"""
        use_theme(self)
        fm = QFontMetrics(QToolTip.font())
        words = ["word"]
        while fm.horizontalAdvance(" ".join([*words, "word"])) < TOOLTIP_MAX_W - 40:
            words.append("word")
        line = " ".join(words)
        tip = CommitTip()
        self.addCleanup(tip.deleteLater)
        tip.show_at(self.tooltip(Commit("1" * 40, [], "alice", 1000, [], "标题", line)), 0, 0)
        self.assertGreaterEqual(tip.label.contentsRect().width(), fm.horizontalAdvance(line))
        self.assertEqual(tip.area.verticalScrollBar().maximum(), 0)

    def test_long_tip_scrolls(self):
        """正文很长：提示框限高、框里出滚动条，文字不被滚动条挤窄。"""
        use_theme(self)
        tip = CommitTip()
        self.addCleanup(tip.deleteLater)
        body = "\n".join(f"line {i}" for i in range(300))
        tip.show_at(self.tooltip(Commit("1" * 40, [], "alice", 1000, [], "标题", body)), 0, 0)
        self.app.processEvents()
        self.assertLessEqual(tip.height(), tip.screen().availableGeometry().height() * TOOLTIP_MAX_H)
        bar = tip.area.verticalScrollBar()
        self.assertTrue(bar.isVisible())
        self.assertGreater(bar.maximum(), 0)
        self.assertGreaterEqual(tip.label.width(), tip.label.sizeHint().width())

    def test_copy_selection_with_ctrl_c(self):
        """鼠标在提示框里、选中了字：Ctrl+C 复制（提示框不抢焦点，按键发给主窗口里的控件也能复制）；移出去就不管了。"""
        tip = CommitTip()
        self.addCleanup(tip.deleteLater)
        html = self.tooltip(Commit("1" * 40, [], "alice", 1000, [], "标题一二三"))
        tip.show_at(html, 0, 0)
        tip.label.setSelection(self.doc(html).toPlainText().index("标题一二三"), 5)
        other = QWidget()
        self.addCleanup(other.deleteLater)
        clipboard = QApplication.clipboard()

        def ctrl_c():
            QApplication.sendEvent(other, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_C,
                                                    Qt.KeyboardModifier.ControlModifier))

        p = QPointF(5, 5)
        QApplication.sendEvent(tip, QEnterEvent(p, p, tip.mapToGlobal(p)))
        clipboard.setText("")
        ctrl_c()
        self.assertEqual(clipboard.text(), "标题一二三")
        QApplication.sendEvent(tip, QEvent(QEvent.Type.Leave))
        clipboard.setText("")
        ctrl_c()
        self.assertEqual(clipboard.text(), "")

    def test_body_capped(self):
        n = TOOLTIP_BODY_LINES
        body = "\n".join(f"line{i} <x>" for i in range(1, n + 11))
        tip = self.tooltip(Commit("1" * 40, [], "alice", 1000, [], "标题", body))
        self.assertIn(f"line{n} &lt;x&gt;", tip)                  # 正文按原样显示（转义过）
        self.assertNotIn(f"line{n + 1} ", tip)
        self.assertIn("还有 10 行", tip)
        self.assertLess(tip.index("标题"), tip.index("line1 "))    # 标题在正文前面


class GraphTooltipTest(support.QtTestCase):
    def make_view(self):
        """提交图在左、正文区在右，两个提交。"""
        splitter = QSplitter(Qt.Orientation.Horizontal)
        view = GraphView()
        model = CommitModel(view)
        view.setModel(model)
        content = QWidget()
        splitter.addWidget(view)
        splitter.addWidget(content)
        self.addCleanup(splitter.deleteLater)
        gr = GraphRow(col=0, color=0)
        c0 = Commit("1" * 40, [], "alice", 1000, [], "commit 1")
        c1 = Commit("2" * 40, [], "bob", 2000, [], "commit 2")
        model.reset([Row(c0, gr), Row(c1, gr)], head_oid=c0.oid, more=False)
        splitter.resize(600, 300)
        splitter.setSizes([250, 350])
        splitter.show()
        self.app.processEvents()
        return view, content

    @staticmethod
    def mouse(view, kind, y, x=50, button=Qt.MouseButton.NoButton):
        p = QPointF(x, y)
        QApplication.sendEvent(view.viewport(), QMouseEvent(kind, p, view.viewport().mapToGlobal(p), button,
                                                            button, Qt.KeyboardModifier.NoModifier))

    def test_tooltip_follows_rows(self):
        """提示框跟着鼠标所在的行换内容；贴在右边那一栏（正文区）的左侧、和行顶对齐，不挡提交图；按下鼠标就收起。"""
        view, content = self.make_view()
        row_h = view.sizeHintForRow(0)
        self.mouse(view, QEvent.Type.MouseMove, row_h // 2)
        self.assertTrue(view.tip.isVisible())
        self.assertIn("commit 1", view.tip.text())
        self.mouse(view, QEvent.Type.MouseMove, row_h + row_h // 2)
        self.assertIn("commit 2", view.tip.text())
        self.assertEqual(view.tip.x(), content.mapToGlobal(QPoint(0, 0)).x() + TIP_GAP)
        self.assertEqual(view.tip.y(), view.viewport().mapToGlobal(QPoint(0, row_h)).y())
        self.mouse(view, QEvent.Type.MouseButtonPress, row_h + row_h // 2, button=Qt.MouseButton.LeftButton)
        self.assertFalse(view.tip.isVisible())                  # 按下：提示消失

    def test_mouse_can_move_into_tip(self):
        """往右移向提示框时斜着经过下一行先不换（停下来才换）；离开提交图后留一会儿，
        移进提示框就一直留着，移出提示框才收起。"""
        view, _ = self.make_view()
        row_h = view.sizeHintForRow(0)
        self.mouse(view, QEvent.Type.MouseMove, row_h // 2)
        self.mouse(view, QEvent.Type.MouseMove, row_h + row_h // 2, x=120)     # 往右下斜着移到第 2 行
        self.assertIn("commit 1", view.tip.text())
        support.wait_until(lambda: "commit 2" in view.tip.text(), timeout=2)   # 在第 2 行停住：换过去

        QApplication.sendEvent(view.viewport(), QEvent(QEvent.Type.Leave))    # 移出提交图：先留着
        self.assertTrue(view.tip.isVisible())
        p = QPointF(5, 5)
        QApplication.sendEvent(view.tip, QEnterEvent(p, p, view.tip.mapToGlobal(p)))   # 移进提示框
        QTest.qWait(TIP_GRACE_MS * 2)
        self.assertTrue(view.tip.isVisible())
        self.assertIn("commit 2", view.tip.text())
        QApplication.sendEvent(view.tip, QEvent(QEvent.Type.Leave))           # 移出提示框：过一会儿收起
        support.wait_until(lambda: not view.tip.isVisible(), timeout=2)


if __name__ == "__main__":
    unittest.main()
