"""文件模式用到的纯 Python 工具：读取文本文件，编辑后原样写回。不依赖界面库。

写回时只有真正改过的内容会变：编码、BOM、换行符、末尾有没有换行都保持原样。
打开时就先验证“按记下的格式重新编码，和磁盘上一字节不差”，做不到的文件只读，绝不在保存时悄悄改坏。
"""
from __future__ import annotations

import codecs
import contextlib
import os
import shutil
import stat
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field

from .cancel import GitCancelledError, get_current_cancel_token
from .gitcore import ENC_AUTO, decode_line

MAX_PREVIEW_BYTES = 3 * 1024 * 1024      # 预览最多读这么多，更大的文件只显示开头
MAX_WALK_FILES = 50000                   # 搜索普通目录时最多列出这么多个文件
MAX_WALK_SECONDS = 10.0                  # ……最多扫描这么久
BINARY_PROBE = 8192                      # 开头这么多字节里有 0 就当作二进制文件
BINARY_TEXT = "二进制文件，不预览。"
SKIP_DIRS = {".git", ".svn", ".hg", "node_modules", "__pycache__", ".venv", "venv", ".tox", ".mypy_cache",
             ".pytest_cache", ".ruff_cache", "$RECYCLE.BIN", "System Volume Information"}


@dataclass
class FileContent:
    path: str
    lines: list = field(default_factory=list)
    size: int = 0
    is_binary: bool = False
    truncated: bool = False
    encoding: str = ""
    message: str = ""        # 非空：无法预览的原因（界面直接显示这句话）
    missing: bool = False    # 文件不存在
    raw: bytes = b""         # 磁盘上的原始内容（truncated 时只有开头）
    asked: str = ENC_AUTO    # 读取时指定的编码
    codec: str = "utf-8"     # 写回时用的编码
    bom: bool = False
    eol: str = "\n"
    final_newline: bool = False
    readonly: str = ""       # 非空：能看但不能编辑的原因
    write_protected: bool = False    # 文件有只读属性 / 没有写权限

    @property
    def editor_lines(self) -> list[str]:
        """编辑器里的各行：文件以换行结尾时，最后多一个空行（和 VS Code 一样）。"""
        return [*self.lines, ""] if self.final_newline or not self.lines else list(self.lines)

    def same_disk(self, full: bytes) -> bool:
        """这次从磁盘读到的内容是不是 full（文件太大只读了开头时，比较开头和总大小）。"""
        return not self.message and self.size == len(full) and full.startswith(self.raw)


class FileConflict(Exception):
    """保存前发现磁盘上的文件和预期的不一样。deleted：文件被删了；否则是内容变了。"""

    def __init__(self, deleted: bool) -> None:
        super().__init__("文件已被删除" if deleted else "文件已被别的程序修改")
        self.deleted = deleted


def _is_link(entry: os.DirEntry[str]) -> bool:
    """符号链接或 Windows 的目录联接（junction）：不跟进去，免得绕圈。"""
    if entry.is_symlink():
        return True
    tag = getattr(entry.stat(follow_symlinks=False), "st_reparse_tag", 0)
    return tag != 0 and tag == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)


def walk_files(root: str) -> tuple[list[str], bool]:
    """普通目录里的所有文件（相对路径，用 / 分隔），以及是不是没列全（太多或太慢）。

    一层一层往下扫：没列全时，留下的是离根目录近的文件。
    """
    token = get_current_cancel_token()
    deadline = time.monotonic() + MAX_WALK_SECONDS
    out: list[str] = []
    todo = deque([""])
    while todo:
        if token and token.cancelled:
            raise GitCancelledError("操作已取消")
        rel = todo.popleft()
        try:
            with os.scandir(os.path.join(root, rel)) as it:
                entries = list(it)
        except OSError:
            if not rel:
                raise
            continue                         # 没权限的子目录：跳过
        for e in entries:
            try:
                if e.is_dir():
                    if e.name not in SKIP_DIRS and not _is_link(e):
                        todo.append(f"{rel}{e.name}/")
                    continue
            except OSError:
                continue
            if len(out) >= MAX_WALK_FILES:
                return sorted(out), True
            out.append(rel + e.name)
        if todo and time.monotonic() > deadline:
            return sorted(out), True
    return sorted(out), False


def _encoding_label(data: bytes, encoding: str) -> str:
    if encoding and encoding != ENC_AUTO:
        return {"utf-8": "UTF-8", "gb18030": "GBK"}.get(encoding, encoding)
    sample = data[:65536]
    if len(sample) == 65536:
        sample = sample[:-3]                 # 别把末尾被截断的多字节字符当成解码失败
    if sample.isascii():
        return "ASCII"
    try:
        sample.decode("utf-8")
        return "UTF-8"
    except UnicodeDecodeError:
        return "GBK（自动识别）"


