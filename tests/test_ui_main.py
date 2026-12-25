"""主窗口：不碰真实桌面（托盘 / 热键）、菜单快捷键、字体缩放、配置保存失败提示、拖动标签时推迟更新。

用临时配置文件和临时仓库，在 offscreen 平台上运行。
"""
import contextlib
import os
import unittest

import support
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication, QLabel, QMenu
from support import TempConfig, TempDir, commit, init_repo, write

from ggit import config, theme
from ggit.options import FONT_DEFAULT
from ggit.ui_main import MainWindow


def send_mouse(widget, kind, x, buttons):
    """给 widget 发一个鼠标事件（坐标是 widget 里的 x，y 固定 10）。"""
    local = QPointF(x, 10)
    button = Qt.MouseButton.LeftButton if kind != QEvent.Type.MouseMove else Qt.MouseButton.NoButton
    ev = QMouseEvent(kind, local, widget.mapToGlobal(local), button, buttons, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(widget, ev)


class MainWindowTest(support.QtTestCase):
    tmp: TempDir
    repo: str

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = TempDir()
        cls.repo = init_repo(cls.tmp.sub("repo"))
        write(cls.repo, "a.txt", "1\n")
        commit(cls.repo, "c1")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.cfg = TempConfig()
        self.addCleanup(self.cfg.restore)
        self.win = MainWindow(system_integration=False)
        self.addCleanup(self.win.quit_app)

    def test_no_tray_and_no_global_hotkey(self):
        self.assertIsNone(self.win.tray)
        self.assertFalse(self.win.hotkey.registered)

    def test_menu_shortcuts(self):
        shortcuts = {a.text(): a.shortcut().toString()
                     for m in self.win.menuBar().actions() if isinstance(menu := m.menu(), QMenu)
                     for a in menu.actions()}
        self.assertEqual(shortcuts["上一处改动"], "F3")
        self.assertEqual(shortcuts["下一处改动"], "F4")
        self.assertEqual(shortcuts["切换工作模式（git / 文件）"], "Alt+F")

    def test_more_button_has_no_native_arrow(self):
        # “全部项目 ▾”按钮在 topBar 里，全局样式表去掉了 topBar 里按钮自带的下拉三角
        parent = self.win.more_btn.parentWidget()
        assert parent is not None
        self.assertEqual(parent.objectName(), "topBar")
        self.assertIn("QFrame#topBar QToolButton::menu-indicator { image: none", theme.stylesheet())

    def test_more_button_right_with_add_project_first(self):
        bar = self.win.more_btn.parentWidget()
        assert bar is not None
        lay = bar.layout()
        assert lay is not None
        first, last = lay.itemAt(0), lay.itemAt(lay.count() - 1)
        assert first is not None and last is not None
        self.assertIs(first.widget(), self.win.nav)
        self.assertIs(last.widget(), self.win.more_btn)     # 最右边
        self.win.add_project_path(self.repo)
        acts = self.win.more_menu.actions()
        self.assertTrue(acts[0].text().startswith("＋ 添加项目"))
        self.assertTrue(acts[1].isSeparator())
        self.assertTrue(acts[2].isChecked())

    def test_add_project_and_switch(self):
        self.win.add_project_path(self.repo)
        self.assertEqual([p.path for p in self.win.projects], [self.repo])
        view = self.win.current_view()
        self.assertEqual(view.path, self.repo)
        support.wait_until(lambda: view.snap is not None)
        self.win.add_project_path(self.repo)                    # 重复添加：只是切过去
        self.assertEqual(len(self.win.projects), 1)
        self.assertEqual(self.win.windowTitle(), "ggit - repo")

    def test_font_zoom_keeps_bold_and_rescales_hints(self):
        self.win.add_project_path(self.repo)
        bold = [lbl for lbl in self.win.findChildren(QLabel) if lbl.font().bold()]
        self.assertTrue(bold)                                   # 区块标题是加粗的
        start = self.win.options.font_size
        self.win.change_font_size(2)
        self.assertTrue(all(lbl.font().bold() for lbl in bold))
        self.assertEqual({lbl.font().pointSize() for lbl in bold}, {start + 2})
        self.assertIn(f"font-size: {start + 3}pt", self.app.styleSheet())    # 提示文字跟着变大
        self.win.reset_font_size()
        self.assertEqual(self.win.options.font_size, FONT_DEFAULT)
        self.assertIn(f"font-size: {FONT_DEFAULT + 1}pt", self.app.styleSheet())

    def test_mode_buttons_switch_back_and_forth_in_place(self):
        self.win.resize(1200, 700)
        self.win.show()
        self.win.add_project_path(self.repo)
        support.wait_until(lambda: bool(self.win.views))
        view = next(iter(self.win.views.values()))
        self.app.processEvents()

        def top_right(btn):
            return btn.mapTo(self.win, btn.rect().topRight())

        git_pos = top_right(view.status.mode_btn)
        view.status.mode_btn.click()
        self.assertEqual(self.win.options.work_mode, "file")
        self.app.processEvents()
        file_pos = top_right(view.file_panel.mode_btn)
        self.assertEqual(git_pos.x(), file_pos.x())
        self.assertEqual(view.status.mode_btn.width(), view.file_panel.mode_btn.width())
        self.assertLessEqual(abs(git_pos.y() - file_pos.y()), 2)
        view.file_panel.mode_btn.click()
        self.assertEqual(self.win.options.work_mode, "git")

    @staticmethod
    def removed(path):
        with contextlib.suppress(OSError):
            os.remove(path)
        return not os.path.exists(path)

    def test_quit_asks_about_unsaved_files(self):
        self.win.show()
        self.win.add_project_path(self.repo)
        support.wait_until(lambda: bool(self.win.views))
        view = next(iter(self.win.views.values()))
        self.win.toggle_work_mode()
        path = os.path.join(self.repo, "edit-me.txt")
        write(self.repo, "edit-me.txt", "")
        self.addCleanup(support.wait_until, lambda: self.removed(path))    # 后台的 git 可能还占着它
        view.open_file(path)
        doc = view.file_docs.current_doc()
        support.wait_until(lambda: doc.sig is not None)
        doc.view.view.insertPlainText("hi")
        asked = []

        def ask(parent, title, names):
            asked.append(names)
            return ""

        self.win.ask_unsaved = ask
        self.win.quit_app()
        self.assertTrue(self.win.isVisible())                   # 取消：不退出
        self.assertEqual(asked, [["repo / edit-me.txt"]])
        self.win.save_current()
        with open(path) as f:
            self.assertEqual(f.read(), "hi")
        self.assertIn("已保存", self.win.statusBar().currentMessage())

    def plain_dir(self, name):
        path = self.tmp.sub(name)
        write(path, "note.txt", "hi\n")
        return path

    def git_action(self, text):
        return next(a for a in self.win._git_actions if a.text().startswith(text))

    def test_plain_directory_stays_in_file_mode(self):
        path = self.plain_dir("plain")
        self.win.add_project_path(self.repo)
        self.win.add_project_path(path, True)
        view = self.win.views[path]
        support.wait_until(lambda: view._snap_task is None and path in self.win.badges)
        self.assertEqual(view.left_modes.currentIndex(), 1)
        self.assertTrue(view.file_panel.mode_btn.isHidden())
        self.assertFalse(self.win.badges[path].error)               # 不显示红点
        self.assertFalse(self.git_action("提交").isEnabled())
        self.assertFalse(self.git_action("切换分支").isEnabled())
        self.assertTrue(self.git_action("Fetch").text())

        self.win.toggle_work_mode()                                 # 切不回版本管理，也不影响别的项目
        self.assertEqual(view.left_modes.currentIndex(), 1)
        self.assertEqual(self.win.options.work_mode, "git")
        self.assertIn("普通目录", self.win.statusBar().currentMessage())
        self.win.switch_to(0)
        self.assertEqual(self.win.current_view().left_modes.currentIndex(), 0)
        self.assertTrue(self.git_action("提交").isEnabled())

        self.win.fetch_all()                                        # 只有一个 Git 项目
        support.wait_until(lambda: self.win._fetch_all is None)
        self.assertIn("1 个", self.win.statusBar().currentMessage())
        self.assertEqual([p.get("plain", False) for p in config.load()["projects"]], [False, True])

    def test_plain_directory_becomes_repo_after_git_init(self):
        path = self.plain_dir("later")
        self.win.add_project_path(path, True)
        view = self.win.views[path]
        support.wait_until(lambda: view._snap_task is None)
        view.ops.run_command_text("init")                           # 在命令面板里执行：完成后自动刷新
        support.wait_until(lambda: not view.plain)
        self.assertEqual(view.left_modes.currentIndex(), 0)
        self.assertTrue(self.git_action("提交").isEnabled())
        self.assertFalse(self.win.projects[0].plain)
        self.assertNotIn("plain", config.load()["projects"][0])
        support.wait_until(lambda: not view.ops.busy and view._snap_task is None)

        os.rename(os.path.join(path, ".git"), os.path.join(path, "git-moved"))      # 仓库没了：变回普通目录
        view.refresh(force=True)
        support.wait_until(lambda: view.plain)
        self.assertEqual(view.left_modes.currentIndex(), 1)
        self.assertTrue(self.win.projects[0].plain)

    def test_plain_directory_search_lists_files(self):
        path = self.plain_dir("search")
        self.win.add_project_path(path, True)
        view = self.win.views[path]
        found = []
        view._pick_file_to_open = lambda files, partial=False: found.append((files, partial))
        self.win.file_search()
        support.wait_until(lambda: bool(found))
        self.assertEqual(found, [(["note.txt"], False)])

    def test_config_save_failure_is_reported(self):
        blocker = self.cfg.dir.sub("blocker")
        write(self.cfg.dir.path, "blocker", "x")               # 父目录的位置被一个文件占了：一定写不进去
        config.config_path = lambda: os.path.join(blocker, "config.json")
        self.win.toggle_diff_mode()
        self.assertIn("配置保存失败", self.win.statusBar().currentMessage())
        self.win.toggle_diff_mode()

    def test_tab_updates_wait_until_drag_ends(self):
        self.win.add_project_path(self.repo)
        self.win.show()
        nav = self.win.nav
        btn = nav.button(0)
        assert btn is not None
        self.assertTrue(btn.isChecked())
        left = Qt.MouseButton.LeftButton
        send_mouse(btn, QEvent.Type.MouseButtonPress, 10, left)
        send_mouse(btn, QEvent.Type.MouseMove, 40, left)         # 开始拖动
        self.assertTrue(nav.dragging)

        view = self.win.current_view()
        support.wait_until(lambda: view.snap is not None)       # 拖动中读到了项目状态
        self.assertEqual(btn.branch, "")                        # 先不更新标签

        send_mouse(btn, QEvent.Type.MouseButtonRelease, 40, Qt.MouseButton.NoButton)
        self.assertFalse(nav.dragging)
        self.assertIs(nav.button(0), btn)
        self.assertEqual(btn.branch, "main")                    # 松手后补上


if __name__ == "__main__":
    unittest.main()
