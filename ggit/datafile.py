"""数据文件：预览 SQLite / DuckDB 数据库、Parquet、CSV，修改 SQLite 和 CSV。不依赖界面库。

  * 每次读取都重新打开、读完就关：ggit 常驻后台，一直占着文件会让别的程序删不掉、git 换不了分支
  * 预览时只读打开，不写入，也不在旁边留下 -wal / -shm 之类的文件
  * 按行号一段一段地取（fetch），文件再大也不会整个读进内存
  * 保存（save）只写真正改过的内容：SQLite 在一个事务里更新那几个单元格；CSV 没改过的字段一字节不变。
    写之前先核对磁盘上的文件，被别的程序改过就抛 FileConflict，由用户决定
SQLite 和 CSV 只用标准库；Parquet 和 DuckDB 数据库需要 duckdb 包（没装时只有这两种看不了）。
"""
from __future__ import annotations

import csv
import hashlib
import io
import os
import re
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from typing import IO, Any, NamedTuple
from urllib.parse import quote

from .cancel import GitCancelledError, get_current_cancel_token
from .fileutil import BINARY_PROBE, BINARY_TEXT, FileConflict, save_file
from .gitcore import ENC_AUTO, decode_line

CSV_EXTS = {".csv", ".tsv"}
DB_EXTS = {".db", ".db3", ".sqlite", ".sqlite3", ".duckdb", ".ddb"}
PARQUET_EXTS = {".parquet", ".pq"}

MAX_CELL = 2000                 # 预览时一个单元格最多取这么多字符（复制时取完整内容）
MAX_BLOB = 32                   # 二进制内容最多显示这么多字节
CSV_STEP = 1024                 # CSV 每隔这么多行记一次位置，取数时从最近的位置开始读
MAX_CSV_SECONDS = 10.0          # CSV 要从头扫一遍才知道有多少行，最多扫这么久
MAX_COLUMNS = 2000
MAX_CSV_EDIT = 256 * 1024 * 1024    # 编辑 CSV 时要把整个文件留在内存里，再大就只能看

Cell = str | None               # None = NULL
Key = int | str                 # 一行的身份：SQLite 是 rowid，其它是行号；还没保存的新行是字符串
HEADER = "header"               # CSV 的表头那一行


class Row(NamedTuple):
    key: Key
    cells: tuple[Cell, ...]


class Partial(str):
    """只是用来显示的文字，不是完整的原值（太长被截断、二进制）：不能拿来编辑。"""

csv.field_size_limit(16 * 1024 * 1024)

_NUMBER = re.compile(r"[+-]?(\d[\d,]*\.?\d*|\.\d+)([eE][+-]?\d+)?%?")
_YEAR = re.compile(r"(19|20)\d\d")
_DATE = re.compile(r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}([ T].*)?|\d{8} \d{1,2}:\d{2}.*")


class DataError(Exception):
    """打不开的原因，直接显示给用户。"""


@dataclass
class Column:
    name: str
    type: str = ""
    numeric: bool = False       # 数值列靠右对齐
    editable: bool = True       # 计算列（GENERATED）不能改


@dataclass
class Table:
    name: str
    columns: list[Column] = field(default_factory=list)
    total: int = 0
    readonly: str = ""          # 非空：不能编辑的原因
    blank: Cell = None          # 新行里还没填的单元格
    rowid: str = ""             # SQLite：这个表的 rowid 用什么名字取
    header: bool = False        # 列名是文件里的一行，可以改（CSV）


