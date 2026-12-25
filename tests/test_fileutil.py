"""fileutil 的测试：读取文本（UTF-8 / GBK / 二进制 / 大文件）、原样写回、保存前的冲突检查。"""
import os
import unittest
from unittest import mock

from support import TempDir

from ggit import fileutil


class FileUtilTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDir()
        self.addCleanup(self.tmp.cleanup)

    def w(self, name, data):
        p = self.tmp.sub(name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data if isinstance(data, bytes) else data.encode("utf-8"))
        return p

    def test_utf8_and_crlf(self):
        fc = fileutil.read_text_file(self.w("a.py", "print('你好')\r\nx = 1\r\n"))
        self.assertEqual(fc.lines, ["print('你好')", "x = 1"])
        self.assertEqual(fc.encoding, "UTF-8")
        self.assertFalse(fc.message)

    def test_gbk_auto_and_forced(self):
        p = self.w("g.txt", "你好，世界\n第二行\n".encode("gbk"))
        fc = fileutil.read_text_file(p)
        self.assertEqual(fc.lines, ["你好，世界", "第二行"])
        self.assertTrue(fc.encoding.startswith("GBK"))
        bad = fileutil.read_text_file(p, "utf-8")
        self.assertNotEqual(bad.lines, fc.lines)
        self.assertEqual(bad.encoding, "UTF-8")

    def test_mixed_encoding_lines(self):
        p = self.w("m.txt", b"ascii\n" + "新的".encode() + b"\n" + "旧的".encode("gbk") + b"\n")
        self.assertEqual(fileutil.read_text_file(p).lines, ["ascii", "新的", "旧的"])

    def test_ascii_label(self):
        self.assertEqual(fileutil.read_text_file(self.w("x.txt", "abc\n")).encoding, "ASCII")

    def test_binary_empty_missing_dir(self):
        self.assertTrue(fileutil.read_text_file(self.w("b.bin", b"\x00\x01\x02abc")).is_binary)
        empty = fileutil.read_text_file(self.w("e.txt", b""))
        self.assertEqual((empty.message, empty.editor_lines, empty.readonly), ("", [""], ""))   # 空文件可以编辑
        self.assertIn("不存在", fileutil.read_text_file(self.tmp.sub("nope")).message)
        self.assertIn("目录", fileutil.read_text_file(self.tmp.path).message)

    def test_big_file_truncated(self):
        line = b"x" * 99 + b"\n"
        p = self.w("big.txt", line * (fileutil.MAX_PREVIEW_BYTES // 100 + 5000))
        fc = fileutil.read_text_file(p)
        self.assertTrue(fc.truncated)
        self.assertGreater(fc.size, fileutil.MAX_PREVIEW_BYTES)
        self.assertTrue(all(len(ln) == 99 for ln in fc.lines))       # 被截断的半行已丢弃
        self.assertLessEqual(len(fc.lines), fileutil.MAX_PREVIEW_BYTES // 100)

    def test_walk_files(self):
        for name in ("a.txt", "sub/b.txt", "sub/deep/c.txt", "node_modules/x.js", ".git/config"):
            self.w(name, b"x")
        self.assertEqual(fileutil.walk_files(self.tmp.path), (["a.txt", "sub/b.txt", "sub/deep/c.txt"], False))
        with mock.patch.object(fileutil, "MAX_WALK_FILES", 2):      # 列不全时留下离根目录近的
            self.assertEqual(fileutil.walk_files(self.tmp.path), (["a.txt", "sub/b.txt"], True))
        with mock.patch.object(fileutil, "MAX_WALK_SECONDS", -1):
            self.assertEqual(fileutil.walk_files(self.tmp.path), (["a.txt"], True))
        with self.assertRaises(OSError):
            fileutil.walk_files(self.tmp.sub("nope"))

    # ---------------------------------------------------------------- 编辑 / 保存
    def test_format_is_kept_when_writing_back(self):
        cases = {
            "lf": (b"a\nb\n", "你好\nb\n".encode()),
            "no_final": (b"a\nb", "你好\nb".encode()),
            "crlf": (b"a\r\nb\r\n", "你好\r\nb\r\n".encode()),
            "bom": (b"\xef\xbb\xbfa\r\nb", b"\xef\xbb\xbf" + "你好\r\nb".encode()),
            "gbk": ("旧\n世界\n".encode("gbk"), "你好\n世界\n".encode("gbk")),
            "blank_tail": (b"a\n\n\n", "你好\n\n\n".encode()),
            "empty": (b"", "你好".encode()),
            "newline": (b"\n", "你好\n".encode()),
        }
        for name, (before, after) in cases.items():
            with self.subTest(name):
                fc = fileutil.read_text_file(self.w(name, before))
                self.assertEqual(fc.readonly, "")
                self.assertEqual(fileutil.encode_text(fc.editor_lines, fc), before)
                lines = ["你好", *fc.editor_lines[1:]]
                data = fileutil.encode_text(lines, fc)
                self.assertEqual(data, after)
                self.assertEqual(fileutil.after_save(fc, lines, data).editor_lines, lines)

    def test_not_restorable_files_are_readonly(self):
        for name, data in (("eol", b"a\r\nb\n"), ("mixed", "新\n".encode() + "旧的\n".encode("gbk")),
                           ("cr", b"a\nb\r"), ("bad", b"ok\n\xff\xff\xff\n")):
            with self.subTest(name):
                self.assertTrue(fileutil.read_text_file(self.w(name, data)).readonly)
        self.assertTrue(fileutil.read_text_file(self.w("big", b"x\n" * fileutil.MAX_PREVIEW_BYTES)).readonly)

    def test_save_checks_disk_first(self):
        p = self.w("s.txt", b"old")
        fileutil.save_file(p, b"new", b"old")
        self.assertEqual(self.r(p), b"new")
        with self.assertRaises(fileutil.FileConflict) as cm:
            fileutil.save_file(p, b"mine", b"old")
        self.assertFalse(cm.exception.deleted)
        self.assertEqual(self.r(p), b"new")                         # 冲突时一个字节都没写
        fileutil.save_file(p, b"mine", b"old", force=True)
        self.assertEqual(self.r(p), b"mine")
        os.remove(p)
        with self.assertRaises(fileutil.FileConflict) as cm:
            fileutil.save_file(p, b"x", b"mine")
        self.assertTrue(cm.exception.deleted)
        deep = self.tmp.sub("gone", "dir", "f.txt")                 # 所在目录也没了：重新建
        fileutil.save_file(deep, b"x", None)
        self.assertEqual(self.r(deep), b"x")
        self.assertEqual([n for n in os.listdir(self.tmp.path) if n.endswith(".tmp")], [])

    def test_failed_write_keeps_original(self):
        p = self.w("k.txt", b"old")
        with mock.patch.object(fileutil, "_replace", side_effect=PermissionError("占用")), \
                self.assertRaises(PermissionError):
            fileutil.save_file(p, b"new", b"old")
        self.assertEqual(self.r(p), b"old")
        self.assertEqual(os.listdir(self.tmp.path), ["k.txt"])

    def r(self, p):
        with open(p, "rb") as f:
            return f.read()


if __name__ == "__main__":
    unittest.main()
