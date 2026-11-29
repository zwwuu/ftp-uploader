import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path


MANIFEST_VERSION = 1


def sha256_file(path: Path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


@dataclass
class ManifestFile:
    name: str
    size: int
    sha256: str

    def to_dict(self) -> dict[str, str | int]:
        return {"name": self.name, "size": self.size, "sha256": self.sha256}

    @classmethod
    def from_dict(cls, data: dict) -> ManifestFile:
        return cls(name=data["name"], size=data["size"], sha256=data["sha256"])

    @classmethod
    def from_file(cls, path: Path) -> ManifestFile:
        if not path.is_file():
            raise FileNotFoundError(f"File not found or not a regular file: {path}")

        return cls(name=path.name, size=path.stat().st_size, sha256=sha256_file(path))


@dataclass
class Manifest:
    version: int
    run_id: str
    job: str
    files: list[ManifestFile] = field(default_factory=list)
    created_at: str = field(default_factory=datetime.now().isoformat)

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "run_id": self.run_id,
            "job": self.job,
            "created_at": self.created_at,
            "files": [f.to_dict() for f in self.files],
        }

    @classmethod
    def from_dict(cls, data: dict) -> Manifest:
        return cls(
            version=data["version"],
            run_id=data["run_id"],
            job=data["job"],
            files=[ManifestFile.from_dict(f) for f in data["files"]],
            created_at=data["created_at"],
        )

    @classmethod
    def from_file(cls, path: Path) -> Manifest:
        with open(path,"r") as f:
            return cls.from_dict(json.load(f))        

    def write(self, dir: Path) -> None:
        with open(dir/f"{self.run_id}.manifest.json", 'w',encoding="utf-8") as f:
            json.dump(self.to_dict(), f)
    
    def add_file(self, file: ManifestFile) -> None:
        if file in self.files:
            return
        self.files.append(file)
        
    def verify(self, base_dir:  Path) -> list[str]:
        if self.version != MANIFEST_VERSION:
            return [f"unsupported manifest version: {self.version}"]

        problems: list[str] = []
        if  len(self.files) == 0:
            problems.append("manifest lists no files")
            return problems

        base = base_dir.resolve()
        seen: set[str] = set()

        for entry in self.files:
            if entry.name in seen:
                problems.append(f"duplicate file entry: {entry.name}")
                continue
            seen.add(entry.name)

            file = (base / entry.name).resolve()
            if not file.is_relative_to(base):
                problems.append(f"path escapes base_dir: {entry.name!r}")
                continue
            if not file.is_file():
                problems.append(f"missing file: {entry.name}")
                continue

            file_size = file.stat().st_size
            if entry.size != file_size:
                problems.append(f"size mismatch: {entry.name} expected {entry.size}, got {file_size}")
                continue

            file_sha256 = sha256_file(file)
            if entry.sha256 != file_sha256:
                problems.append(f"sha256 mismatch: {entry.name} expected {entry.sha256}, got {file_sha256}")

        return problems
