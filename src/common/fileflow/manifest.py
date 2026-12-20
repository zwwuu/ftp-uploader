"""Manifest document and tree fingerprints for flat FileFlow."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

MANIFEST_VERSION = 1

_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_TASK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")


class Kind(StrEnum):
    """What a manifest entry is."""

    FILE = "file"
    DIRECTORY = "directory"


def _has_control(value: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


def validate_relative_path(name: object, where: str = "path") -> str:
    """Validate a relative posix path used inside staging/destination.

    The returned value is the original string. Absolute paths, empty
    components, ``.``/``..``, backslashes, and control characters are
    rejected so a manifest/config/remote listing cannot escape its
    root or change meaning between Windows and posix transports.
    """

    if not isinstance(name, str) or not name:
        raise ValueError(f"{where} must be a non-empty relative path, got {name!r}")
    if "\\" in name or _has_control(name):
        raise ValueError(f"{where} must not contain backslashes or control characters: {name!r}")
    if name.startswith("/") or name.endswith("/"):
        raise ValueError(f"{where} must be a relative path without leading/trailing '/': {name!r}")
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"{where} contains an empty, '.', or '..' component: {name!r}")
    return name


def validate_task_id(task_id: object) -> str:
    if not isinstance(task_id, str) or _TASK_ID_RE.fullmatch(task_id) is None:
        raise ValueError(f"task_id must be a safe filename component, got {task_id!r}")
    if task_id in (".", "..") or task_id.endswith(".manifest.json"):
        raise ValueError(f"task_id must be a safe filename component, got {task_id!r}")
    return task_id


def _update_field(hasher: hashlib._Hash, value: str | bytes) -> None:
    data = value.encode("utf-8") if isinstance(value, str) else value
    hasher.update(len(data).to_bytes(8, "big"))
    hasher.update(data)


def file_fingerprint(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(f"File not found or not a regular file: {path}")
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _walk_tree(directory: Path) -> list[tuple[str, Path, bool]]:
    """Return (relative posix path, path, is_dir) for a tree, sorted.

    Symlinks and special files are rejected loud: silently following
    or ignoring them would make the fingerprint describe a different
    payload from the one on disk.
    """

    if directory.is_symlink() or not directory.is_dir():
        raise FileNotFoundError(f"Directory not found: {directory}")

    found: list[tuple[str, Path, bool]] = []

    def visit(current: Path, prefix: str) -> None:
        with os.scandir(current) as scan:
            entries = sorted(scan, key=lambda entry: entry.name)
        for entry in entries:
            rel = f"{prefix}/{entry.name}" if prefix else entry.name
            validate_relative_path(rel, "directory entry")
            path = Path(entry.path)
            if entry.is_symlink():
                raise ValueError(f"Symlink is not allowed in a manifest directory: {rel}")
            if entry.is_dir(follow_symlinks=False):
                found.append((rel, path, True))
                visit(path, rel)
            elif entry.is_file(follow_symlinks=False):
                found.append((rel, path, False))
            else:
                raise ValueError(f"Special file is not allowed in a manifest directory: {rel}")

    visit(directory, "")
    return sorted(found, key=lambda item: item[0])


def dir_fingerprint(directory: Path) -> tuple[str, int]:
    """(sha256, total file bytes) of a directory tree.

    Empty directories are part of the fingerprint. Records are
    length-prefixed so filenames cannot forge record boundaries.
    """

    hasher = hashlib.sha256()
    total = 0
    for rel, path, is_dir in _walk_tree(directory):
        _update_field(hasher, "directory" if is_dir else "file")
        _update_field(hasher, rel)
        if is_dir:
            _update_field(hasher, b"")
        else:
            size = path.stat().st_size
            total += size
            _update_field(hasher, str(size))
            _update_field(hasher, file_fingerprint(path))
    return hasher.hexdigest(), total


@dataclass
class ManifestEntry:
    kind: Kind
    name: str
    size: int
    sha256: str

    def __post_init__(self) -> None:
        try:
            self.kind = Kind(self.kind)
        except (TypeError, ValueError) as e:
            raise ValueError(f"Unknown manifest entry kind: {self.kind!r}") from e
        self.name = validate_relative_path(self.name, "manifest entry name")
        if isinstance(self.size, bool) or not isinstance(self.size, int) or self.size < 0:
            raise ValueError(f"Manifest entry size must be a non-negative int: {self.size!r}")
        if not isinstance(self.sha256, str) or _SHA256_RE.fullmatch(self.sha256.lower()) is None:
            raise ValueError(f"Manifest entry sha256 must be 64 hex characters: {self.sha256!r}")
        self.sha256 = self.sha256.lower()

    @classmethod
    def from_file(cls, path: Path, name: str | None = None) -> ManifestEntry:
        if path.is_symlink() or not path.is_file():
            raise FileNotFoundError(f"File not found or not a regular file: {path}")
        return cls(
            kind=Kind.FILE,
            name=validate_relative_path(name or path.name, "manifest entry name"),
            size=path.stat().st_size,
            sha256=file_fingerprint(path),
        )

    @classmethod
    def from_dir(cls, path: Path, name: str | None = None) -> ManifestEntry:
        if path.is_symlink() or not path.is_dir():
            raise FileNotFoundError(f"Directory not found: {path}")
        dir_sha, total = dir_fingerprint(path)
        return cls(
            kind=Kind.DIRECTORY,
            name=validate_relative_path(name or path.name, "manifest entry name"),
            size=total,
            sha256=dir_sha,
        )

    @classmethod
    def from_dict(cls, data: dict) -> ManifestEntry:
        if not isinstance(data, dict):
            raise ValueError(f"Manifest entry must be an object, got {data!r}")
        expected = {"kind", "name", "size", "sha256"}
        if set(data) != expected:
            raise ValueError(
                f"Manifest entry keys must be exactly {sorted(expected)}, got {sorted(data)}"
            )
        return cls(
            kind=data["kind"],
            name=data["name"],
            size=data["size"],
            sha256=data["sha256"],
        )

    def to_dict(self) -> dict:
        return {
            "kind": self.kind.value,
            "name": self.name,
            "size": self.size,
            "sha256": self.sha256,
        }


@dataclass
class Manifest:
    version: int
    task_id: str
    job: str
    entries: list[ManifestEntry] = field(default_factory=list)
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def __post_init__(self) -> None:
        if isinstance(self.version, bool) or not isinstance(self.version, int):
            raise ValueError(f"Manifest version must be an int, got {self.version!r}")
        if self.version != MANIFEST_VERSION:
            raise ValueError(f"Unsupported manifest version: {self.version}")
        self.task_id = validate_task_id(self.task_id)
        if not isinstance(self.job, str) or not self.job or _has_control(self.job):
            raise ValueError(f"Manifest job must be a non-empty string, got {self.job!r}")
        if not isinstance(self.entries, list) or not all(
            isinstance(entry, ManifestEntry) for entry in self.entries
        ):
            raise ValueError("Manifest entries must be a list of ManifestEntry")
        seen: set[str] = set()
        for entry in self.entries:
            key = entry.name.casefold()
            if key in seen:
                raise ValueError(f"Duplicate manifest entry: {entry.name}")
            seen.add(key)
        if not isinstance(self.created_at, str) or not self.created_at:
            raise ValueError(
                f"Manifest created_at must be an ISO timestamp, got {self.created_at!r}"
            )
        try:
            parsed = datetime.fromisoformat(self.created_at.replace("Z", "+00:00"))
        except ValueError as e:
            raise ValueError(
                f"Manifest created_at must be an ISO timestamp: {self.created_at!r}"
            ) from e
        if parsed.tzinfo is None:
            raise ValueError(f"Manifest created_at must include a timezone: {self.created_at!r}")

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "task_id": self.task_id,
            "job": self.job,
            "created_at": self.created_at,
            "entries": [entry.to_dict() for entry in self.entries],
        }

    @classmethod
    def from_dict(cls, data: dict) -> Manifest:
        if not isinstance(data, dict):
            raise ValueError(f"Manifest must be an object, got {data!r}")
        expected = {"version", "task_id", "job", "created_at", "entries"}
        if set(data) != expected:
            raise ValueError(
                f"Manifest keys must be exactly {sorted(expected)}, got {sorted(data)}"
            )
        if not isinstance(data["entries"], list):
            raise ValueError("Manifest entries must be a list")
        return cls(
            version=data["version"],
            task_id=data["task_id"],
            job=data["job"],
            entries=[ManifestEntry.from_dict(entry) for entry in data["entries"]],
            created_at=data["created_at"],
        )

    @classmethod
    def from_file(cls, path: Path) -> Manifest:
        with open(path, encoding="utf-8") as f:
            return cls.from_dict(json.load(f))

    @property
    def filename(self) -> str:
        return f"{validate_task_id(self.task_id)}.manifest.json"

    def write(self, directory: Path) -> Path:
        """Write the manifest directly to its final name.

        Direct writes can leave a partial manifest if the process
        dies mid-write; manifest-last upload ordering plus hash
        verification are the integrity gate.
        """

        directory.mkdir(parents=True, exist_ok=True)
        path = directory / self.filename
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, indent=2)
            f.write("\n")
        return path

    def add_entry(self, entry: ManifestEntry) -> None:
        if not isinstance(entry, ManifestEntry):
            raise ValueError(f"Manifest entry must be a ManifestEntry, got {entry!r}")
        if any(existing.name.casefold() == entry.name.casefold() for existing in self.entries):
            raise ValueError(f"Duplicate manifest entry: {entry.name}")
        self.entries.append(entry)

    def verify(self, base_dir: Path) -> list[str]:
        problems: list[str] = []
        if not self.entries:
            return ["manifest lists no entries"]
        if base_dir.is_symlink() or not base_dir.is_dir():
            return [f"missing base directory: {base_dir}"]

        base = base_dir.resolve()
        expected_paths: set[str] = set()
        directory_roots: list[str] = []

        for entry in self.entries:
            parts = entry.name.split("/")
            for index in range(1, len(parts)):
                expected_paths.add("/".join(parts[:index]))
            expected_paths.add(entry.name)
            if entry.kind == Kind.DIRECTORY:
                directory_roots.append(entry.name)

            target = base.joinpath(*parts)
            # Check each component lexically under base; resolving a
            # symlink would otherwise hide a type change.
            current = base
            symlink_component = None
            for part in parts:
                current = current / part
                if current.is_symlink():
                    symlink_component = current.relative_to(base).as_posix()
                    break
            if symlink_component is not None:
                problems.append(f"symlink in manifest entry path: {symlink_component}")
                continue
            if not target.exists():
                problems.append(f"missing {entry.kind.value}: {entry.name}")
                continue
            if entry.kind == Kind.DIRECTORY:
                if not target.is_dir():
                    problems.append(f"type mismatch: {entry.name} expected directory")
                    continue
                try:
                    dir_sha, total = dir_fingerprint(target)
                except (OSError, ValueError) as e:
                    problems.append(f"invalid directory {entry.name}: {e}")
                    continue
                if entry.size != total:
                    problems.append(
                        f"size mismatch: {entry.name} expected {entry.size}, got {total}"
                    )
                if entry.sha256 != dir_sha:
                    problems.append(
                        f"sha256 mismatch: {entry.name} expected {entry.sha256}, got {dir_sha}"
                    )
            else:
                if not target.is_file():
                    problems.append(f"type mismatch: {entry.name} expected file")
                    continue
                file_size = target.stat().st_size
                if entry.size != file_size:
                    problems.append(
                        f"size mismatch: {entry.name} expected {entry.size}, got {file_size}"
                    )
                file_sha256 = file_fingerprint(target)
                if entry.sha256 != file_sha256:
                    problems.append(
                        f"sha256 mismatch: {entry.name} expected {entry.sha256}, got {file_sha256}"
                    )

        # Exact-set check outside directory entries. Descendants of a
        # directory entry are covered by its tree fingerprint.
        try:
            actual = _walk_tree(base)
        except (OSError, ValueError) as e:
            problems.append(f"invalid base directory {base_dir}: {e}")
            return problems
        for rel, _path, _is_dir in actual:
            if rel == self.filename:
                continue
            if rel in expected_paths:
                continue
            if any(rel == root or rel.startswith(f"{root}/") for root in directory_roots):
                continue
            problems.append(f"unexpected entry: {rel}")
        return problems
