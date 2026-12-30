"""Read recovery inputs outside the process that owns SQLite locks."""

import os
import stat
import sys


def _checked_open(path: str) -> int:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        opened = os.fstat(fd)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_nlink != 1
            or not os.path.samestat(opened, os.stat(path, follow_symlinks=False))
        ):
            raise OSError(f"Unsafe storage file: {path}")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _header(path: str) -> bytes:
    with os.fdopen(_checked_open(path), "rb") as source:
        return source.read(20)


def _headers() -> None:
    while size := sys.stdin.buffer.read(2):
        length = int.from_bytes(size)
        if len(size) != 2 or not 0 < length <= 4096:
            raise ValueError("Invalid SQLite header request")
        name = sys.stdin.buffer.read(length)
        if len(name) != length or not os.path.isabs(name):
            raise ValueError("Invalid SQLite header path")
        data = _header(os.fsdecode(name))
        reply = bytes([len(data)]) + data
        if os.write(1, reply) != len(reply):
            raise OSError("Incomplete SQLite header response")


def _read(args: list[str]) -> None:
    if args == ["--headers"]:
        _headers()
        return
    path = args[0]
    if len(args) == 1:
        sys.stdout.buffer.write(_header(path))
        return

    from shutil import copyfileobj

    copy = args[1]
    suffixes: tuple[str, ...] = ("",)
    if len(args) == 3:
        suffix = args[2]
        if suffix not in {"-journal", "-wal"}:
            raise ValueError("Unsupported SQLite recovery sidecar")
        suffixes = ("", suffix)
    for suffix in suffixes:
        with (
            os.fdopen(_checked_open(path + suffix), "rb") as source,
            open(copy + suffix, "xb") as output,
        ):
            copyfileobj(source, output)


if __name__ == "__main__":
    _read(sys.argv[1:])
