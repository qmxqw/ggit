"""gitcore / graph / config 的测试：用真实的临时 Git 仓库验证。

运行：  python -m pytest   或   python -m unittest discover -s tests -v
"""
import itertools
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import support
from support import TempDir, commit, git, init_repo, write

from ggit import config, gitcore
from ggit.graph import GraphLayout, lane_metrics


class CoreTest(unittest.TestCase):
    """一个带分支、合并、重命名、标签和工作区改动的仓库。"""
    tmp: TempDir
    repo: str
    root: str
    merge: str
    rename: str

    @classmethod
    def setUpClass(cls):
        cls.tmp = TempDir()
        r = cls.repo = init_repo(cls.tmp.sub("r"))
        write(r, "a.txt", "l1\nl2\nl3\n")
        write(r, "gbk.txt", "你好，世界\n第二行\n".encode("gbk"))
        cls.root = commit(r, "init 初始提交")
        git(r, "checkout", "-q", "-b", "feature")
        write(r, "a.txt", "l1\nl2 changed\nl3\n")
        commit(r, "feature change")
        git(r, "checkout", "-q", "main")
        write(r, "c.txt", "c\n")
        commit(r, "main work")
        git(r, "merge", "-q", "--no-ff", "feature", "-m", "merge feature")
        cls.merge = git(r, "rev-parse", "HEAD")
        git(r, "mv", "a.txt", "b.txt")
        write(r, "b.txt", "l1\nl2 changed\nl3\nl4\n")
        cls.rename = commit(r, "rename a to b")
        git(r, "tag", "v1")
        # 工作区改动
        write(r, "b.txt", "l1\nl2 changed\nl3\nl4\nwip\n")
        write(r, "new.txt", "新文件\n第二行\n")
        write(r, "gbk.txt", "你好，世界\n改动后的第二行\n".encode("gbk"))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    # ---- status ----
    def test_status(self):
        snap = gitcore.get_snapshot(self.repo)
        st = snap.status
        self.assertEqual(st.branch, "main")
        self.assertEqual(len(st.head_oid), 40)
        self.assertIsNone(st.upstream)
        kinds = {c.path: c.kind for c in st.changes}
        self.assertEqual(kinds, {"b.txt": "M", "gbk.txt": "M", "new.txt": "U"})
        self.assertTrue(st.dirty)
        self.assertEqual(st.total_changes, 3)

    def test_fingerprint_stable(self):
        a = gitcore.get_snapshot(self.repo).fingerprint
        b = gitcore.get_snapshot(self.repo).fingerprint
        self.assertEqual(a, b)

    def test_not_a_repo(self):
        with self.assertRaises(gitcore.GitError):
            gitcore.get_snapshot(self.tmp.sub("nope"))

    def test_classify_and_read_project(self):
        with tempfile.TemporaryDirectory(prefix="ggit-test-", ignore_cleanup_errors=True) as d:
            def read(plain):
                return gitcore.read_project(d, plain, lambda _p: "repo")

            self.assertEqual(gitcore.classify(d), (os.path.normpath(d), True))
            self.assertIsNone(read(True))
            self.assertIsNone(read(False))                  # .git 被删掉的仓库：变成普通目录
            os.makedirs(os.path.join(d, ".git"))            # 有 .git 但坏了：是错误，不是普通目录
            with self.assertRaises(gitcore.GitError):
                gitcore.classify(d)
            git(d, "init", "-q")
            self.assertEqual(read(True), "repo")            # git init 之后马上认出来
            sub = os.path.join(d, "sub")
            os.makedirs(sub)
            root, plain = gitcore.classify(sub)             # 仓库里的子目录：根目录是整个仓库
            self.assertTrue(os.path.samefile(root, d))
            self.assertFalse(plain)
            self.assertIsNone(gitcore.read_project(sub, True, lambda _p: "repo"))
        with self.assertRaises(gitcore.GitError):           # 目录不存在（网络盘断开）：也是错误
            gitcore.read_project(self.tmp.sub("nope"), True, lambda _p: "repo")
        for msg in ("未找到 git", "fatal: detected dubious ownership in repository"):
            with mock.patch.object(gitcore, "run_git", side_effect=gitcore.GitError(msg)), \
                    self.assertRaises(gitcore.GitError):
                gitcore.classify(self.tmp.path)

    # ---- log ----
    def test_log_and_refs(self):
        snap = gitcore.get_snapshot(self.repo)
        for scope in (gitcore.SCOPE_AUTO, gitcore.SCOPE_ALL):
            commits = gitcore.get_log(self.repo, snap, scope)
            self.assertEqual(len(commits), 5)
        commits = gitcore.get_log(self.repo, snap, gitcore.SCOPE_ALL)
        pos = {c.oid: i for i, c in enumerate(commits)}
        for c in commits:                      # 拓扑序：子提交一定在父提交之前
            for p in c.parents:
                self.assertLess(pos[c.oid], pos[p])
        top = commits[0]
        self.assertEqual(top.oid, self.rename)
        names = [(r.name, r.kind, r.is_head) for r in top.refs]
        self.assertIn(("main", "local", True), names)
        self.assertIn(("v1", "tag", False), names)
        self.assertEqual(commits[-1].subject, "init 初始提交")
        self.assertTrue(any(r.name == "feature" for c in commits for r in c.refs))

    def test_log_paging(self):
        snap = gitcore.get_snapshot(self.repo)
        p1 = gitcore.get_log(self.repo, snap, gitcore.SCOPE_ALL, 0, 2)
        p2 = gitcore.get_log(self.repo, snap, gitcore.SCOPE_ALL, 2, 10)
        full = gitcore.get_log(self.repo, snap, gitcore.SCOPE_ALL)
        self.assertEqual([c.oid for c in p1 + p2], [c.oid for c in full])

    # ---- 提交图 ----
    def test_graph_invariants(self):
        snap = gitcore.get_snapshot(self.repo)
        commits = gitcore.get_log(self.repo, snap, gitcore.SCOPE_ALL)
        lay = GraphLayout()
        rows = [lay.add(c.oid, c.parents) for c in commits]
        for prev, nxt in itertools.pairwise(rows):   # 上一行的下半格终点列 == 下一行的上半格起点列
            self.assertEqual({b for _, b, _ in prev.bottom}, {a for a, _, _ in nxt.top})
        self.assertEqual(rows[-1].bottom, [])    # 根提交之后没有线了
        merge_row = rows[[c.oid for c in commits].index(self.merge)]
        self.assertEqual(len({b for _, b, _ in merge_row.bottom}), 2)  # 合并提交往下分成两条线

    def test_graph_paging_equals_whole(self):
        snap = gitcore.get_snapshot(self.repo)
        commits = gitcore.get_log(self.repo, snap, gitcore.SCOPE_ALL)
        whole = GraphLayout()
        a = [whole.add(c.oid, c.parents) for c in commits]
        paged = GraphLayout()
        b = [paged.add(c.oid, c.parents) for c in commits[:2]]
        b += [paged.add(c.oid, c.parents) for c in commits[2:]]
        self.assertEqual(a, b)

    # ---- 提交的文件与 diff ----
    def test_commit_files(self):
        files = gitcore.get_commit_files(self.repo, self.rename)
        self.assertEqual([(f.status, f.old_path, f.path) for f in files], [("R", "a.txt", "b.txt")])
        root = gitcore.get_commit_files(self.repo, self.root)
        self.assertEqual(sorted((f.status, f.path) for f in root), [("A", "a.txt"), ("A", "gbk.txt")])
        merge = gitcore.get_commit_files(self.repo, self.merge)       # 相对第一个父提交
        self.assertEqual([(f.status, f.path) for f in merge], [("M", "a.txt")])

    def test_commit_stat(self):
        self.assertEqual(gitcore.get_commit_stat(self.repo, self.root), (5, 0))
        self.assertEqual(gitcore.get_commit_stat(self.repo, self.merge), (1, 1))    # 相对第一个父提交
        self.assertEqual(gitcore.get_commit_stat(self.repo, self.rename), (1, 0))   # 重命名不算整个文件
        self.assertEqual(gitcore.parse_numstat(b"3\t1\ta.txt\n-\t-\timg.png\n"), (3, 1))   # 二进制不计

    def test_commit_diff_root_gbk(self):
        fd = gitcore.get_commit_diff(self.repo, self.root, ["gbk.txt"])
        texts = [ln.text for ln in fd.lines if ln.kind == "add"]
        self.assertEqual(texts, ["你好，世界", "第二行"])
        self.assertEqual((fd.added, fd.deleted), (2, 0))
        bad = gitcore.get_commit_diff(self.repo, self.root, ["gbk.txt"], encoding=gitcore.ENC_UTF8)
        self.assertNotEqual([ln.text for ln in bad.lines if ln.kind == "add"], texts)

    def test_commit_diff_rename_and_merge(self):
        fd = gitcore.get_commit_diff(self.repo, self.rename, ["a.txt", "b.txt"])
        self.assertEqual((fd.added, fd.deleted), (1, 0))
        fd = gitcore.get_commit_diff(self.repo, self.merge, ["a.txt"])
        self.assertEqual((fd.added, fd.deleted), (1, 1))
        dels = [(ln.old_no, ln.text) for ln in fd.lines if ln.kind == "del"]
        adds = [(ln.new_no, ln.text) for ln in fd.lines if ln.kind == "add"]
        self.assertEqual(dels, [(2, "l2")])
        self.assertEqual(adds, [(2, "l2 changed")])

    def test_ignore_whitespace(self):
        r = init_repo(self.tmp.sub("ws"))
        write(r, "f.txt", "a b\nc\n")
        commit(r, "one")
        write(r, "f.txt", "a  b\r\nc\r\n")
        oid = commit(r, "two")
        self.assertGreater(gitcore.get_commit_diff(r, oid, ["f.txt"]).added, 0)
        self.assertEqual(gitcore.get_commit_diff(r, oid, ["f.txt"], ignore_ws=True).added, 0)

    # ---- 工作区 diff ----
    def test_worktree_diff(self):
        snap = gitcore.get_snapshot(self.repo)
        by = {c.path: c for c in snap.status.changes}
        fd = gitcore.get_worktree_diff(self.repo, by["b.txt"], True)
        self.assertEqual([(ln.new_no, ln.text) for ln in fd.lines if ln.kind == "add"], [(5, "wip")])
        fd = gitcore.get_worktree_diff(self.repo, by["gbk.txt"], True)
        self.assertEqual([ln.text for ln in fd.lines if ln.kind == "del"], ["第二行"])
        self.assertEqual([ln.text for ln in fd.lines if ln.kind == "add"], ["改动后的第二行"])
        fd = gitcore.get_worktree_diff(self.repo, by["new.txt"], True)
        self.assertEqual([ln.text for ln in fd.lines if ln.kind == "add"], ["新文件", "第二行"])

    # ---- 文件历史 ----
    def test_file_history_follows_rename(self):
        hist = gitcore.get_file_history(self.repo, "b.txt")
        self.assertGreaterEqual(len(hist), 3)
        self.assertEqual((hist[0].path, hist[0].old_path, hist[0].status), ("b.txt", "a.txt", "R"))
        self.assertEqual(hist[-1].path, "a.txt")
        self.assertEqual(hist[-1].commit.oid, self.root)
        fd = gitcore.get_commit_diff(self.repo, hist[0].commit.oid,
                                     [p for p in (hist[0].old_path, hist[0].path) if p])
        self.assertEqual(fd.added, 1)

    def test_file_history_of_deleted_file(self):
        r = init_repo(self.tmp.sub("del"))
        write(r, "x.txt", "x\n")
        commit(r, "add x")
        git(r, "rm", "-q", "x.txt")
        commit(r, "remove x")
        hist = gitcore.get_file_history(r, "x.txt")
        self.assertEqual([h.status for h in hist], ["D", "A"])

    def test_list_files(self):
        self.assertEqual(gitcore.list_files(self.repo), ["b.txt", "c.txt", "gbk.txt"])

    # ---- 分支列表 ----
    def test_branch_list_local_and_remote(self):
        a = init_repo(self.tmp.sub("br_a"))
        write(a, "f.txt", "1\n")
        commit(a, "c1")
        git(a, "checkout", "-q", "-b", "feature")
        write(a, "f.txt", "2\n")
        commit(a, "feature work")
        git(a, "checkout", "-q", "main")
        bare = self.tmp.sub("br_bare.git")
        git(self.tmp.path, "clone", "-q", "--bare", a, bare)
        git(a, "remote", "add", "origin", bare)
        git(a, "fetch", "-q", "origin")
        git(a, "remote", "set-head", "origin", "main")        # 产生 origin/HEAD：列表里不该出现
        git(a, "branch", "-q", "-u", "origin/main", "main")
        write(a, "g.txt", "x\n")
        commit(a, "main ahead")
        brs = gitcore.get_branches(a)
        self.assertEqual({b.name for b in brs}, {"main", "feature", "origin/main", "origin/feature"})
        self.assertEqual(brs[0].name, "main")                  # 当前分支排第一
        self.assertTrue(brs[0].is_current)
        main = brs[0]
        self.assertEqual((main.upstream, main.ahead, main.behind, main.kind), ("origin/main", 1, 0, "local"))
        self.assertEqual(main.subject, "main ahead")
        self.assertEqual([b.kind for b in brs], ["local", "local", "remote", "remote"])
        # “只看某个分支”：只包含该分支可达的提交
        snap = gitcore.get_snapshot(a)
        only = gitcore.get_log(a, snap, "ref:refs/remotes/origin/feature")
        self.assertEqual([c.subject for c in only], ["feature work", "c1"])
        allc = gitcore.get_log(a, snap, gitcore.SCOPE_ALL)
        self.assertEqual({c.subject for c in allc}, {"c1", "feature work", "main ahead"})

    def test_branch_list_gone_upstream(self):
        r = init_repo(self.tmp.sub("br_gone"))
        write(r, "f.txt", "1\n")
        commit(r, "c1")
        self.assertEqual([(b.name, b.upstream, b.is_current) for b in gitcore.get_branches(r)],
                         [("main", "", True)])

    # ---- 空仓库 ----
    def test_empty_repo(self):
        r = init_repo(self.tmp.sub("empty"))
        write(r, "n.txt", "hi\n")
        snap = gitcore.get_snapshot(r)
        self.assertEqual(snap.status.head_oid, "")
        self.assertEqual(gitcore.get_log(r, snap), [])
        fd = gitcore.get_worktree_diff(r, snap.status.changes[0], False)
        self.assertEqual(fd.added, 1)


