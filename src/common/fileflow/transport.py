"""Transport abstraction for local, FTP, and SFTP file transfers.

Transfers write directly to final names. A failed transfer may leave
a partial final-name file; callers verify size and SHA-256 and retry
by overwriting.
"""

from __future__ import annotations

import errno
import ftplib
import hashlib
import logging
import os
import shutil
import stat
from abc import ABC, abstractmethod
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Self

try:
    from common.logging import log
except ModuleNotFoundError as e:
    if e.name is not None and (e.name == "common" or e.name.startswith("common.")):
        log = logging.getLogger("fileflow")
    else:
        raise

from .manifest import file_fingerprint, validate_relative_path

if TYPE_CHECKING:
    import paramiko


class TransportError(RuntimeError):
    """A transport operation failed or cannot prove its result."""


class TransportKind(StrEnum):
    LOCAL = "local"
    FTP = "ftp"
    SFTP = "sftp"


def _validate_remote_path(path: str | Path) -> str:
    text = str(path)
    if not text:
        raise ValueError("Remote path must not be empty")
    if "\\" in text or any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ValueError(f"Remote path contains backslash/control characters: {text!r}")
    return PurePosixPath(text).as_posix()


def _join_remote(base: str, name: str) -> str:
    validate_relative_path(name, "remote relative path")
    if base in ("", "."):
        return name
    return f"{base.rstrip('/')}/{name}"


class Transport(ABC):
    """Unified file transfer interface for local, FTP, and SFTP."""

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    @abstractmethod
    def close(self) -> None:
        """Close any underlying connections."""

    @abstractmethod
    def size(self, path: str | Path) -> int | None:
        """Return file size, or None only when the file is missing.

        Directories, permission failures, and unsupported operations
        raise instead of masquerading as missing.
        """

    @abstractmethod
    def sha256(self, path: str | Path) -> str | None:
        """Return file SHA-256, or None only when missing."""

    @abstractmethod
    def mkdir(self, path: str | Path) -> None:
        """Create a directory and parents; existing directory is OK."""

    def exists(self, path: str | Path) -> bool:
        return self.size(path) is not None

    @abstractmethod
    def download(self, remote_path: str | Path, local_path: Path) -> Path:
        """Download directly to ``local_path``."""

    @abstractmethod
    def upload(self, local_path: Path, remote_path: str | Path) -> None:
        """Upload directly to ``remote_path``."""

    @abstractmethod
    def list_tree(self, path: str | Path) -> list[str]:
        """Sorted relative file paths under ``path`` (posix separators)."""

    @abstractmethod
    def list_directories(self, path: str | Path) -> list[str]:
        """Sorted relative directory paths under ``path``."""

    @abstractmethod
    def is_dir(self, path: str | Path) -> bool:
        """Return True if ``path`` exists and is a directory.

        Missing and regular-file paths return False; permission and
        protocol failures raise.
        """


