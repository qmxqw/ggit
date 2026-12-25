"""数据文件的预览和编辑：读取 / 写回用真实的 SQLite / DuckDB / Parquet / CSV 文件，界面层在 DocArea 里打开。"""
import os
import sqlite3
import unittest
from contextlib import closing

import duckdb
import support
from PySide6.QtCore import QItemSelectionModel
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QLineEdit
from support import TempDir, wait_until, write

from ggit import datafile
from ggit.async_runner import AsyncRunner
from ggit.datafile import HEADER, Changes
from ggit.fileutil import FileConflict
from ggit.options import ViewOptions
from ggit.ui_data import BLOCK, DataDocument, data_loader
from ggit.ui_docs import DocArea
from ggit.ui_files import FileDocument


def make_sqlite(path: str, rows: int = 3, wal: bool = False) -> None:
    with closing(sqlite3.connect(path)) as conn:
        if wal:
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE big (id INTEGER, name TEXT)")
        conn.executemany("INSERT INTO big VALUES (?, ?)", ((i, f"n{i}") for i in range(rows)))
        conn.execute('CREATE TABLE "odd ""name" (a, b BLOB)')
        conn.execute('INSERT INTO "odd ""name" VALUES (NULL, ?)', (b"\x01\xff" * 40,))
        conn.execute("INSERT INTO \"odd \"\"name\" VALUES (CAST(? AS TEXT), 1.5)", ("中文".encode("gbk"),))
        conn.execute("CREATE VIEW v AS SELECT id * 2 AS twice FROM big")
        conn.commit()


