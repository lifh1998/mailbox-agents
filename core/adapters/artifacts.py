"""本地结果文件。每个数据库独占一个目录，文件名只由框架生成。"""

import os
from collections.abc import Iterable
from pathlib import Path

from core.features.workspace.models import ArtifactError, is_artifact_id
from core.features.workspace.ports import ArtifactBackend


class LocalArtifactBackend(ArtifactBackend):
    """先写入临时文件，再在同一文件系统内原子发布。"""

    def __init__(self, root: Path) -> None:
        self.root = root.absolute()

    def _path(self, result_id: str) -> Path:
        if not is_artifact_id(result_id) or self.root.is_symlink():
            raise ArtifactError("结果文件不可访问。")
        path = self.root / f"{result_id}.txt"
        if path.is_symlink():
            raise ArtifactError("结果文件不可访问。")
        return path

    def write(self, result_id: str, data: bytes) -> None:
        path = self._path(result_id)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.exists():
            raise FileExistsError("结果文件已存在。")
        temp = path.with_suffix(".part")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)

    def read(self, result_id: str, size: int) -> bytes:
        path = self._path(result_id)
        if not path.is_file():
            raise ArtifactError("结果文件不可访问。")
        with path.open("rb") as stream:
            return stream.read(size + 1)

    def delete(self, result_id: str) -> None:
        self._path(result_id).unlink()

    def candidates(self, before: float) -> Iterable[str]:
        if not self.root.is_dir() or self.root.is_symlink():
            return
        for path in self.root.iterdir():
            if not is_artifact_id(path.stem) or path.is_symlink() or path.suffix not in (".txt", ".part"):
                continue
            try:
                if not path.is_file() or path.stat().st_mtime >= before:
                    continue
                if path.suffix == ".part":
                    path.unlink(missing_ok=True)
                else:
                    yield path.stem
            except FileNotFoundError:
                continue