@dataclass
class Changes:
    """一个表里还没保存的修改。"""
    table: Table
    edits: dict[Key, dict[int, Cell]] = field(default_factory=dict)
    before: dict[Key, tuple[Cell, ...]] = field(default_factory=dict)   # 改过的行原来的内容
    removed: set[Key] = field(default_factory=set)
    added: list[Key] = field(default_factory=list)

    def new_rows(self) -> list[dict[int, Cell]]:
        return [self.edits.get(k, {}) for k in self.added if k not in self.removed]

    def old_edits(self) -> dict[Key, dict[int, Cell]]:
        """原有的行里改过的单元格（要删的行不算）。"""
        skip = self.removed.union(self.added)
        return {k: cells for k, cells in self.edits.items() if cells and k not in skip}

    def old_removed(self) -> set[Key]:
        return self.removed.difference(self.added)

    @property
    def empty(self) -> bool:
        return not (self.old_removed() or self.new_rows() or self.old_edits())


class DataFile:
    """一个打开过的数据文件。各方法都在后台线程里调用。"""
    kind = ""

    def __init__(self, path: str) -> None:
        self.path = path
        self.encoding = ENC_AUTO
        self.disk: object = None        # 磁盘上文件的大小、修改时间
        self.size = 0
        self.missing = False
        self.message = ""               # 非空：无法预览的原因
        self.tables: list[str] = [""]   # 不是数据库的文件只有一个没有名字的表
        self.note = ""                  # 附加说明（编码、没读全……）

    @property
    def key(self) -> object:
        """文件和编码都没变时 key 不变。"""
        return self.encoding, self.disk

    def describe(self, table: str) -> Table:
        """列和总行数。"""
        raise NotImplementedError

    def fetch(self, table: Table, start: int, count: int, full: bool = False) -> list[Row]:
        """从第 start 行（从 0 开始）起取 count 行。full：不截断很长的单元格。"""
        raise NotImplementedError

    # ---- 编辑 ----
    def begin_edit(self) -> None:
        """第一次修改之前调用。磁盘上的文件已经和显示的不一样时抛 FileConflict。"""

    def matches(self, other: DataFile) -> bool:
        """有没保存的修改时又读了一遍磁盘（other）：内容是不是还和保存时预期的一样。"""
        return not other.message and other.disk == self.disk

    def accept(self, other: DataFile) -> None:
        """用户知道磁盘上变成了 other，仍要保留自己的修改：保存时不再为这次变化报冲突。"""
        self.disk = other.disk

    def save(self, changes: list[Changes], force: bool = False) -> None:
        """写回磁盘。文件被别的程序改过抛 FileConflict（force：不管），写不进去抛 OSError。"""
        raise OSError(f"{self.kind} 文件只能查看")