class LocalTransport(Transport):
    """Filesystem-backed transport."""

    def close(self) -> None:
        return None

    def size(self, path: str | Path) -> int | None:
        p = Path(path)
        try:
            st = p.stat()
        except FileNotFoundError:
            return None
        if stat.S_ISDIR(st.st_mode):
            raise IsADirectoryError(f"Path is a directory: {p}")
        if not stat.S_ISREG(st.st_mode):
            raise TransportError(f"Path is not a regular file: {p}")
        return st.st_size

    def sha256(self, path: str | Path) -> str | None:
        p = Path(path)
        if not p.exists() and not p.is_symlink():
            return None
        if p.is_dir() and not p.is_symlink():
            raise IsADirectoryError(f"Path is a directory: {p}")
        return file_fingerprint(p)

    def mkdir(self, path: str | Path) -> None:
        p = Path(path)
        if p.is_symlink():
            raise TransportError(f"Refusing to create directory through symlink: {p}")
        if p.exists() and not p.is_dir():
            raise FileExistsError(f"Path exists and is not a directory: {p}")
        p.mkdir(parents=True, exist_ok=True)

    def download(self, remote_path: str | Path, local_path: Path) -> Path:
        src = Path(remote_path)
        if src.is_symlink() or not src.is_file():
            raise FileNotFoundError(f"Source file not found: {src}")
        local_path.parent.mkdir(parents=True, exist_ok=True)
        if src.resolve() != local_path.resolve():
            shutil.copy2(src, local_path)
        return local_path

    def upload(self, local_path: Path, remote_path: str | Path) -> None:
        if local_path.is_symlink() or not local_path.is_file():
            raise FileNotFoundError(f"Local file not found: {local_path}")
        dst = Path(remote_path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if local_path.resolve() != dst.resolve():
            shutil.copy2(local_path, dst)

    def _walk(self, path: str | Path) -> tuple[list[str], list[str]]:
        base = Path(path)
        if base.is_symlink() or not base.is_dir():
            raise FileNotFoundError(f"Source directory not found: {base}")
        files: list[str] = []
        directories: list[str] = []

        def visit(current: Path, prefix: str) -> None:
            with os.scandir(current) as scan:
                entries = sorted(scan, key=lambda entry: entry.name)
            for entry in entries:
                rel = f"{prefix}/{entry.name}" if prefix else entry.name
                validate_relative_path(rel, "local tree path")
                if entry.is_symlink():
                    raise TransportError(f"Symlink is not allowed in source tree: {rel}")
                if entry.is_dir(follow_symlinks=False):
                    directories.append(rel)
                    visit(Path(entry.path), rel)
                elif entry.is_file(follow_symlinks=False):
                    files.append(rel)
                else:
                    raise TransportError(f"Special file is not allowed in source tree: {rel}")

        visit(base, "")
        return sorted(files), sorted(directories)

    def list_tree(self, path: str | Path) -> list[str]:
        return self._walk(path)[0]

    def list_directories(self, path: str | Path) -> list[str]:
        return self._walk(path)[1]

    def is_dir(self, path: str | Path) -> bool:
        p = Path(path)
        try:
            st = p.stat()
        except FileNotFoundError:
            return False
        return stat.S_ISDIR(st.st_mode)


class FTPTransport(Transport):
    """FTP transport using Python's standard ftplib."""

    def __init__(
        self,
        host: str,
        port: int = 21,
        username: str | None = None,
        password: str | None = None,
        timeout: float = 30.0,
    ):
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.timeout = timeout
        self._ftp: ftplib.FTP | None = None

    def _connect(self) -> ftplib.FTP:
        if self._ftp is None:
            ftp = ftplib.FTP()
            ftp.connect(self.host, self.port, timeout=self.timeout)
            ftp.login(self.username or "anonymous", self.password or "")
            self._ftp = ftp
        return self._ftp

    def _stat(self, posix: str) -> tuple[str, int | None] | None:
        """Return (kind, size) via MLSD where possible.

        ``None`` means the parent listing proved the name is absent.
        Unsupported/ambiguous responses raise TransportError.
        """

        ftp = self._connect()
        path = PurePosixPath(posix)
        if posix in (".", "/"):
            return ("dir", None)
        parent = path.parent.as_posix() or "."
        name = path.name
        try:
            entries = list(ftp.mlsd(parent))
        except ftplib.error_perm as e:
            # MLSD may be unsupported, or the parent may be missing /
            # forbidden. Distinguish with SIZE/CWD/NLST probes; if
            # those cannot prove absence, fail loud.
            return self._stat_fallback(posix, e)
        for entry_name, facts in entries:
            if entry_name != name:
                continue
            kind = str(facts.get("type", "")).lower()
            if kind == "dir":
                return ("dir", None)
            if kind == "file":
                raw_size = facts.get("size")
                if raw_size is None:
                    return ("file", self._size_command(posix))
                try:
                    return ("file", int(raw_size))
                except ValueError as e:
                    raise TransportError(
                        f"FTP returned invalid size for {posix}: {raw_size!r}"
                    ) from e
            if "symlink" in kind or kind.startswith("os.unix=slink"):
                raise TransportError(f"Symlink is not allowed in FTP tree: {posix}")
            raise TransportError(f"FTP returned unknown type for {posix}: {kind!r}")
        return None

    def _size_command(self, posix: str) -> int:
        ftp = self._connect()
        try:
            ftp.voidcmd("TYPE I")
            size = ftp.size(posix)
        except ftplib.all_errors as e:
            raise TransportError(f"FTP SIZE failed for {posix}: {e}") from e
        if size is None:
            raise TransportError(f"FTP SIZE is unsupported or returned no size for {posix}")
        return size

    def _stat_fallback(
        self, posix: str, mlsd_error: ftplib.error_perm
    ) -> tuple[str, int | None] | None:
        ftp = self._connect()
        path = PurePosixPath(posix)
        parent = path.parent.as_posix() or "."
        name = path.name
        # If the parent cannot be listed, absence is not proven.
        try:
            names = ftp.nlst(parent)
        except ftplib.all_errors as e:
            raise TransportError(
                f"FTP cannot list parent {parent} to stat {posix}: {e}; MLSD error: {mlsd_error}"
            ) from e
        base_names = {item.rstrip("/").rsplit("/", 1)[-1] for item in names}
        if name not in base_names:
            return None
        # Present: directory probe first, then SIZE for files.
        original = ftp.pwd()
        try:
            ftp.cwd(posix)
            return ("dir", None)
        except ftplib.error_perm:
            pass
        finally:
            try:
                ftp.cwd(original)
            except ftplib.all_errors as e:
                raise TransportError(f"FTP could not restore working directory: {e}") from e
        return ("file", self._size_command(posix))

    def _makedirs(self, remote_dir: PurePosixPath) -> None:
        if remote_dir.as_posix() in ("", ".", "/"):
            return
        ftp = self._connect()
        current = PurePosixPath("/") if remote_dir.is_absolute() else PurePosixPath(".")
        for part in remote_dir.parts:
            if part in ("/", "."):
                continue
            current = current / part
            posix = current.as_posix()
            existing = self._stat(posix)
            if existing is not None:
                if existing[0] != "dir":
                    raise FileExistsError(f"FTP path exists and is not a directory: {posix}")
                continue
            try:
                ftp.mkd(posix)
            except ftplib.all_errors as e:
                # Another writer may have created it; prove that.
                existing = self._stat(posix)
                if existing is None or existing[0] != "dir":
                    raise TransportError(f"FTP mkdir failed for {posix}: {e}") from e

    def close(self) -> None:
        if self._ftp is not None:
            try:
                self._ftp.quit()
            except (*ftplib.all_errors, OSError):
                self._ftp.close()
            finally:
                self._ftp = None

    def size(self, path: str | Path) -> int | None:
        posix = _validate_remote_path(path)
        found = self._stat(posix)
        if found is None:
            return None
        kind, size = found
        if kind == "dir":
            raise IsADirectoryError(f"FTP path is a directory: {posix}")
        if size is None:
            raise TransportError(f"FTP could not determine size for {posix}")
        return size

    def sha256(self, path: str | Path) -> str | None:
        posix = _validate_remote_path(path)
        found = self._stat(posix)
        if found is None:
            return None
        if found[0] == "dir":
            raise IsADirectoryError(f"FTP path is a directory: {posix}")
        ftp = self._connect()
        hasher = hashlib.sha256()
        try:
            ftp.voidcmd("TYPE I")
            ftp.retrbinary(f"RETR {posix}", hasher.update)
        except ftplib.all_errors as e:
            raise TransportError(f"FTP download for hash failed for {posix}: {e}") from e
        return hasher.hexdigest()

    def mkdir(self, path: str | Path) -> None:
        posix = _validate_remote_path(path)
        self._makedirs(PurePosixPath(posix))

    def download(self, remote_path: str | Path, local_path: Path) -> Path:
        posix = _validate_remote_path(remote_path)
        found = self._stat(posix)
        if found is None:
            raise FileNotFoundError(f"FTP source file not found: {posix}")
        if found[0] == "dir":
            raise IsADirectoryError(f"FTP path is a directory: {posix}")
        ftp = self._connect()
        local_path.parent.mkdir(parents=True, exist_ok=True)
        with open(local_path, "wb") as f:
            ftp.retrbinary(f"RETR {posix}", f.write)
        return local_path

    def upload(self, local_path: Path, remote_path: str | Path) -> None:
        if local_path.is_symlink() or not local_path.is_file():
            raise FileNotFoundError(f"Local file not found: {local_path}")
        posix = _validate_remote_path(remote_path)
        self._makedirs(PurePosixPath(posix).parent)
        ftp = self._connect()
        with open(local_path, "rb") as f:
            ftp.storbinary(f"STOR {posix}", f)

    def _walk(self, path: str | Path) -> tuple[list[str], list[str]]:
        root = _validate_remote_path(path)
        if not self.is_dir(root):
            # is_dir returns False for missing and regular files.
            if self._stat(root) is None:
                raise FileNotFoundError(f"FTP source directory not found: {root}")
            raise NotADirectoryError(f"FTP path is not a directory: {root}")
        files: list[str] = []
        directories: list[str] = []
        self._walk_ftp(root, "", files, directories)
        return sorted(files), sorted(directories)

    def list_tree(self, path: str | Path) -> list[str]:
        return self._walk(path)[0]

    def list_directories(self, path: str | Path) -> list[str]:
        return self._walk(path)[1]

    def _walk_ftp(
        self, dir_posix: str, rel_prefix: str, files: list[str], directories: list[str]
    ) -> None:
        ftp = self._connect()
        try:
            entries = list(ftp.mlsd(dir_posix))
        except ftplib.error_perm:
            entries = None
        if entries is not None:
            for name, facts in entries:
                if name in (".", ".."):
                    continue
                rel = f"{rel_prefix}/{name}" if rel_prefix else name
                validate_relative_path(rel, "FTP tree path")
                kind = str(facts.get("type", "")).lower()
                if kind == "dir":
                    directories.append(rel)
                    self._walk_ftp(_join_remote(dir_posix, name), rel, files, directories)
                elif kind == "file":
                    files.append(rel)
                elif "symlink" in kind or kind.startswith("os.unix=slink"):
                    raise TransportError(f"Symlink is not allowed in FTP tree: {rel}")
                else:
                    raise TransportError(f"FTP returned unknown type for {rel}: {kind!r}")
            return

        # NLST fallback: stat each child through the parent listing /
        # probes. Ambiguity raises rather than silently omitting.
        try:
            names = ftp.nlst(dir_posix)
        except ftplib.all_errors as e:
            raise TransportError(f"FTP cannot list directory {dir_posix}: {e}") from e
        for item in names:
            name = item.rstrip("/").rsplit("/", 1)[-1]
            if name in (".", "..", ""):
                continue
            rel = f"{rel_prefix}/{name}" if rel_prefix else name
            validate_relative_path(rel, "FTP tree path")
            full = _join_remote(dir_posix, name)
            found = self._stat(full)
            if found is None:
                raise TransportError(f"FTP listed then lost entry: {full}")
            if found[0] == "dir":
                directories.append(rel)
                self._walk_ftp(full, rel, files, directories)
            else:
                files.append(rel)

    def is_dir(self, path: str | Path) -> bool:
        posix = _validate_remote_path(path)
        found = self._stat(posix)
        return found is not None and found[0] == "dir"


class SFTPTransport(Transport):
    """SFTP transport using paramiko."""

    def __init__(
        self,
        host: str,
        port: int = 22,
        username: str | None = None,
        password: str | None = None,
        timeout: float = 30.0,
        key_filename: str | None = None,
        host_key_policy: str = "reject",
    ):
        if host_key_policy not in ("reject", "auto_add"):
            raise ValueError(f"host_key_policy must be 'reject' or 'auto_add': {host_key_policy!r}")
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.timeout = timeout
        self.key_filename = key_filename
        self.host_key_policy = host_key_policy
        self._ssh: paramiko.SSHClient | None = None
        self._sftp: paramiko.SFTPClient | None = None

    def _connect(self) -> paramiko.SFTPClient:
        if self._sftp is None:
            import paramiko  # local-only use should not require paramiko

            ssh = paramiko.SSHClient()
            ssh.load_system_host_keys()
            if self.host_key_policy == "auto_add":
                ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            else:
                ssh.set_missing_host_key_policy(paramiko.RejectPolicy())
            ssh.connect(
                hostname=self.host,
                port=self.port,
                username=self.username,
                password=self.password,
                key_filename=self.key_filename,
                timeout=self.timeout,
                allow_agent=False,
                look_for_keys=False,
            )
            self._ssh = ssh
            self._sftp = ssh.open_sftp()
        return self._sftp

    def _stat_mode(self, posix: str) -> int | None:
        sftp = self._connect()
        try:
            return sftp.stat(posix).st_mode
        except FileNotFoundError:
            return None
        except OSError as e:
            if e.errno == errno.ENOENT:
                return None
            raise

    def _makedirs(self, remote_dir: PurePosixPath) -> None:
        if remote_dir.as_posix() in ("", ".", "/"):
            return
        sftp = self._connect()
        current = PurePosixPath("/") if remote_dir.is_absolute() else PurePosixPath(".")
        for part in remote_dir.parts:
            if part in ("/", "."):
                continue
            current = current / part
            posix = current.as_posix()
            mode = self._stat_mode(posix)
            if mode is not None:
                if not stat.S_ISDIR(mode):
                    raise FileExistsError(f"SFTP path exists and is not a directory: {posix}")
                continue
            try:
                sftp.mkdir(posix)
            except OSError as e:
                mode = self._stat_mode(posix)
                if mode is None or not stat.S_ISDIR(mode):
                    raise TransportError(f"SFTP mkdir failed for {posix}: {e}") from e

    def close(self) -> None:
        if self._sftp is not None:
            try:
                self._sftp.close()
            except Exception as e:  # noqa: BLE001 -- close() must never raise
                log.warning("error closing SFTP client: %s", e)
            finally:
                self._sftp = None
        if self._ssh is not None:
            try:
                self._ssh.close()
            except Exception as e:  # noqa: BLE001 -- close() must never raise
                log.warning("error closing SSH connection: %s", e)
            finally:
                self._ssh = None

    def size(self, path: str | Path) -> int | None:
        posix = _validate_remote_path(path)
        sftp = self._connect()
        try:
            attrs = sftp.stat(posix)
        except FileNotFoundError:
            return None
        except OSError as e:
            if e.errno == errno.ENOENT:
                return None
            raise
        if stat.S_ISDIR(attrs.st_mode or 0):
            raise IsADirectoryError(f"SFTP path is a directory: {posix}")
        if not stat.S_ISREG(attrs.st_mode or 0):
            raise TransportError(f"SFTP path is not a regular file: {posix}")
        return attrs.st_size

    def sha256(self, path: str | Path) -> str | None:
        posix = _validate_remote_path(path)
        mode = self._stat_mode(posix)
        if mode is None:
            return None
        if stat.S_ISDIR(mode):
            raise IsADirectoryError(f"SFTP path is a directory: {posix}")
        if not stat.S_ISREG(mode):
            raise TransportError(f"SFTP path is not a regular file: {posix}")
        sftp = self._connect()
        hasher = hashlib.sha256()
        with sftp.open(posix, "rb") as remote:
            while True:
                chunk = remote.read(1024 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
        return hasher.hexdigest()

    def mkdir(self, path: str | Path) -> None:
        self._makedirs(PurePosixPath(_validate_remote_path(path)))

    def download(self, remote_path: str | Path, local_path: Path) -> Path:
        posix = _validate_remote_path(remote_path)
        mode = self._stat_mode(posix)
        if mode is None:
            raise FileNotFoundError(f"SFTP source file not found: {posix}")
        if stat.S_ISDIR(mode):
            raise IsADirectoryError(f"SFTP path is a directory: {posix}")
        sftp = self._connect()
        local_path.parent.mkdir(parents=True, exist_ok=True)
        sftp.get(posix, str(local_path))
        return local_path

    def upload(self, local_path: Path, remote_path: str | Path) -> None:
        if local_path.is_symlink() or not local_path.is_file():
            raise FileNotFoundError(f"Local file not found: {local_path}")
        posix = _validate_remote_path(remote_path)
        self._makedirs(PurePosixPath(posix).parent)
        sftp = self._connect()
        sftp.put(str(local_path), posix)

    def _walk(self, path: str | Path) -> tuple[list[str], list[str]]:
        root = _validate_remote_path(path)
        mode = self._stat_mode(root)
        if mode is None:
            raise FileNotFoundError(f"SFTP source directory not found: {root}")
        if not stat.S_ISDIR(mode):
            raise NotADirectoryError(f"SFTP path is not a directory: {root}")
        files: list[str] = []
        directories: list[str] = []
        self._walk_sftp(root, "", files, directories)
        return sorted(files), sorted(directories)

    def list_tree(self, path: str | Path) -> list[str]:
        return self._walk(path)[0]

    def list_directories(self, path: str | Path) -> list[str]:
        return self._walk(path)[1]

    def _walk_sftp(
        self, dir_posix: str, rel_prefix: str, files: list[str], directories: list[str]
    ) -> None:
        sftp = self._connect()
        try:
            attrs_list = sftp.listdir_attr(dir_posix)
        except FileNotFoundError as e:
            raise FileNotFoundError(f"SFTP source directory not found: {dir_posix}") from e
        except OSError as e:
            if e.errno == errno.ENOENT:
                raise FileNotFoundError(f"SFTP source directory not found: {dir_posix}") from e
            raise
        for attr in sorted(attrs_list, key=lambda item: item.filename):
            name = attr.filename
            if name in (".", ".."):
                continue
            rel = f"{rel_prefix}/{name}" if rel_prefix else name
            validate_relative_path(rel, "SFTP tree path")
            mode = attr.st_mode or 0
            if stat.S_ISLNK(mode):
                raise TransportError(f"Symlink is not allowed in SFTP tree: {rel}")
            if stat.S_ISDIR(mode):
                directories.append(rel)
                self._walk_sftp(_join_remote(dir_posix, name), rel, files, directories)
            elif stat.S_ISREG(mode):
                files.append(rel)
            else:
                raise TransportError(f"Special file is not allowed in SFTP tree: {rel}")

    def is_dir(self, path: str | Path) -> bool:
        mode = self._stat_mode(_validate_remote_path(path))
        return mode is not None and stat.S_ISDIR(mode)


def build_transport(
    transport: TransportKind | str,
    host: str | None = None,
    port: int | None = None,
    username: str | None = None,
    password: str | None = None,
    key_filename: str | None = None,
    host_key_policy: str = "reject",
) -> Transport:
    """Instantiate the appropriate transport.

    FTP anonymous login is allowed when username/password are both
    omitted. SFTP requires a username plus a password or key file.
    """

    transport = TransportKind(transport)
    if transport == TransportKind.LOCAL:
        if any(value is not None for value in (host, port, username, password, key_filename)):
            raise ValueError("Local transport does not accept host/port/credentials")
        if host_key_policy != "reject":
            raise ValueError("host_key_policy only applies to SFTP transport")
        return LocalTransport()

    if not host:
        raise ValueError(f"{transport.value.upper()} transport requires 'host'")
    if transport == TransportKind.FTP:
        if key_filename is not None or host_key_policy != "reject":
            raise ValueError("key_filename/host_key_policy only apply to SFTP transport")
        if password is not None and not username:
            raise ValueError("FTP password requires a username")
        return FTPTransport(
            host=host,
            port=port or 21,
            username=username,
            password=password,
        )

    if transport == TransportKind.SFTP:
        if not username:
            raise ValueError("SFTP transport requires 'username'")
        if not password and not key_filename:
            raise ValueError("SFTP transport requires 'password' or 'key_filename'")
        return SFTPTransport(
            host=host,
            port=port or 22,
            username=username,
            password=password,
            key_filename=key_filename,
            host_key_policy=host_key_policy,
        )

    raise ValueError(f"Unsupported transport: {transport}")