class SmallRepoTest(unittest.TestCase):
    """每个测试自己建一个小仓库。"""

    def setUp(self):
        self.tmp = TempDir()
        self.addCleanup(self.tmp.cleanup)
        self.repo = init_repo(self.tmp.sub("r"))

    def test_untracked_file_truncation(self):
        write(self.repo, "big.txt", "x\n" * 50)
        old = gitcore.MAX_DIFF_PARSE_LINES
        gitcore.MAX_DIFF_PARSE_LINES = 10
        try:
            fd = gitcore.get_worktree_diff(self.repo, gitcore.FileChange("big.txt", None, "?", "?", "U"), False)
        finally:
            gitcore.MAX_DIFF_PARSE_LINES = old
        self.assertTrue(fd.truncated)
        self.assertEqual(fd.added, 10)
        self.assertEqual((fd.lines[-1].kind, fd.lines[-1].text), ("note", gitcore.TRUNCATED_NOTE))

    def test_status_total_changes(self):
        for i in range(5):
            write(self.repo, f"f{i}.txt", "x\n")
        old = gitcore.MAX_CHANGES
        gitcore.MAX_CHANGES = 3
        try:
            st = gitcore.get_status(self.repo)
        finally:
            gitcore.MAX_CHANGES = old
        self.assertEqual((len(st.changes), st.total_changes), (3, 5))

    def test_status_untracked_modes(self):
        write(self.repo, "sub/x.txt", "1\n")
        write(self.repo, "sub/y.txt", "2\n")
        self.assertEqual(len(gitcore.get_status(self.repo).changes), 2)
        self.assertEqual([c.path for c in gitcore.get_status(self.repo, untracked="normal").changes], ["sub/"])

    def test_multiline_message(self):
        write(self.repo, "a.txt", "1\n")
        commit(self.repo, "标题\n\n第一行正文\n第二行正文\n")
        write(self.repo, "a.txt", "2\n")
        commit(self.repo, "单行")
        snap = gitcore.get_snapshot(self.repo)
        log = gitcore.get_log(self.repo, snap)
        self.assertEqual([(c.subject, c.body) for c in log], [("单行", ""), ("标题", "第一行正文\n第二行正文")])
        hist = gitcore.get_file_history(self.repo, "a.txt")            # 文件历史按行解析，不受多行正文影响
        self.assertEqual([h.commit.subject for h in hist], ["单行", "标题"])

    def test_list_files_with_untracked(self):
        write(self.repo, ".gitignore", "build/\n")
        write(self.repo, "a.txt", "1\n")
        commit(self.repo, "c1")
        write(self.repo, "new.txt", "2\n")
        write(self.repo, "build/out.bin", "3\n")
        self.assertEqual(gitcore.list_files(self.repo), [".gitignore", "a.txt"])
        self.assertEqual(gitcore.list_files(self.repo, untracked=True), [".gitignore", "a.txt", "new.txt"])


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDir()
        self.addCleanup(self.tmp.cleanup)
        orig = config.config_path
        self.addCleanup(lambda: setattr(config, "config_path", orig))

    def test_save_reports_error(self):
        write(self.tmp.path, "blocker", "x")         # 父目录的位置被一个文件占了：一定写不进去
        config.config_path = lambda: self.tmp.sub("blocker", "config.json")
        self.assertNotEqual(config.save({"a": 1}), "")

    def test_save_and_load(self):
        config.config_path = lambda: self.tmp.sub("ok", "config.json")
        self.assertEqual(config.save({"a": 1}), "")
        self.assertEqual(config.load(), {"a": 1})

    def test_load_bad_file(self):
        config.config_path = lambda: self.tmp.sub("bad.json")
        write(self.tmp.path, "bad.json", "{ not json")
        self.assertEqual(config.load(), {})


