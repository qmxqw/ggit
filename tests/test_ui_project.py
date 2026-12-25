"""项目页面（ProjectView）和它的各个面板：刷新、提交图分页 / 展开、更改列表、文件历史、分支列表。

在 offscreen 平台上运行真实的界面，用一个临时仓库，只通过公开接口操作和检查。
"""
import os
import time
import unittest

import support
from PySide6.QtCore import QModelIndex, QRect, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QStyleOptionViewItem
from support import TempDir, commit, git, init_repo, write

from ggit import gitcore
from ggit.async_runner import AsyncRunner
from ggit.items import FileRow, Row
from ggit.options import ViewOptions
from ggit.ui_files import fmt_size
from ggit.ui_project import ProjectView


class ProjectViewTest(support.QtTestCase):
    tmp: TempDir
    repo: str
    oids: list[str]

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = TempDir()
        r = cls.repo = init_repo(cls.tmp.sub("repo"))
        cls.oids = []
        for i in range(7):
            write(r, "a.txt", f"v{i}\n")
            cls.oids.append(commit(r, f"commit {i}"))
        git(r, "branch", "feature")
        write(r, "a.txt", "work\n")             # 工作区：一个修改、一个未跟踪
        write(r, "new.txt", "untracked\n")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.runner = AsyncRunner()
        self.addCleanup(self.runner.shutdown)       # 清理按相反顺序执行：先关页面，再停后台线程
        self.view = self.make_view(self.repo)

    def make_view(self, repo):
        view = ProjectView(repo, "repo", self.runner, ViewOptions())
        view.resize(1100, 700)
        view.show()

        def close():
            view.dispose()
            view.close()
            view.deleteLater()

        self.addCleanup(close)
        return view

    def refreshed(self, view=None):
        view = view or self.view
        view.refresh(force=True)
        support.wait_until(lambda: view.snap is not None and not view.graph_panel.loading)
        return view

    def loaded_oids(self, view=None):
        items = (view or self.view).graph_panel.model.list.items
        return [it.commit.oid for it in items if isinstance(it, Row)]

    # ---------------------------------------------------------------- 刷新
    def test_refresh_fills_status_changes_and_graph(self):
        self.refreshed()
        self.assertEqual(self.view.changes.paths(), ["a.txt", "new.txt"])
        self.assertEqual(self.view.changes.title.text(), "更改  (2)")
        self.assertEqual(self.loaded_oids(), self.oids[::-1])
        self.assertIn("main", self.view.status.branch_btn.text())
        self.assertEqual(self.view.error, "")

    def test_graph_loads_all_pages(self):
        old = gitcore.LOG_PAGE
        gitcore.LOG_PAGE = 3
        self.addCleanup(setattr, gitcore, "LOG_PAGE", old)
        gp = self.refreshed().graph_panel
        while gp.has_more:                      # 滚到底部会自动接着读；这里手动读完
            gp.load_more()
            support.wait_until(lambda: not gp.loading)
        self.assertEqual(self.loaded_oids(), self.oids[::-1])     # 3 + 3 + 1，不重不漏

    def test_changes_title_when_list_is_cut(self):
        changes = [gitcore.FileChange(f"f{i}.txt", None, ".", "M", "M") for i in range(3)]
        self.view.changes.set_changes(changes, 10)
        self.assertEqual(self.view.changes.title.text(), "更改  (10，只列出前 3 个)")

    # ---------------------------------------------------------------- 提交图
    def test_expand_and_collapse_commit(self):
        gp = self.refreshed().graph_panel
        head = self.oids[-1]
        gp.expand(head)
        support.wait_until(lambda: gp.is_expanded(head))
        files = [it.file.path for it in gp.model.list.items if isinstance(it, FileRow)]
        self.assertEqual(files, ["a.txt"])
        gp.collapse(head)
        self.assertFalse(gp.is_expanded(head))
        self.assertFalse(any(isinstance(it, FileRow) for it in gp.model.list.items))

    def test_expand_many_files_does_not_jump(self):
        r = init_repo(self.tmp.sub("many"))
        for i in range(80):
            write(r, f"f{i:02}.txt", "x\n")
        big = commit(r, "many files")
        gp = self.refreshed(self.make_view(r)).graph_panel
        bar = gp.view.verticalScrollBar()
        gp.expand(big)
        support.wait_until(lambda: gp.is_expanded(big))
        self.assertGreater(bar.maximum(), 0)        # 文件一屏放不下
        self.assertEqual(bar.value(), 0)            # 不滚动：提交行留在原处，不跳到清单中间

    def test_only_one_list_has_a_selection(self):
        gp = self.refreshed().graph_panel
        gp.view.setCurrentIndex(gp.model.index(0, 0))      # 选中最新的提交
        self.assertEqual(gp.selected_commit_oid(), self.oids[-1])
        self.assertIn("commit 6", self.view.info.text())

        tree = self.view.changes.tree                       # 再点“更改”里的 a.txt
        rect = tree.visualItemRect(tree.topLevelItem(0))
        QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         rect.center())
        self.assertIsNone(gp.selected_commit_oid())
        self.assertEqual(self.view.changes.current_path(), "a.txt")
        doc = self.view.docs.current_doc()
        self.assertEqual(doc.key, "w|a.txt")
        support.wait_until(lambda: doc.view.fd is not None)
        self.assertEqual((doc.view.fd.added, doc.view.fd.deleted), (1, 1))

    # ---------------------------------------------------------------- 文件历史
    def test_history_panel(self):
        self.refreshed()
        self.view.show_history("a.txt")
        self.assertIs(self.view.left_stack.currentWidget(), self.view.history)
        support.wait_until(lambda: len(self.view.history.entries()) == 7)
        self.assertEqual([e.commit.oid for e in self.view.history.entries()], self.oids[::-1])
        self.view.close_history()
        self.assertIs(self.view.left_stack.currentWidget(), self.view.graph_panel)
        self.assertIsNone(self.view.history.path)

    # ---------------------------------------------------------------- 分支列表
    def test_branch_menu_lists_and_chooses_branches(self):
        self.refreshed()
        menu, gp = self.view.branch_menu, self.view.graph_panel
        support.wait_until(lambda: not menu.loading and bool(menu.branches()))
        self.assertEqual([b.name for b in menu.branches()], ["main", "feature"])     # 当前分支排第一
        menu.rebuild()
        checked = [a.text() for a in menu.actions() if a.isChecked()]      # 当前分支打勾
        self.assertEqual(len(checked), 1)
        self.assertTrue(checked[0].startswith("⎇  main"))

        requested = []                          # 左键点分支 = 切换过去
        menu.branchActionRequested.connect(lambda op, b: requested.append((op, b.name)))
        next(a for a in menu.actions() if "feature" in a.text()).trigger()
        self.assertEqual(requested, [("switch", "feature")])
        self.assertEqual(gp.scope, gitcore.SCOPE_ALL)       # 提交图的显示范围不受影响

    def test_graph_scope_menu_lists_all_branches(self):
        self.refreshed()
        gp = self.view.graph_panel
        self.assertEqual(gp.scope_btn.text(), "全部分支 ▾")
        gp.scope_menu.aboutToShow.emit()
        acts = [a for a in gp.scope_menu.actions() if a.isCheckable()]
        self.assertIn("全部分支", acts[0].text())
        self.assertEqual([a.text().split()[-1] for a in acts[1:]], ["main", "feature"])     # 当前分支排第一
        self.assertEqual([a.isChecked() for a in acts], [True, False, False])

        acts[2].trigger()                       # 只看 feature
        self.assertEqual(gp.scope, "ref:refs/heads/feature")
        self.assertEqual(gp.scope_btn.text(), "⎇ feature ▾")
        support.wait_until(lambda: not gp.loading)
        gp.scope_menu.aboutToShow.emit()
        checked = [a.text() for a in gp.scope_menu.actions() if a.isChecked()]
        self.assertEqual(len(checked), 1)
        self.assertTrue(checked[0].endswith("feature"))

    def test_graph_follows_switched_branch(self):
        repo = init_repo(self.tmp.sub("follow"))
        write(repo, "x.txt", "x\n")
        commit(repo, "c1")
        git(repo, "branch", "topic")
        view = self.refreshed(self.make_view(repo))
        gp = view.graph_panel
        self.assertEqual(gp.scope, gitcore.SCOPE_ALL)
        git(repo, "switch", "topic")
        view.refresh(force=True)
        support.wait_until(lambda: gp.scope == "ref:refs/heads/topic")
        self.assertEqual(gp.scope_btn.text(), "⎇ topic ▾")
        support.wait_until(lambda: not gp.loading)

        gp.choose_branch(gitcore.SCOPE_ALL)     # 之后仍然可以手动换回去，刷新也不会被改掉
        view.refresh(force=True)
        support.wait_until(lambda: not gp.loading)
        self.assertEqual(gp.scope, gitcore.SCOPE_ALL)

    def test_deleted_branch_falls_back_to_all(self):
        repo = init_repo(self.tmp.sub("gone"))
        write(repo, "x.txt", "x\n")
        commit(repo, "c1")
        git(repo, "branch", "doomed")
        view = self.refreshed(self.make_view(repo))
        view.graph_panel.choose_branch("refs/heads/doomed")
        self.assertEqual(view.graph_panel.scope, "ref:refs/heads/doomed")
        support.wait_until(lambda: not view.graph_panel.loading)

        git(repo, "branch", "-D", "doomed")
        view.refresh(force=True)
        support.wait_until(lambda: view.graph_panel.scope == gitcore.SCOPE_ALL)
        self.assertEqual(view.graph_panel.scope_btn.text(), "全部分支 ▾")
        self.assertIn("已不存在", view.info.text())

    # ---------------------------------------------------------------- file 模式
    def test_file_mode_preview(self):
        self.view.set_work_mode("file")
        self.assertIs(self.view.active_docs(), self.view.file_docs)
        self.view.open_file(self.repo + "/new.txt")
        doc = self.view.file_docs.current_doc()
        self.assertEqual(doc.key, "f|new.txt")
        support.wait_until(lambda: doc.sig is not None)
        self.view.set_work_mode("git")
        self.assertIs(self.view.active_docs(), self.view.docs)

    def test_binary_file_shows_note_without_tab(self):
        self.view.set_work_mode("file")
        docs = self.view.file_docs
        path = os.path.join(self.repo, "x.bin")
        with open(path, "wb") as f:
            f.write(b"\0\1\2")
        self.addCleanup(os.remove, path)
        self.view.open_file(path)               # 还没有标签时
        self.assertEqual((docs.count(), docs.tabbar.count()), (0, 0))
        self.assertTrue(docs.note_shown())
        self.assertIn("x.bin", docs.note.text())
        self.assertIn("二进制文件，不预览", docs.note.text())
        docs.close_current()
        self.assertIs(docs.stack.currentWidget(), docs.empty)

        self.view.open_file(self.repo + "/new.txt")
        doc = docs.current_doc()
        support.wait_until(lambda: doc.sig is not None)
        back = (docs.close_current, lambda: docs.step(1), lambda: docs.tabbar.tabBarClicked.emit(0),
                lambda: self.view.open_file(self.repo + "/new.txt"))
        for go_back in back:
            self.view.open_file(path)
            self.assertTrue(docs.note_shown())
            self.assertIsNone(docs.current_doc())
            go_back()
            self.assertIs(docs.current_doc(), doc)      # 标签还在，内容也回来了
            self.assertIs(docs.stack.currentWidget(), doc.view)

    def test_file_tree_shows_size_and_time(self):
        self.view.set_work_mode("file")
        panel = self.view.file_panel
        path = os.path.join(self.repo, "new.txt")
        when = time.mktime((2026, 1, 2, 3, 4, 0, 0, 0, -1))
        os.utime(path, (when, when))
        size = os.path.getsize(path)
        idx = QModelIndex()

        def found():
            nonlocal idx
            idx = panel.proxy.mapFromSource(panel.fs.index(path))
            return idx.isValid()

        support.wait_until(found)
        panel.refresh_info()
        full = f"{size} B  26-01-02 03:04"
        opt = QStyleOptionViewItem()
        opt.initFrom(panel.tree)
        info = panel.file_info
        name_w = info.sizeHint(opt, idx).width() + info.GAP + info.RIGHT

        def at(room):
            opt.rect = QRect(0, 0, name_w + room, 20)
            return info.fitted(opt, idx)

        full_w = opt.fontMetrics.horizontalAdvance(full)
        self.assertEqual(at(full_w + 2), full)
        short = at(full_w - 10)                     # 放不下：省左边，右边的时间一定完整
        self.assertTrue(short.startswith("…") and short.endswith("03:04"), short)
        self.assertEqual(at(5), "")
        self.assertRegex(info.info(self.repo), r"^\d\d-\d\d-\d\d \d\d:\d\d$")     # 文件夹只显示时间

        with open(path, "a") as f:                  # 原地改写：刷新后尺寸跟着变
            f.write("x" * 2048)
        self.addCleanup(write, self.repo, "new.txt", "untracked\n")
        self.view.refresh(force=True)
        self.assertTrue(info.info(path).startswith("2.0 KB"), info.info(path))

    def test_size_units(self):
        self.assertEqual([fmt_size(n) for n in (0, 1023, 1024, 5 << 20, 3 << 30)],
                         ["0 B", "1023 B", "1.0 KB", "5.0 MB", "3.0 GB"])


if __name__ == "__main__":
    unittest.main()