def read_text_file(path: str, encoding: str = ENC_AUTO) -> FileContent:
    """读取文本 / 代码文件。逐行解码：先 UTF-8，失败再 GBK（encoding 指定了就按指定的）。"""
    fc = FileContent(path=path, asked=encoding)
    try:
        if os.path.isdir(path):
            fc.message = "这是一个目录。"
            return fc
        fc.size = os.path.getsize(path)
        with open(path, "rb") as f:
            data = f.read(MAX_PREVIEW_BYTES + 1)
    except FileNotFoundError:
        fc.message = "文件已不存在。"
        fc.missing = True
        return fc
    except OSError as e:
        fc.message = f"无法读取文件：{e}"
        return fc
    if len(data) > MAX_PREVIEW_BYTES:
        data = data[:MAX_PREVIEW_BYTES]
        fc.truncated = True
    else:
        fc.size = len(data)                  # 以实际读到的为准：取大小和读取之间文件可能又变了
    fc.raw = data
    if b"\0" in data[:BINARY_PROBE]:
        fc.is_binary = True
        fc.message = BINARY_TEXT
        return fc
    fc.write_protected = not os.access(path, os.W_OK)
    fc.bom = data.startswith(codecs.BOM_UTF8) and encoding in ("", ENC_AUTO, "utf-8")
    body = data[len(codecs.BOM_UTF8):] if fc.bom else data
    raw_lines = body.split(b"\n")
    if raw_lines[-1] == b"":
        raw_lines.pop()
        fc.final_newline = bool(body) and not fc.truncated
    if fc.truncated and raw_lines:
        raw_lines.pop()                      # 最后一行很可能被截断了
    fc.lines = [decode_line(ln[:-1] if ln.endswith(b"\r") else ln, encoding) for ln in raw_lines]
    fc.encoding = _encoding_label(data, encoding)
    _detect_format(fc, body)
    return fc


def _detect_format(fc: FileContent, body: bytes) -> None:
    """记下写回时要用的编码和换行符；不能一字节不差地还原时，在 readonly 里说明原因。"""
    if fc.truncated:
        fc.readonly = "文件太大，只加载了开头"
        return
    if fc.asked and fc.asked != ENC_AUTO:
        fc.codec = fc.asked
    else:
        try:
            body.decode("utf-8")
        except UnicodeDecodeError:
            fc.codec = "gb18030"
    crlf = body.count(b"\r\n")
    if crlf:
        fc.eol = "\r\n"
        if crlf != body.count(b"\n"):
            fc.readonly = "混用了两种换行符"
            return
    try:
        same = encode_text(fc.editor_lines, fc) == fc.raw
    except UnicodeEncodeError:
        same = False
    if not same:
        fc.readonly = "编码混用或无法识别"


def encode_text(lines: list[str], fmt: FileContent) -> bytes:
    """按文件原来的编码、BOM、换行符编码。lines 是编辑器里的各行（末尾空行 = 以换行结尾）。"""
    return (codecs.BOM_UTF8 if fmt.bom else b"") + fmt.eol.join(lines).encode(fmt.codec)


def after_save(fc: FileContent, lines: list[str], data: bytes) -> FileContent:
    """保存成功后，和磁盘上的新内容对应的 FileContent（格式沿用原来的）。"""
    final = len(lines) > 1 and lines[-1] == ""
    return FileContent(path=fc.path, lines=lines[:-1] if final or lines == [""] else list(lines), size=len(data),
                       encoding=_encoding_label(data, fc.asked), raw=data, asked=fc.asked, codec=fc.codec,
                       bom=fc.bom, eol=fc.eol, final_newline=final)


def _read_all(path: str) -> bytes | None:
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def save_file(path: str, data: bytes, expected: bytes | None, *, force: bool = False) -> None:
    """写回文件。磁盘上现在的内容不是 expected（None = 应该不存在）时抛 FileConflict；force：不管，直接覆盖。

    先写同目录的临时文件再替换，中途出错原文件不受影响。写不进去抛 OSError。
    """
    target = os.path.realpath(path)          # 符号链接：改它指向的文件，不把链接换成普通文件
    current = _read_all(target)
    if not force and current != expected:
        raise FileConflict(deleted=current is None)
    if current == data:
        return
    folder = os.path.dirname(target)
    os.makedirs(folder, exist_ok=True)       # 所在目录也被删了（比如切换了分支）：重新建
    if current is not None and os.stat(target).st_nlink > 1:
        with open(target, "wb") as f:        # 有硬链接：替换会断开链接，只能直接写
            f.write(data)
        return
    fd, tmp = tempfile.mkstemp(prefix=".ggit-", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if current is not None:
            shutil.copymode(target, tmp)
        elif os.name != "nt":
            os.chmod(tmp, 0o644)             # mkstemp 建的文件只有自己能读
        _replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


def _replace(tmp: str, target: str) -> None:
    """替换文件。Windows 上杀毒、索引程序会短暂占着文件，稍等再试几次。"""
    for wait in (0.03, 0.1, 0.2):
        try:
            os.replace(tmp, target)
            return
        except PermissionError:
            time.sleep(wait)
    os.replace(tmp, target)
