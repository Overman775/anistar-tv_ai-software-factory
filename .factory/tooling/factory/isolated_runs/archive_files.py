"""Read archive files into a verifier-owned directory before parsing them."""

import os
import shutil
import stat
from contextlib import ExitStack
from pathlib import Path
from types import TracebackType
from typing import Self

from factory.runtime.workflow_core import require


class ArchiveFiles:
    def __init__(self, directory: Path):
        self.directory = directory.absolute()
        self.identity: os.stat_result | None = None
        self.fd: int | None = None
        self.resources = ExitStack()

    def __enter__(self) -> Self:
        require(
            not self.directory.is_symlink() and not self.directory.is_junction(),
            "Unsafe archive directory",
        )
        info = self.directory.lstat()
        require(stat.S_ISDIR(info.st_mode), "Archive must be a directory")
        self.identity = info
        if os.open in os.supports_dir_fd and hasattr(os, "O_DIRECTORY"):
            fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                require(os.path.samestat(info, os.fstat(fd)), "Archive directory changed")
            except BaseException:
                os.close(fd)
                raise
            self.resources.callback(os.close, fd)
            self.fd = fd
        return self

    def __exit__(
        self,
        typ: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.resources.close()

    def _path(self, name: str) -> str | Path:
        require(
            name and name not in {".", ".."} and "/" not in name and "\\" not in name,
            "Unsafe archive entry",
        )
        if self.fd is not None:
            return name
        assert self.identity is not None
        require(
            os.path.samestat(self.identity, self.directory.lstat()), "Archive directory changed"
        )
        return self.directory / name

    def stat(self, name: str) -> os.stat_result:
        return os.stat(self._path(name), dir_fd=self.fd, follow_symlinks=False)

    def exists(self, name: str) -> bool:
        try:
            self.stat(name)
            return True
        except FileNotFoundError:
            return False

    def copy(self, name: str, target: Path) -> None:
        info = self.stat(name)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, f"Unsafe archive file: {name}")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        flags |= getattr(os, "O_BINARY", 0)
        fd = os.open(self._path(name), flags, dir_fd=self.fd)
        with os.fdopen(fd, "rb") as source:
            opened = os.fstat(fd)
            require(
                stat.S_ISREG(opened.st_mode)
                and opened.st_nlink == 1
                and os.path.samestat(info, opened),
                f"Archive file changed: {name}",
            )
            with target.open("xb") as output:
                shutil.copyfileobj(source, output, length=1024 * 1024)
            latest = os.fstat(fd)
            require(
                latest.st_nlink == 1
                and opened.st_mtime_ns == latest.st_mtime_ns
                and opened.st_ctime_ns == latest.st_ctime_ns
                and opened.st_size == latest.st_size,
                f"Archive file changed: {name}",
            )