class TempCase(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDir()
        self.addCleanup(self.tmp.cleanup)

    def open(self, name, data=None, encoding="auto"):
        if data is not None:
            write(self.tmp.path, name, data)
        return datafile.open_data(self.tmp.sub(name), encoding)

    def rows(self, df, table="", start=0, count=100):
        return self.page(df, df.describe(table), start, count)

    def page(self, df, table, start, count, full=False):
        return [r.cells for r in df.fetch(table, start, count, full)]


class DatabaseTest(TempCase):
    def test_sqlite_tables_and_values(self):
        make_sqlite(self.tmp.sub("a#1 %.db"))
        df = self.open("a#1 %.db")
        self.assertEqual((df.message, df.kind), ("", "SQLite"))
        self.assertEqual(df.tables, ["big", 'odd "name', "v"])
        big = df.describe("big")
        self.assertEqual((big.total, [c.numeric for c in big.columns]), (3, [True, False]))
        self.assertEqual(self.page(df, big, 1, 5), [("1", "n1"), ("2", "n2")])
        self.assertEqual(self.rows(df, "v"), [("0",), ("2",), ("4",)])
        odd = self.rows(df, 'odd "name')
        self.assertEqual(odd[1], ("中文", "1.5"))
        self.assertIsNone(odd[0][0])
        self.assertEqual(odd[0][1], "0x" + "01ff" * 16 + "…")
        full = self.page(df, df.describe('odd "name'), 0, 1, full=True)
        self.assertEqual(full[0][1], "0x" + "01ff" * 40)

    def test_sqlite_leaves_no_files_and_no_lock(self):
        make_sqlite(self.tmp.sub("w.db"), wal=True)
        df = self.open("w.db")
        self.assertEqual(len(self.rows(df, "big")), 3)
        self.assertEqual(os.listdir(self.tmp.path), ["w.db"])
        os.remove(self.tmp.sub("w.db"))             # 没有占着文件

    def test_sqlite_sees_rows_still_in_wal(self):
        path = self.tmp.sub("w.db")
        make_sqlite(path, wal=True)
        with closing(sqlite3.connect(path)) as conn:
            first = self.open("w.db")
            conn.execute("INSERT INTO big VALUES (9, 'new')")
            conn.commit()
            df = datafile.open_data(path, "auto", first)
            self.assertIsNot(df, first)
            self.assertEqual(self.rows(df, "big")[-1], ("9", "new"))

    def test_duckdb(self):
        path = self.tmp.sub("d.db")                 # 按内容识别，不看扩展名
        with closing(duckdb.connect(path)) as conn:
            conn.execute("CREATE TABLE t AS SELECT 1.10::DECIMAL(5,2) AS d, TIMESTAMPTZ '2026-01-02 03:04:05+00' AS ts")
            conn.execute("CREATE SCHEMA s")
            conn.execute("CREATE TABLE s.t AS SELECT [1, NULL] AS list")
        df = self.open("d.db")
        self.assertEqual((df.message, df.kind, df.tables), ("", "DuckDB", ["t", "s.t"]))
        self.assertEqual(self.rows(df, "t")[0][0], "1.10")
        self.assertEqual(self.rows(df, "s.t"), [("[1, NULL]",)])
        os.remove(path)

    def test_why_no_preview(self):
        make_sqlite(self.tmp.sub("ok.db"))
        for name, data in (("b.db", b"text"), ("b.csv", b"a\0b"), ("b.exe", b"MZ\0\0")):
            write(self.tmp.path, name, data)
            self.assertIn("不预览", datafile.why_no_preview(self.tmp.sub(name)), name)
        for name, data in (("e.db", b""), ("a.csv", b"a,b"), ("a.txt", b"hi"), ("a.parquet", b"PAR1\0")):
            write(self.tmp.path, name, data)
            self.assertEqual(datafile.why_no_preview(self.tmp.sub(name)), "", name)
        for name in ("ok.db", "none.bin", ""):
            self.assertEqual(datafile.why_no_preview(self.tmp.sub(name)), "", name)

    def test_bad_files(self):
        self.assertIn("不是", self.open("x.db", b"hello, this is not a database").message)
        self.assertIn("空文件", self.open("e.db", b"").message)
        self.assertIn("不存在", self.open("none.db").message)
        self.assertTrue(self.open("x.parquet", b"PAR1 broken").message)
        self.assertTrue(self.open("y.db", b"SQLite format 3\0" + b"\xff" * 200).message)


class ParquetTest(TempCase):
    def make(self, name, sql):
        path = self.tmp.sub(name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with closing(duckdb.connect()) as conn:
            conn.execute(f"COPY ({sql}) TO '{path}' (FORMAT parquet, ROW_GROUP_SIZE 2048)")

    def test_pages_and_special_paths(self):
        name = "date=2024/it's[1].parquet".replace("'", "")
        self.make(name, "SELECT range AS n, NULL::INT AS x FROM range(10000)")
        df = self.open(name)
        t = df.describe("")
        self.assertEqual((df.message, t.total, [c.name for c in t.columns]), ("", 10000, ["n", "x"]))
        self.assertEqual(self.page(df, t, 5000, 2), [("5000", None), ("5001", None)])
        self.assertEqual(len(self.page(df, t, 9999, 10)), 1)

    def test_column_named_like_the_row_number(self):
        self.make("r.parquet", "SELECT 10 - range AS file_row_number FROM range(5)")
        self.assertEqual(self.rows(self.open("r.parquet"), start=1, count=2), [("9",), ("8",)])


class CsvTest(TempCase):
    def names(self, df):
        return [c.name for c in df.describe("").columns]

    def test_header_quotes_and_ragged_rows(self):
        df = self.open("a.csv", '\ufeffname,qty\r\n"a, b",1\r\n\r\n"two\r\nlines",2,extra\r\nx\r\n'.encode())
        self.assertEqual(self.names(df), ["name", "qty", "列 3"])
        self.assertEqual([c.numeric for c in df.describe("").columns], [False, True, False])
        self.assertEqual(self.rows(df), [("a, b", "1", ""), ("two\r\nlines", "2", "extra"), ("x", "", "")])

    def test_no_header(self):
        df = self.open("a.csv", b"2026-01-05,3500,1\n2026-01-06,3510,2\n")
        self.assertEqual((self.names(df), df.describe("").total), (["列 1", "列 2", "列 3"], 2))
        self.assertEqual(self.names(self.open("y.csv", b"city,2024,2025\nA,1,2\n")), ["city", "2024", "2025"])

    def test_gbk_and_delimiters(self):
        self.assertEqual(self.rows(self.open("g.csv", "名称;数量\n螺纹钢;5\n".encode("gbk"))), [("螺纹钢", "5")])
        self.assertEqual(self.rows(self.open("t.tsv", b"a\tb\nx,y\t2\n")), [("x,y", "2")])

    def test_pages_match_full_read(self):
        n = datafile.CSV_STEP * 2 + 50
        body = "".join(f'"r{i}\nx",{i}\n' + ("\n" if i % 7 == 0 else "") for i in range(n))
        df = self.open("big.csv", ("k,v\n" + body).encode())
        t = df.describe("")
        self.assertEqual(t.total, n)
        for start in (0, 1, datafile.CSV_STEP - 2, datafile.CSV_STEP * 2 - 1, n - 1):
            want = [(f"r{i}\nx", str(i)) for i in range(start, min(start + 5, n))]
            self.assertEqual(self.page(df, t, start, 5), want)
        self.assertEqual(self.page(df, t, n, 5), [])

    def test_unchanged_file_is_not_scanned_again(self):
        df = self.open("a.csv", b"a,b\n1,2\n")
        self.assertIs(datafile.open_data(df.path, "auto", df), df)
        write(self.tmp.path, "a.csv", b"a,b\n1,2\n3,4\n")
        self.assertEqual(datafile.open_data(df.path, "auto", df).describe("").total, 2)


class SaveCsvTest(TempCase):
    def edited(self, data, edits=None, removed=(), added=(), encoding="auto"):
        """改完保存，返回磁盘上的内容。added：新行里各列的值。"""
        df = self.open("s.csv", data, encoding)
        df.begin_edit()
        ch = Changes(df.describe(""), dict(edits or {}), {}, set(removed))
        for i, cells in enumerate(added):
            ch.added.append(f"new{i}")
            ch.edits[f"new{i}"] = cells
        df.save([ch])
        return self.disk()

    def disk(self):
        with open(self.tmp.sub("s.csv"), "rb") as f:
            return f.read()

    def test_untouched_bytes_stay_the_same(self):
        data = b'\xef\xbb\xbfa,b,c\r\n"1", x ,"q""q"\r\n\r\n"m\nn",2\n3,4,5'
        self.assertEqual(self.edited(data, {0: {1: "y"}}), data.replace(b" x ", b"y"))
        self.assertEqual(self.edited(data, {0: {0: "9"}}), data.replace(b'"1"', b'"9"'))        # 原来有引号的还带引号
        self.assertEqual(self.edited(data, {1: {2: 'k,"'}}), data.replace(b'",2\n', b'",2,"k,"""\n'))
        self.assertEqual(self.edited(data, {HEADER: {1: "名"}}), data.replace(b"a,b", "a,名".encode()))
        self.assertEqual(self.edited(data, removed=[1]), data.replace(b'"m\nn",2\n', b""))
        self.assertEqual(self.edited(data, added=[{0: "z"}, {2: "w"}]), data + b"\r\nz,,\r\n,,w")

    def test_encodings(self):
        gbk = "名,值\n甲,1\nabc,2\n".encode("gbk")
        self.assertEqual(self.edited(gbk, {1: {0: "乙"}}, added=[{0: "丙"}]), "名,值\n甲,1\n乙,2\n丙,\n".encode("gbk"))
        mixed = "名,值\n".encode("gbk") + "甲,1\n".encode()
        self.assertEqual(self.edited(mixed, {0: {1: "丁"}}), "名,值\n".encode("gbk") + "甲,丁\n".encode())
        with self.assertRaises(OSError):
            self.edited(b"a,b\n\xff\xff,1\n", {0: {1: "2"}}, encoding="utf-8")
        self.assertEqual(self.disk(), b"a,b\n\xff\xff,1\n")

    def test_single_empty_field_keeps_its_row(self):
        self.assertEqual(self.edited(b"a\nx\ny\n", {0: {0: ""}}), b'a\n""\ny\n')

    def test_edits_far_apart(self):
        n = datafile.CSV_STEP * 3
        lines = [f"r{i},{i}" for i in range(n)]
        want = list(lines)
        want[5], want[n - 1] = "r5,x", f"r{n - 1},y"
        del want[datafile.CSV_STEP]
        self.assertEqual(self.edited(("k,v\n" + "\n".join(lines) + "\n").encode(), {5: {1: "x"}, n - 1: {1: "y"}},
                                     removed=[datafile.CSV_STEP]), ("k,v\n" + "\n".join(want) + "\n").encode())

    def test_conflicts(self):
        df = self.open("s.csv", b"a,b\n1,2\n")
        ch = Changes(df.describe(""), {0: {0: "9"}})
        write(self.tmp.path, "s.csv", b"a,b\n5,5\n")
        with self.assertRaises(FileConflict):
            df.begin_edit()                         # 显示的已经不是磁盘上的内容
        write(self.tmp.path, "s.csv", b"a,b\n1,2\n")
        df.begin_edit()
        write(self.tmp.path, "s.csv", b"a,b\n0,0\n7,7\n")
        with self.assertRaises(FileConflict):
            df.save([ch])
        self.assertEqual(self.disk(), b"a,b\n0,0\n7,7\n")
        df.save([ch], force=True)
        self.assertEqual(self.disk(), b"a,b\n9,2\n")


class SaveSqliteTest(TempCase):
    def setUp(self):
        super().setUp()
        self.path = self.tmp.sub("a.db")
        make_sqlite(self.path)

    def sql(self, sql, *args):
        with closing(sqlite3.connect(self.path)) as conn:
            rows = conn.execute(sql, args).fetchall()
            conn.commit()
            return rows

    def changes(self, df, name, **kw):
        table = df.describe(name)
        before = {r.key: r.cells for r in df.fetch(table, 0, 100)}
        return Changes(table, before=before, **kw)

    def test_save_several_tables_and_types(self):
        self.sql("CREATE TABLE raw (x, y)")
        self.sql("INSERT INTO raw VALUES (1.5, 'text')")
        df = self.open("a.db")
        big = self.changes(df, "big", edits={2: {0: "20", 1: None}, "n": {1: "new"}}, removed={1}, added=["n", "empty"])
        raw = self.changes(df, "raw", edits={1: {0: "2.5", 1: "7"}})
        df.save([big, raw])
        self.assertEqual(self.sql("SELECT rowid, * FROM big"),
                         [(2, 20, None), (3, 2, "n2"), (4, None, "new"), (5, None, None)])
        self.assertEqual(self.sql("SELECT * FROM raw"), [(2.5, "7")])       # 原来是什么类型还是什么类型

    def test_failed_save_changes_nothing(self):
        self.sql("CREATE UNIQUE INDEX u ON big (id)")
        df = self.open("a.db")
        ch = self.changes(df, "big", edits={2: {0: "2"}}, removed={1})
        with self.assertRaisesRegex(OSError, "UNIQUE"):
            df.save([ch])
        self.assertEqual(len(self.sql("SELECT * FROM big")), 3)

    def test_conflicts(self):
        df = self.open("a.db")
        ch = self.changes(df, "big", edits={1: {1: "mine"}})
        self.sql("UPDATE big SET name = 'other', id = 50 WHERE rowid = 1")
        with self.assertRaises(FileConflict):
            df.save([ch])
        df.disk = datafile._disk_state(self.path)       # 就算大小、修改时间没看出变化
        with self.assertRaises(FileConflict):
            df.save([ch])
        self.assertEqual(self.sql("SELECT * FROM big")[0], (50, "other"))
        df.save([ch], force=True)
        self.assertEqual(self.sql("SELECT * FROM big")[0], (50, "mine"))    # 别人改的其它单元格还在

    def test_wal_database_leaves_no_files(self):
        make_sqlite(self.tmp.sub("w.db"), wal=True)
        df = self.open("w.db")
        df.save([self.changes(df, "big", edits={1: {1: "x"}})])
        self.assertEqual(sorted(os.listdir(self.tmp.path)), ["a.db", "w.db"])
        self.assertEqual(self.rows(self.open("w.db"), "big")[0], ("0", "x"))

    def test_readonly_tables(self):
        self.sql("CREATE TABLE k (a TEXT PRIMARY KEY) WITHOUT ROWID")
        self.sql("CREATE TABLE g (rowid TEXT, d AS (rowid || '!'))")
        self.sql("INSERT INTO g VALUES ('r')")
        df = self.open("a.db")
        self.assertIn("rowid", df.describe("k").readonly)
        self.assertEqual(df.describe("v").readonly, "视图")
        g = df.describe("g")
        self.assertEqual((g.readonly, g.rowid, [c.editable for c in g.columns]), ("", "_rowid_", [True, False]))
        self.assertEqual(self.page(df, g, 0, 1), [("r", "r!")])


class DataViewTest(support.QtTestCase):
    def setUp(self):
        self.runner = AsyncRunner()
        self.addCleanup(self.runner.shutdown)
        self.tmp = TempDir()
        self.addCleanup(self.tmp.cleanup)
        self.area = DocArea(self.runner, ViewOptions(), FileDocument, "empty")
        self.addCleanup(self.area.deleteLater)
        self.area.resize(600, 300)
        self.area.show()
        self.asked: list[tuple] = []
        self.answer = ""
        self.area.ask_conflict = self.ask
        self.area.ask_unsaved = self.ask
        self.area.show_error = lambda *a: self.asked.append(a[1:])

    def ask(self, *args):
        self.asked.append(args[1:])
        return self.answer

    def open(self, name):
        path = self.tmp.sub(name)
        doc = self.area.open_doc(name, name, name, "file", data_loader(path), "",
                                 view_factory=lambda: DataDocument(self.runner))
        wait_until(lambda: doc.sig is not None)
        return doc

    def text(self, view, row, col=0):
        """单元格里的文字；还没取到就等。"""
        wait_until(lambda: view.model.data(view.model.index(row, col)) is not None)
        return view.model.data(view.model.index(row, col))

    def refresh(self, doc):
        self.area.reload_all()
        wait_until(lambda: doc.task_id is None)

    def test_switch_tables_scroll_and_refresh(self):
        make_sqlite(self.tmp.sub("a.db"), rows=BLOCK * 3)
        doc = self.open("a.db")
        view = doc.view
        assert isinstance(view, DataDocument)
        wait_until(lambda: view.stack.currentIndex() == 1)
        self.assertEqual([b.text() for b in view.tabs.buttons.values()], ["big", 'odd "name', "v"])
        self.assertTrue(view.title.isHidden())                      # 表名旁边不重复文件名
        self.assertEqual(self.text(view, BLOCK * 3 - 1, 1), f"n{BLOCK * 3 - 1}")
        self.assertIn(f"{BLOCK * 3:,} 行", view.info.text())

        view.tabs.buttons["v"].click()
        wait_until(lambda: view.model.table.name == "v")
        view.grid.scrollToBottom()
        pos = view.grid.verticalScrollBar().value()
        self.assertGreater(pos, 0)
        with closing(sqlite3.connect(self.tmp.sub("a.db"))) as conn:
            conn.execute("INSERT INTO big VALUES (7, 'x')")
            conn.commit()
        self.refresh(doc)
        wait_until(lambda: view.model.rowCount() == BLOCK * 3 + 1)
        self.assertEqual(view.tabs.current, "v")            # 还是原来的表、原来的位置
        self.assertEqual(view.grid.verticalScrollBar().value(), pos)
        self.assertEqual(self.text(view, BLOCK * 3), "14")

    def test_copy(self):
        write(self.tmp.path, "a.csv", b"a,b,c\n1,x y,3\n4,,6\n")
        view = self.open("a.csv").view
        assert isinstance(view, DataDocument)
        grid, model = view.grid, view.model
        wait_until(lambda: model.rowCount() == 2)
        clip = QGuiApplication.clipboard()
        for cells, header, want in (([(0, 1)], False, "x y"),
                                    ([(0, 0), (0, 1), (1, 0), (1, 1)], True, "a\tb\n1\tx y\n4\t"),
                                    ([(0, 0), (1, 2)], False, "1\t\n\t6")):
            clip.setText("")
            grid.clearSelection()
            for r, c in cells:
                grid.selectionModel().select(model.index(r, c), QItemSelectionModel.SelectionFlag.Select)
            view.copy_selection(header)
            wait_until(lambda: clip.text() != "")
            self.assertEqual(clip.text(), want)

    def data_view(self, name) -> tuple:
        doc = self.open(name)
        view = doc.view
        assert isinstance(view, DataDocument)
        wait_until(lambda: view.stack.currentIndex() == 1)
        self.text(view, 0)
        return doc, view

    def all_text(self, view):
        m = view.model
        return [[self.text(view, r, c) for c in range(m.columnCount())] for r in range(m.rowCount())]

    def disk(self, name):
        with open(self.tmp.sub(name), "rb") as f:
            return f.read()

    def select(self, view, *cells):
        view.grid.clearSelection()
        for r, c in cells:
            view.grid.selectionModel().select(view.model.index(r, c), QItemSelectionModel.SelectionFlag.Select)

    def test_type_and_save_csv(self):
        write(self.tmp.path, "a.csv", b"a,b\n1,2\n3,4\n")
        doc, view = self.data_view("a.csv")
        index = view.model.index(0, 1)
        view.grid.setCurrentIndex(index)
        view.grid.edit(index)                           # 打开编辑框又关上：不算修改
        view.finish_editing()
        self.assertFalse(view.is_modified())
        view.grid.edit(index)
        editor = view.grid.indexWidget(index)
        assert isinstance(editor, QLineEdit)
        editor.setText("x")
        self.assertTrue(self.area.save_current())       # 还没按回车就 Ctrl+S，也要存进去
        self.assertEqual(self.disk("a.csv"), b"a,b\n1,x\n3,4\n")
        self.assertFalse(view.is_modified())
        self.assertEqual(self.area.tabbar.tabText(0), "a.csv")
        self.refresh(doc)
        self.assertEqual(self.all_text(view), [["1", "x"], ["3", "4"]])

    def test_undo_rows_paste_and_header(self):
        write(self.tmp.path, "a.csv", b"a,b\n1,2\n3,4\n")
        _doc, view = self.data_view("a.csv")
        QGuiApplication.clipboard().setText("p\tq\ttoo wide\nr\ts\n")
        self.select(view, (1, 0))
        view.paste()                                    # 超出末尾的部分变成新行
        self.assertEqual(self.all_text(view), [["1", "2"], ["p", "q"], ["r", "s"]])
        self.assertIn("●", self.area.tabbar.tabText(0))
        view.undo()
        self.assertEqual(self.all_text(view), [["1", "2"], ["3", "4"]])
        self.assertFalse(view.is_modified())
        view.undo(redo=True)
        self.select(view, (0, 0))
        view.toggle_removed()
        view.toggle_removed()
        view.toggle_removed()
        view.rename_column(1, "B")
        self.select(view, (1, 1))
        view.clear_cells()
        self.assertTrue(self.area.save_current())
        self.assertEqual(self.disk("a.csv"), b"a,B\np,\nr,s\n")

    def test_edits_in_several_sqlite_tables(self):
        make_sqlite(self.tmp.sub("a.db"))
        _doc, view = self.data_view("a.db")
        self.assertTrue(view.model.setData(view.model.index(1, 1), "changed"))
        view.tabs.buttons['odd "name'].click()
        wait_until(lambda: view.model.table.name == 'odd "name')
        self.text(view, 0)
        self.assertFalse(view.model.setData(view.model.index(0, 0), ""))        # NULL 原样关上还是 NULL
        self.assertIn("二进制", view.model.why_readonly(view.model.index(0, 1)))
        view.model.setData(view.model.index(0, 0), "5")
        view.tabs.buttons["big"].click()                                        # 换表不丢修改
        wait_until(lambda: view.model.table.name == "big")
        self.assertEqual(self.text(view, 1, 1), "changed")
        self.assertTrue(self.area.save_current())
        with closing(sqlite3.connect(self.tmp.sub("a.db"))) as conn:
            self.assertEqual(conn.execute("SELECT name FROM big").fetchall(), [("n0",), ("changed",), ("n2",)])
            self.assertEqual(conn.execute('SELECT a FROM "odd ""name"').fetchone(), (5,))
        view.tabs.buttons["v"].click()
        wait_until(lambda: view.model.table.name == "v")
        self.assertFalse(view.model.setData(view.model.index(0, 0), "1"))

    def test_external_change_asks_before_saving(self):
        write(self.tmp.path, "a.csv", b"a,b\n1,2\n")
        doc, view = self.data_view("a.csv")
        view.model.setData(view.model.index(0, 0), "mine")
        write(self.tmp.path, "a.csv", b"a,b\n1,2\n8,8\n")
        self.assertFalse(self.area.save_current())              # 没刷新过，保存时才发现
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(self.disk("a.csv"), b"a,b\n1,2\n8,8\n")
        self.refresh(doc)
        self.assertFalse(view.notice.isHidden())
        self.assertEqual(self.text(view, 0), "mine")
        view.notice.keep_btn.click()
        self.assertTrue(self.area.save_current())
        self.assertEqual((len(self.asked), self.disk("a.csv")), (1, b"a,b\nmine,2\n"))

        view.model.setData(view.model.index(0, 0), "again")
        write(self.tmp.path, "a.csv", b"a,b\nother,2\n")
        self.answer = "reload"
        self.assertFalse(self.area.save_current())
        wait_until(lambda: doc.task_id is None and self.text(view, 0) == "other")
        self.assertFalse(view.is_modified())

    def test_external_change_in_sqlite(self):
        make_sqlite(self.tmp.sub("a.db"))
        doc, view = self.data_view("a.db")
        view.model.setData(view.model.index(2, 1), "mine")
        with closing(sqlite3.connect(self.tmp.sub("a.db"))) as conn:
            conn.execute("DELETE FROM big WHERE id = 0")
            conn.commit()
        self.refresh(doc)
        self.assertFalse(view.notice.isHidden())
        view.notice.keep_btn.click()
        wait_until(lambda: view.model.rowCount() == 2)
        self.assertEqual(self.all_text(view), [["1", "n1"], ["2", "mine"]])     # 跟着那一行走，不是跟着行号
        self.assertTrue(self.area.save_current())
        self.assertEqual(self.all_text(view), [["1", "n1"], ["2", "mine"]])
        self.assertEqual(self.asked, [])

    def test_table_names_wrap(self):
        with closing(sqlite3.connect(self.tmp.sub("m.db"))) as conn:
            for i in range(200):
                conn.execute(f"CREATE TABLE table_{i:03} (x)")
        view = self.open("m.db").view
        assert isinstance(view, DataDocument)
        self.app.processEvents()
        boxes = [b.geometry() for b in view.tabs.buttons.values()]
        self.assertGreater(boxes[-1].top(), boxes[0].top())
        self.assertLessEqual(max(b.right() for b in boxes), view.tabs.viewport().width())
        self.assertLess(view.tabs.height(), 200)

    def test_messages(self):
        write(self.tmp.path, "x.db", b"plain text, not a database")
        view = self.open("x.db").view
        assert isinstance(view, DataDocument)
        self.assertIn("不是", view.msg_label.text())
        self.assertFalse(view.tabs.isVisible())
        write(self.tmp.path, "bin.csv", b"")
        empty = self.open("bin.csv").view
        assert isinstance(empty, DataDocument)
        wait_until(lambda: empty.msg_label.text() == "空文件。")
        self.area.close_all()


if __name__ == "__main__":
    unittest.main()