def is_csv(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in CSV_EXTS


def is_data_file(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in CSV_EXTS | DB_EXTS | PARQUET_EXTS


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _clip(text: str, full: bool) -> str:
    return text if full or len(text) <= MAX_CELL else Partial(text[:MAX_CELL] + "…")


def _check_cancelled() -> None:
    token = get_current_cancel_token()
    if token and token.cancelled:
        raise GitCancelledError("操作已取消")


# ---------------------------------------------------------------- SQLite
class SqliteFile(DataFile):
    kind = "SQLite"

    def __init__(self, path: str) -> None:
        super().__init__(path)
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view') "
                                "AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY type, name").fetchall()
        self.tables = [r[0] for r in rows]

    def _uri(self, mode: str) -> str:
        full = os.path.abspath(self.path).replace("\\", "/")
        return f"file://{quote(full if full.startswith('/') else '/' + full)}?{mode}"

    def _connect(self) -> sqlite3.Connection:
        with open(self.path, "rb") as f:
            wal = f.read(20)[18:20] == b"\x02\x02"
        # WAL 模式的库就算只读打开也会建 -shm 文件；没有 -wal 说明没人在写，当作不变的文件读就不会建
        mode = "immutable=1" if wal and not _file_size(self.path + "-wal") else "mode=ro"
        conn = sqlite3.connect(self._uri(mode), uri=True, timeout=2)
        conn.text_factory = decode_line             # 库里可能存了 GBK 文字，默认会直接报错
        token = get_current_cancel_token()
        if token:                                   # 标签关掉了：正在跑的慢查询马上停
            conn.set_progress_handler(lambda: token.cancelled, 20000)
        return conn

    def describe(self, table: str) -> Table:
        with closing(self._connect()) as conn:
            # hidden：1 是虚拟表的内部列，SELECT * 也不包含它；2、3 是计算列
            info = conn.execute(f"PRAGMA table_xinfo({_ident(table)})").fetchall()
            columns = [Column(r[1], r[2] or "", _sqlite_numeric(r[2] or ""), not r[6]) for r in info if r[6] != 1]
            total = conn.execute(f"SELECT COUNT(*) FROM {_ident(table)}").fetchone()[0]
            t = Table(table, columns[:MAX_COLUMNS], total)
            t.rowid, t.readonly = self._rowid(conn, table, {r[1].lower() for r in info})
        if not t.readonly and not os.access(self.path, os.W_OK):
            t.readonly = "文件有只读属性"
        return t

    @staticmethod
    def _rowid(conn: sqlite3.Connection, table: str, names: set[str]) -> tuple[str, str]:
        """(rowid 的名字, 不能编辑的原因)。保存时靠 rowid 认行，没有它就不能编辑。"""
        kind, sql = conn.execute("SELECT type, sql FROM sqlite_master WHERE name = ? AND type IN ('table', 'view')",
                                 (table,)).fetchone()
        if kind == "view":
            return "", "视图"
        if re.match(r"\s*CREATE\s+VIRTUAL", sql or "", re.IGNORECASE):
            return "", "虚拟表"
        name = next((n for n in ("rowid", "_rowid_", "oid") if n not in names), "")     # 可能被同名的列占了
        try:
            conn.execute(f"SELECT {name or 'x'} FROM {_ident(table)} LIMIT 0")
        except sqlite3.OperationalError:
            return "", "没有 rowid 的表"
        return name, "" if name else "没有 rowid 的表"

    def fetch(self, table: Table, start: int, count: int, full: bool = False) -> list[Row]:
        cols = ", ".join(_sqlite_expr(c.name, full) for c in table.columns)
        order = f" ORDER BY {table.rowid}" if table.rowid else ""
        with closing(self._connect()) as conn:
            rows = conn.execute(f"SELECT {table.rowid or 0}, {cols} FROM {_ident(table.name)}{order} LIMIT ? OFFSET ?",
                                (count, start))
            return [Row(row[0] if table.rowid else n, tuple(_sqlite_text(v, full) for v in row[1:]))
                    for n, row in enumerate(rows, start)]

    # ---- 保存 ----
    def save(self, changes: list[Changes], force: bool = False) -> None:
        if not os.path.exists(self.path):
            raise OSError("数据库文件已被删除，没法把修改写回去。")
        try:
            with closing(sqlite3.connect(self._uri("mode=rw"), uri=True, timeout=3, isolation_level=None)) as conn:
                conn.text_factory = decode_line
                conn.execute("BEGIN IMMEDIATE")     # 先拿到写锁再核对，核对完到写入之间就没有别人能改
                if not force and _disk_state(self.path) != self.disk:
                    raise FileConflict(deleted=False)
                for ch in changes:
                    self._write(conn, ch, force)
                conn.execute("COMMIT")              # 中途出错：没有 COMMIT，关闭连接时全部撤销
        except sqlite3.Error as e:
            raise OSError(f"SQLite：{e}") from e

    @staticmethod
    def _write(conn: sqlite3.Connection, ch: Changes, force: bool) -> None:
        t, table = ch.table, _ident(ch.table.name)
        conn.executemany(f"DELETE FROM {table} WHERE {t.rowid} = ?", [(k,) for k in ch.old_removed()])
        for key, cells in ch.old_edits().items():
            names = [t.columns[c].name for c in cells]
            shown = ", ".join(f"{_sqlite_expr(n, False)}, typeof({_ident(n)})" for n in names)
            now = conn.execute(f"SELECT {shown} FROM {table} WHERE {t.rowid} = ?", (key,)).fetchone()
            if now is None and force:
                raise OSError(f"表 {t.name} 里有一行你改过的数据已被别的程序删除，没有写入任何修改。")
            # 修改时间不一定可靠（别的程序一直开着文件时更新得晚），所以再比一次要覆盖的单元格
            if now is None or (not force and any(_sqlite_text(now[i * 2], False) != ch.before[key][c]
                                                 for i, c in enumerate(cells))):
                raise FileConflict(deleted=False)
            values = [_sqlite_value(v, t.columns[c].type, now[i * 2 + 1]) for i, (c, v) in enumerate(cells.items())]
            sets = ", ".join(f"{_ident(n)} = ?" for n in names)
            conn.execute(f"UPDATE {table} SET {sets} WHERE {t.rowid} = ?", (*values, key))
        for cells in ch.new_rows():
            if not cells:
                conn.execute(f"INSERT INTO {table} DEFAULT VALUES")
                continue
            names = [_ident(t.columns[c].name) for c in cells]
            values = [_sqlite_value(v, t.columns[c].type, "null") for c, v in cells.items()]
            conn.execute(f"INSERT INTO {table} ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})", values)


def _sqlite_expr(name: str, full: bool) -> str:
    c = _ident(name)
    # 多取一个，好知道后面还有没有；一整块大字段读进来又慢又占内存
    return c if full else (f"CASE typeof({c}) WHEN 'blob' THEN substr({c}, 1, {MAX_BLOB + 1}) "
                           f"WHEN 'text' THEN substr({c}, 1, {MAX_CELL + 1}) ELSE {c} END")


def _sqlite_value(text: Cell, decl: str, old_type: str) -> object:
    """输入的文字存成什么。列声明了类型时 SQLite 自己会转换；没声明的，像数字就存数字（原来是文字的除外）。"""
    if text is None or old_type == "text" or (decl and "BLOB" not in decl.upper()):
        return text
    if re.fullmatch(r"-?(0|[1-9]\d{0,17})", text):
        return int(text)
    return float(text) if re.fullmatch(r"-?(0|[1-9]\d*)\.\d+([eE][+-]?\d+)?", text) else text


def _sqlite_numeric(decl: str) -> bool:
    decl = decl.upper()
    return any(t in decl for t in ("INT", "REAL", "FLOA", "DOUB", "NUMERIC", "DECIMAL"))


def _sqlite_text(value: Any, full: bool) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        more = not full and len(value) > MAX_BLOB
        return Partial("0x" + (value[:MAX_BLOB] if more else value).hex() + ("…" if more else ""))
    return _clip(str(value), full)


# ---------------------------------------------------------------- DuckDB / Parquet
_DUCK_NUMERIC = re.compile(r"U?(TINY|SMALL|BIG|HUGE)?INT(EGER)?|FLOAT|DOUBLE|DECIMAL.*")


class _DuckFile(DataFile):
    """用 duckdb 读的文件。取值都在 SQL 里转成文字：小数、时间、嵌套类型的写法和 duckdb 自己显示的一样。"""

    def _connect(self) -> Any:
        try:
            import duckdb
        except ImportError as e:
            raise DataError(f"预览 {self.kind} 需要 duckdb：\npip install duckdb\n\n（{e}）") from None
        # 看一个文件不应该联网下载扩展
        config: dict[str, str | bool | int | float | list[str]] = {
            "autoinstall_known_extensions": "false", "autoload_known_extensions": "false"}
        db = self._database()
        return duckdb.connect(db, read_only=db != ":memory:", config=config)

    def _database(self) -> str:
        return self.path

    def _query(self, sql: str) -> list[tuple]:
        with closing(self._connect()) as conn:
            return conn.execute(sql).fetchall()

    def _source(self, table: str) -> str:
        raise NotImplementedError

    def describe(self, table: str) -> Table:
        src = self._source(table)
        info = self._query(f"DESCRIBE SELECT * FROM {src}")
        columns = [Column(r[0], r[1], bool(_DUCK_NUMERIC.fullmatch(r[1]))) for r in info]
        return Table(table, columns[:MAX_COLUMNS], self._query(f"SELECT COUNT(*) FROM {src}")[0][0],
                     readonly=f"{self.kind} 只能查看")

    def _page(self, table: Table, start: int, count: int) -> str:
        """FROM 后面的部分：只取这一段行。"""
        return f"{self._source(table.name)} LIMIT {count} OFFSET {start}"

    def fetch(self, table: Table, start: int, count: int, full: bool = False) -> list[Row]:
        def expr(name: str) -> str:
            text = f"CAST({_ident(name)} AS VARCHAR)"
            return text if full else f"left({text}, {MAX_CELL + 1})"
        cols = ", ".join(expr(c.name) for c in table.columns)
        rows = self._query(f"SELECT {cols} FROM {self._page(table, start, count)}")
        return [Row(n, tuple(None if v is None else _clip(v, full) for v in row)) for n, row in enumerate(rows, start)]


class DuckdbFile(_DuckFile):
    kind = "DuckDB"

    def __init__(self, path: str) -> None:
        super().__init__(path)
        rows = self._query("SELECT schema_name, table_name, 0 AS v FROM duckdb_tables() WHERE NOT internal UNION ALL "
                           "SELECT schema_name, view_name, 1 FROM duckdb_views() WHERE NOT internal ORDER BY v, 1, 2")
        self._names = {(t if s == "main" else f"{s}.{t}"): f"{_ident(s)}.{_ident(t)}" for s, t, _ in rows}
        self.tables = list(self._names)

    def _source(self, table: str) -> str:
        return self._names[table]


class ParquetFile(_DuckFile):
    kind = "Parquet"
    ROW = "file_row_number"

    def __init__(self, path: str) -> None:
        super().__init__(path)
        self._query(f"DESCRIBE SELECT * FROM {self._source('')}")      # 文件坏了、没装 duckdb：打开时就说明

    def _database(self) -> str:
        return ":memory:"

    def _source(self, table: str, extra: str = "") -> str:
        # 文件名里的 * ? [ 会被当成通配符；所在目录叫 date=2024 时也不要多出一列 date
        path = re.sub(r"([*?\[])", r"[\1]", os.path.abspath(self.path)).replace("'", "''")
        return f"read_parquet('{path}', hive_partitioning=false{extra})"

    def _page(self, table: Table, start: int, count: int) -> str:
        if any(c.name.lower() == self.ROW for c in table.columns):
            return super()._page(table, start, count)
        # 按行号取能跳过不相关的 row group，翻到几百万行之后也一样快
        return (f"{self._source('', f', {self.ROW}=true')} "
                f"WHERE {self.ROW} >= {start} AND {self.ROW} < {start + count} ORDER BY {self.ROW}")


# ---------------------------------------------------------------- CSV
class CsvFile(DataFile):
    """行的 key 是数据行号（表头不算）。开始编辑时把整个文件留一份在内存里，之后都从这一份读：
    外部再怎么改，行号都对得上，选“覆盖”时也能写出完整的内容。
    """
    kind = "CSV"

    def __init__(self, path: str, encoding: str = ENC_AUTO) -> None:
        super().__init__(path)
        self.encoding = encoding
        self._raw: bytes | None = None
        self._offsets: list[int] = []           # 第 0、CSV_STEP、2*CSV_STEP… 条记录在文件里的位置
        self._delimiter = ","
        self._codec = "utf-8"
        self._eol = "\n"
        self._records = 0
        self._width = 0
        self._head: list[list[str]] = []        # 开头的一些记录，用来判断表头和数值列
        self.digest: bytes | None = None        # 打开时的内容
        try:
            self._scan()
        except csv.Error as e:
            raise DataError(f"无法按表格解析：{e}") from e
        self._expected: bytes | None = self.digest    # 保存时磁盘上应该是什么（None：应该不存在）
        self._header = bool(self._head) and _looks_like_header(self._head[0])

    def _open(self) -> IO[bytes]:
        return open(self.path, "rb") if self._raw is None else io.BytesIO(self._raw)

    def _read(self, f: IO[bytes], seen: Callable[[bytes], None] | None = None) -> Iterator[tuple[int, list[str]]]:
        """从 f 的当前位置起逐条读：(这条记录之后的位置, 各个字段)；空行的字段是空列表。seen：每读一行就交给它。"""
        pos = f.tell()

        def lines() -> Iterator[str]:
            nonlocal pos
            for raw in f:
                pos += len(raw)
                if seen:
                    seen(raw)
                yield decode_line(raw, self.encoding)
        for rec in csv.reader(lines(), delimiter=self._delimiter):
            yield pos, rec

    def _scan(self) -> None:
        deadline = time.monotonic() + MAX_CSV_SECONDS
        digest = hashlib.blake2b(digest_size=16)
        auto = self.encoding in ("", ENC_AUTO)
        if not auto:
            self._codec = self.encoding

        def seen(raw: bytes) -> None:
            digest.update(raw)
            if auto and self._codec == "utf-8" and not raw.isascii():
                try:
                    raw.decode("utf-8")
                except UnicodeDecodeError:
                    self._codec = "gb18030"
        with self._open() as f:
            head = f.read(BINARY_PROBE)
            if b"\0" in head:
                raise DataError(_NOT_CSV)
            start = 3 if head.startswith(b"\xef\xbb\xbf") else 0
            digest.update(head[:start])
            f.seek(start)
            first = f.readline()
            self._eol = "\r\n" if first.endswith(b"\r\n") else "\n"
            self._delimiter = _guess_delimiter(self.path, first)
            f.seek(start)
            for end, rec in self._read(f, seen):
                if rec:
                    if self._records % CSV_STEP == 0:
                        _check_cancelled()
                        if time.monotonic() > deadline:
                            self.note = "文件太大，只列出了前面的行"
                            break
                        self._offsets.append(start)
                    if len(self._head) < 200:
                        self._head.append(rec)
                    self._records += 1
                    self._width = max(self._width, len(rec))
                start = end
        self.digest = digest.digest()

    def describe(self, table: str) -> Table:
        names = self._head[0] if self._header else []
        data = self._head[1:] if self._header else self._head
        columns = []
        for i in range(min(self._width, MAX_COLUMNS)):
            name = names[i].strip() if i < len(names) else ""
            values = [r[i].strip() for r in data if i < len(r) and r[i].strip()]
            columns.append(Column(name or f"列 {i + 1}", "",
                                  bool(values) and all(_NUMBER.fullmatch(v) for v in values)))
        readonly = ("文件太大" if self.note or self.size > MAX_CSV_EDIT else
                    "" if os.access(self.path, os.W_OK) or self._raw is not None else "文件有只读属性")
        return Table(table, columns, self._records - self._header, readonly, blank="", header=self._header)

    def fetch(self, table: Table, start: int, count: int, full: bool = False) -> list[Row]:
        first = start + self._header
        last = min(first + count, self._records)
        if first >= last:
            return []
        out: list[Row] = []
        width = len(table.columns)
        with self._open() as f:
            f.seek(self._offsets[first // CSV_STEP])
            n = first // CSV_STEP * CSV_STEP
            for _, rec in self._read(f):
                if not rec:
                    continue
                if n >= first:
                    cells = [_clip(v, full) for v in rec[:width]]
                    out.append(Row(n - self._header, tuple(cells + [""] * (width - len(cells)))))
                n += 1
                if n >= last:
                    break
        return out

    # ---- 编辑 / 保存 ----
    def begin_edit(self) -> None:
        if self._raw is None:
            raw = _read_bytes(self.path)
            if _digest(raw) != self.digest:
                raise FileConflict(deleted=raw is None)
            self._raw = raw

    def matches(self, other: DataFile) -> bool:
        if other.missing:                       # 保存会重新创建它
            self._expected = None
            return False
        if not isinstance(other, CsvFile):
            return False
        if other.digest == self.digest:         # 没变，或者又变回去了
            self._expected = self.digest
        return other.digest == self._expected

    def accept(self, other: DataFile) -> None:
        if isinstance(other, CsvFile):
            self._expected = other.digest

    def save(self, changes: list[Changes], force: bool = False) -> None:
        current = _read_bytes(self.path)
        if not force and _digest(current) != self._expected:
            raise FileConflict(deleted=current is None)
        for ch in changes:                      # 只有一个表
            save_file(self.path, self._build(ch), current, force=force)

    def _build(self, ch: Changes) -> bytes:
        """改完之后整个文件的内容：没改过的记录原样照抄。"""
        assert self._raw is not None
        raw, edits, removed = self._raw, ch.old_edits(), ch.old_removed()
        touched = {(0 if isinstance(k, str) else k + self._header) // CSV_STEP for k in removed.union(edits)}
        out = [raw[:self._offsets[0]]]
        for i, begin in enumerate(self._offsets):
            end = self._offsets[i + 1] if i + 1 < len(self._offsets) else len(raw)
            if i not in touched:
                out.append(raw[begin:end])
                continue
            f = io.BytesIO(raw)
            f.seek(begin)
            at, n = begin, i * CSV_STEP
            for stop, rec in self._read(f):
                piece = raw[at:stop]
                if rec:
                    key: Key = HEADER if self._header and n == 0 else n - self._header
                    n += 1
                    if key in removed:
                        piece = b""
                    elif key in edits:
                        piece = self._edit_record(piece, rec, edits[key], n)
                out.append(piece)
                at = stop
                if at >= end:
                    break
        data = b"".join(out)
        new = [self._new_record(cells) for cells in ch.new_rows()]
        if not new:
            return data
        eol = self._eol.encode()
        last = data.endswith(b"\n") or not data
        return data + (b"" if last else eol) + eol.join(new) + (eol if last else b"")

    def _edit_record(self, piece: bytes, rec: list[str], cells: dict[int, Cell], number: int) -> bytes:
        body = piece.rstrip(b"\r\n")
        codec = self._codec
        if self.encoding in ("", ENC_AUTO):     # 和显示时一样：这一行能按 UTF-8 解码就是 UTF-8
            try:
                if not body.isascii():
                    body.decode("utf-8")
                    codec = "utf-8"
            except UnicodeDecodeError:
                pass
        text = body.decode(codec, errors="replace")
        if text.encode(codec, errors="replace") != body:
            raise OSError(f"第 {number} 条记录的编码无法识别，改了会损坏原来的内容，没有写入任何修改。")
        fields = _split_raw(text, self._delimiter)
        if len(fields) != len(rec):
            fields = [self._quote(v) for v in rec]
        for col, value in sorted(cells.items()):
            if col >= len(fields):
                if not value:
                    continue
                fields += [""] * (col + 1 - len(fields))
            fields[col] = self._quote(value or "", fields[col].startswith('"'))
        return (self._delimiter.join(fields) or '""').encode(codec) + piece[len(body):]

    def _new_record(self, cells: dict[int, Cell]) -> bytes:
        fields = [""] * max(len(self._head[0]), max(cells, default=0) + 1)
        for col, value in cells.items():
            fields[col] = self._quote(value or "")
        return (self._delimiter.join(fields) or '""').encode(self._codec)

    def _quote(self, value: str, always: bool = False) -> str:
        if always or any(c in value for c in (self._delimiter, '"', "\r", "\n")):
            return '"' + value.replace('"', '""') + '"'
        return value


def _read_bytes(path: str) -> bytes | None:
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _digest(data: bytes | None) -> bytes | None:
    return None if data is None else hashlib.blake2b(data, digest_size=16).digest()


def _split_raw(text: str, delimiter: str) -> list[str]:
    """把一条记录切成各个字段的原文（引号都留着），切法和 csv.reader 一样。"""
    out: list[str] = []
    i = 0
    while True:
        j = i
        if text.startswith('"', i):
            j = i + 1
            while (j := text.find('"', j)) >= 0 and text.startswith('""', j):
                j += 2
            if j < 0:
                return [*out, text[i:]]
        end = text.find(delimiter, j)
        if end < 0:
            return [*out, text[i:]]
        out.append(text[i:end])
        i = end + 1


def _guess_delimiter(path: str, first_line: bytes) -> str:
    if path.lower().endswith(".tsv"):
        return "\t"
    best = max(",\t;|", key=lambda d: first_line.count(d.encode()))
    return best if first_line.count(best.encode()) else ","


def _looks_like_header(rec: list[str]) -> bool:
    """第一行里有数字或日期就是数据，不是表头（单独的年份除外：2024、2025 常用来当列名）。"""
    cells = [c.strip() for c in rec]
    return not any((_NUMBER.fullmatch(c) and not _YEAR.fullmatch(c)) or _DATE.fullmatch(c) for c in cells)


# ---------------------------------------------------------------- 打开
def _file_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _disk_state(path: str) -> tuple:
    """文件的大小和修改时间；还没合并进数据库的 -wal 也算（空的和没有一样）。"""
    st = os.stat(path)
    parts: list[object] = [st.st_size, st.st_mtime_ns]
    for wal in (path + "-wal", path + ".wal"):
        try:
            st = os.stat(wal)
            parts.append((st.st_size, st.st_mtime_ns) if st.st_size else None)
        except OSError:
            parts.append(None)
    return tuple(parts)


_NOT_CSV = "不是文本格式的 CSV，不预览。"
_NOT_DB = "不是 SQLite 或 DuckDB 数据库，不预览。"


def _is_sqlite(head: bytes) -> bool:
    return head.startswith(b"SQLite format 3\0")


def _is_duckdb(head: bytes) -> bool:
    return head[8:12] == b"DUCK"


def why_no_preview(path: str) -> str:
    """只看文件开头，判断它是不是没法预览的二进制文件：返回原因，能预览（或读不了，留给打开时报错）返回空字符串。"""
    try:
        with open(path, "rb") as f:
            head = f.read(BINARY_PROBE)
    except OSError:
        return ""
    ext = os.path.splitext(path)[1].lower()
    if ext in DB_EXTS:
        return "" if not head or _is_sqlite(head) or _is_duckdb(head) else _NOT_DB
    if ext in PARQUET_EXTS or b"\0" not in head:
        return ""
    return _NOT_CSV if ext in CSV_EXTS else BINARY_TEXT


def _open(path: str, encoding: str) -> DataFile:
    ext = os.path.splitext(path)[1].lower()
    if ext in CSV_EXTS:
        return CsvFile(path, encoding)
    if ext in PARQUET_EXTS:
        return ParquetFile(path)
    with open(path, "rb") as f:
        head = f.read(16)
    if _is_sqlite(head):
        return SqliteFile(path)
    if _is_duckdb(head):
        return DuckdbFile(path)
    raise DataError("空文件。" if not head else _NOT_DB)


def open_data(path: str, encoding: str = ENC_AUTO, last: DataFile | None = None) -> DataFile:
    """打开数据文件。last：上次的结果，文件没变就原样返回（自动刷新时不用重新扫描）。"""
    disk: object = None
    size = 0
    try:
        disk = _disk_state(path)
        if last is not None and last.key == (encoding, disk) and not last.message:
            return last
        size = _file_size(path)
        df = _open(path, encoding)
    except FileNotFoundError:
        df = DataFile(path)
        df.missing = True
        df.message = "文件已不存在。"
    except Exception as e:                      # duckdb 没装时没法按类型写出它的异常，所以全部接住
        _check_cancelled()                      # 查询是因为取消才中断的，不算出错
        df = DataFile(path)
        df.message = str(e) if isinstance(e, DataError) else f"无法读取文件：{e}"
    df.encoding, df.disk, df.size = encoding, disk, size
    return df