class ParseTest(unittest.TestCase):
    def test_parse_diff_crlf_and_markers(self):
        data = (b"diff --git a/f b/f\nindex 1..2 100644\n--- a/f\n+++ b/f\n"
                b"@@ -1,2 +1,2 @@ sec\n a\r\n-b\r\n+c\r\n\\ No newline at end of file\n")
        fd = gitcore.parse_diff(data)
        self.assertEqual([(ln.kind, ln.old_no, ln.new_no, ln.text) for ln in fd.lines],
                         [("hunk", None, None, "@@ -1,2 +1,2 @@ sec"),
                          ("ctx", 1, 1, "a"), ("del", 2, None, "b"), ("add", None, 2, "c")])

    def test_content_that_looks_like_header(self):
        # 被删除的行内容是 "-- x"，被新增的行内容是 "++ y"，不能被当成文件头
        data = b"@@ -1 +1 @@\n--- x\n+++ y\n"
        fd = gitcore.parse_diff(data)
        self.assertEqual([(ln.kind, ln.text) for ln in fd.lines[1:]], [("del", "-- x"), ("add", "++ y")])

    def test_mixed_encoding_lines(self):
        data = b"@@ -1 +1 @@\n-" + "旧的".encode("gbk") + b"\n+" + "新的".encode() + b"\n"
        fd = gitcore.parse_diff(data)
        self.assertEqual([ln.text for ln in fd.lines[1:]], ["旧的", "新的"])

    def test_binary(self):
        fd = gitcore.parse_diff(b"diff --git a/x b/x\nBinary files a/x and b/x differ\n")
        self.assertTrue(fd.is_binary)

    def test_diff_truncation_protection(self):
        huge_data = b"@@ -1,1 +1,40000 @@\n" + b"+line\n" * 35000
        fd = gitcore.parse_diff(huge_data)
        self.assertLessEqual(len(fd.lines), gitcore.MAX_DIFF_PARSE_LINES + 2)
        self.assertTrue(fd.truncated)
        self.assertEqual((fd.lines[-1].kind, fd.lines[-1].text), ("note", gitcore.TRUNCATED_NOTE))

    def test_unquote_path(self):
        u = gitcore.unquote_path
        self.assertEqual(u(b"plain.txt"), b"plain.txt")
        self.assertEqual(u(b'"a\\tb\\"c\\\\d"'), b'a\tb"c\\d')
        self.assertEqual(u(b'"\\346\\226\\207.txt"'), "文.txt".encode())
        self.assertEqual(u(b'"'), b'"')

    def test_core_modules_do_not_need_qt(self):
        code = ("import sys, ggit.gitcore, ggit.cancel, ggit.graph, ggit.difftools, ggit.fileutil, "
                "ggit.items, ggit.config, ggit.options, ggit.utils;"
                "print(any(m.startswith('PySide6') for m in sys.modules))")
        out = subprocess.check_output([sys.executable, "-c", code], cwd=support.ROOT)
        self.assertEqual(out.decode().strip(), "False")

    def test_lane_metrics(self):
        self.assertEqual(lane_metrics(3, 14, 140, 5), (14, 3))        # 线少：正常列宽
        self.assertEqual(lane_metrics(10, 14, 140, 5), (14, 10))
        self.assertEqual(lane_metrics(20, 14, 140, 5), (7, 20))       # 线多：压窄，每条仍有一列
        self.assertEqual(lane_metrics(40, 14, 140, 5), (5, 28))       # 压到最窄后，再多的挤到最后一列

    def test_graph_linear_and_branches(self):
        lay = GraphLayout()
        r1 = lay.add("c", ["b"])
        r2 = lay.add("b", ["a"])
        r3 = lay.add("a", [])
        self.assertEqual((r1.col, r2.col, r3.col), (0, 0, 0))
        self.assertEqual(r3.bottom, [])
        # 两个分支末端指向同一个父提交
        lay = GraphLayout()
        x = lay.add("x", ["p"])
        y = lay.add("y", ["p"])
        p = lay.add("p", [])
        self.assertEqual((x.col, y.col), (0, 1))
        self.assertEqual(sorted(a for a, _, _ in p.top), [0, 1])


if __name__ == "__main__":
    unittest.main()
