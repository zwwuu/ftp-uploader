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

from libs.logging import log

if TYPE_CHECKING:
    import paramiko

PART_SUFFIX = ".part"


class TransportKind(StrEnum):
    """The kind of a transport. A str subclass, so a member compares
    equal to its plain string ("local") and serializes to JSON as
    it -- the same treatment as manifest Kind and task Status. Use
    the members, never a bare string, so a typo is a ValueError
    instead of a silent mismatch. Named TransportKind, not
    Transport, because the transport interface ABC already holds
    that name."""

    LOCAL = "local"
    FTP = "ftp"
    SFTP = "sftp"


def _to_posix(path: str | Path) -> str:
    return PurePosixPath(str(path).replace("\\", "/")).as_posix()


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
        """Return file size in bytes, or None if the file does not exist."""

    def exists(self, path: str | Path) -> bool:
        """Return True if the remote/local file exists."""
        return self.size(path) is not None

    @abstractmethod
    def download(self, remote_path: str | Path, local_path: Path) -> Path:
        """Download remote_path to local_path atomically via a .part file."""

    @abstractmethod
    def upload(self, local_path: Path, remote_path: str | Path) -> None:
        """Upload local_path to remote_path atomically via a .part file."""

    @abstractmethod
    def list_tree(self, path: str | Path) -> list[str]:
        """Relative paths of all files under `path`, recursively, sorted.

        Directories are excluded; the paths are relative to `path`
        (posix separators), so the caller can rebuild the tree
        elsewhere by joining them onto another root."""

    @abstractmethod
    def is_dir(self, path: str | Path) -> bool:
        """Return True if `path` exists and is a directory."""


class LocalTransport(Transport):
    """Filesystem-backed transport."""

    def close(self) -> None:
        return None

    def size(self, path: str | Path) -> int | None:
        p = Path(path)
        if not p.is_file():
            return None
        return p.stat().st_size

    def download(self, remote_path: str | Path, local_path: Path) -> Path:
        src = Path(remote_path)
        if not src.is_file():
            raise FileNotFoundError(f"Source file not found: {src}")
        local_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = local_path.with_name(local_path.name + PART_SUFFIX)
        try:
            shutil.copy2(src, tmp)
            tmp.replace(local_path)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        return local_path

    def upload(self, local_path: Path, remote_path: str | Path) -> None:
        if not local_path.is_file():
            raise FileNotFoundError(f"Local file not found: {local_path}")
        dst = Path(remote_path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + PART_SUFFIX)
        try:
            shutil.copy2(local_path, tmp)
            tmp.replace(dst)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise

    def list_tree(self, path: str | Path) -> list[str]:
        base = Path(path)
        if not base.is_dir():
            raise FileNotFoundError(f"Source directory not found: {base}")
        return sorted(p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file())

    def is_dir(self, path: str | Path) -> bool:
        return Path(path).is_dir()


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

    def _makedirs(self, remote_dir: PurePosixPath) -> None:
        ftp = self._connect()
        parts = remote_dir.parts
        if not parts:
            return
        current = PurePosixPath("/") if remote_dir.is_absolute() else PurePosixPath(".")
        for part in parts:
            if part in ("/", "."):
                continue
            current = current / part
            posix = current.as_posix()
            try:
                ftp.mkd(posix)
            except ftplib.error_perm:
                # Directory likely already exists; verify by cwd
                orig = ftp.pwd()
                try:
                    ftp.cwd(posix)
                finally:
                    ftp.cwd(orig)

    def close(self) -> None:
        if self._ftp is not None:
            try:
                self._ftp.quit()
            except (*ftplib.all_errors, OSError):
                self._ftp.close()
            finally:
                self._ftp = None

    def size(self, path: str | Path) -> int | None:
        ftp = self._connect()
        posix = _to_posix(path)
        try:
            ftp.voidcmd("TYPE I")
            return ftp.size(posix)
        except ftplib.error_perm:
            return None

    def download(self, remote_path: str | Path, local_path: Path) -> Path:
        ftp = self._connect()
        posix = _to_posix(remote_path)
        local_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = local_path.with_name(local_path.name + PART_SUFFIX)
        try:
            with open(tmp, "wb") as f:
                ftp.retrbinary(f"RETR {posix}", f.write)
            tmp.replace(local_path)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        return local_path

    def upload(self, local_path: Path, remote_path: str | Path) -> None:
        if not local_path.is_file():
            raise FileNotFoundError(f"Local file not found: {local_path}")
        ftp = self._connect()
        posix = _to_posix(remote_path)
        self._makedirs(PurePosixPath(posix).parent)
        tmp_remote = f"{posix}{PART_SUFFIX}"
        try:
            with open(local_path, "rb") as f:
                ftp.storbinary(f"STOR {tmp_remote}", f)
            ftp.rename(tmp_remote, posix)
        except Exception:
            try:
                ftp.delete(tmp_remote)
            except ftplib.all_errors:
                pass
            raise

    def list_tree(self, path: str | Path) -> list[str]:
        found: list[str] = []
        self._walk_ftp(_to_posix(path), "", found)
        return sorted(found)

    def _walk_ftp(self, dir_posix: str, rel_prefix: str, found: list[str]) -> None:
        ftp = self._connect()
        entries: list[tuple[str, dict]] | None = None
        try:
            entries = list(ftp.mlsd(dir_posix))
        except ftplib.error_perm:
            entries = None
        if entries is not None:
            for name, facts in entries:
                if name in (".", ".."):
                    continue
                rel = f"{rel_prefix}/{name}" if rel_prefix else name
                if facts.get("type") == "dir":
                    self._walk_ftp(f"{dir_posix}/{name}", rel, found)
                else:
                    found.append(rel)
            return
        # Fallback for servers without MLSD: NLST + a size probe.
        # A directory's size() fails, a file's succeeds.
        ftp.voidcmd("TYPE I")
        for name in ftp.nlst(dir_posix):
            base_name = name.rstrip("/").rsplit("/", 1)[-1]
            if base_name in (".", "..", ""):
                continue
            rel = f"{rel_prefix}/{base_name}" if rel_prefix else base_name
            full = f"{dir_posix}/{base_name}"
            try:
                size = ftp.size(full)
            except ftplib.error_perm:
                size = None
            if size is not None:
                found.append(rel)
            else:
                try:
                    self._walk_ftp(full, rel, found)
                except ftplib.all_errors:
                    pass

    def is_dir(self, path: str | Path) -> bool:
        ftp = self._connect()
        posix = _to_posix(path)
        orig = ftp.pwd()
        try:
            ftp.cwd(posix)
            return True
        except ftplib.error_perm:
            return False
        finally:
            ftp.cwd(orig)


class SFTPTransport(Transport):
    """SFTP transport using paramiko."""

    def __init__(
        self,
        host: str,
        port: int = 22,
        username: str | None = None,
        password: str | None = None,
        timeout: float = 30.0,
    ):
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.timeout = timeout
        self._ssh: paramiko.SSHClient | None = None
        self._sftp: paramiko.SFTPClient | None = None

    def _connect(self) -> paramiko.SFTPClient:
        if self._sftp is None:
            import paramiko  # local-only use should not require paramiko

            ssh = paramiko.SSHClient()
            ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            ssh.connect(
                hostname=self.host,
                port=self.port,
                username=self.username,
                password=self.password,
                timeout=self.timeout,
            )
            self._ssh = ssh
            self._sftp = ssh.open_sftp()
        return self._sftp

    def _makedirs(self, remote_dir: PurePosixPath) -> None:
        sftp = self._connect()
        parts = remote_dir.parts
        if not parts:
            return
        current = PurePosixPath("/") if remote_dir.is_absolute() else PurePosixPath(".")
        for part in parts:
            if part in ("/", "."):
                continue
            current = current / part
            posix = current.as_posix()
            try:
                sftp.stat(posix)
            except OSError as e:
                if e.errno == errno.ENOENT or isinstance(e, FileNotFoundError):
                    sftp.mkdir(posix)
                else:
                    raise

    def close(self) -> None:
        # Close both even if the first close raises; close() must never raise.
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
        sftp = self._connect()
        posix = _to_posix(path)
        try:
            return sftp.stat(posix).st_size
        except FileNotFoundError:
            return None
        except OSError as e:
            if e.errno == errno.ENOENT:
                return None
            raise

    def download(self, remote_path: str | Path, local_path: Path) -> Path:
        sftp = self._connect()
        posix = _to_posix(remote_path)
        local_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = local_path.with_name(local_path.name + PART_SUFFIX)
        try:
            sftp.get(posix, str(tmp))
            tmp.replace(local_path)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        return local_path

    def upload(self, local_path: Path, remote_path: str | Path) -> None:
        if not local_path.is_file():
            raise FileNotFoundError(f"Local file not found: {local_path}")
        sftp = self._connect()
        posix = _to_posix(remote_path)
        self._makedirs(PurePosixPath(posix).parent)
        tmp_remote = f"{posix}{PART_SUFFIX}"
        try:
            sftp.put(str(local_path), tmp_remote)
            sftp.posix_rename(tmp_remote, posix)
        except Exception:
            try:
                sftp.remove(tmp_remote)
            except OSError:
                pass
            raise

    def list_tree(self, path: str | Path) -> list[str]:
        found: list[str] = []
        self._walk_sftp(_to_posix(path), "", found)
        return sorted(found)

    def _walk_sftp(self, dir_posix: str, rel_prefix: str, found: list[str]) -> None:
        sftp = self._connect()
        try:
            attrs = sftp.listdir_attr(dir_posix)
        except FileNotFoundError:
            raise FileNotFoundError(f"Source directory not found: {dir_posix}")
        except OSError as e:
            if e.errno == errno.ENOENT:
                raise FileNotFoundError(f"Source directory not found: {dir_posix}")
            raise
        for attr in attrs:
            name = attr.filename
            if name in (".", ".."):
                continue
            rel = f"{rel_prefix}/{name}" if rel_prefix else name
            if stat.S_ISDIR(attr.st_mode or 0):
                self._walk_sftp(f"{dir_posix}/{name}", rel, found)
            else:
                found.append(rel)

    def is_dir(self, path: str | Path) -> bool:
        sftp = self._connect()
        posix = _to_posix(path)
        try:
            return stat.S_ISDIR(sftp.stat(posix).st_mode)
        except FileNotFoundError:
            return False
        except OSError as e:
            if e.errno == errno.ENOENT:
                return False
            raise


def build_transport(
    transport: TransportKind | str,
    host: str | None = None,
    port: int | None = None,
    username: str | None = None,
    password: str | None = None,
) -> Transport:
    """Instantiate the appropriate Transport for a SourceConfig or DestinationConfig."""
    # Normalize a plain string to the member, so a typo is a
    # ValueError here instead of falling through to the final raise.
    transport = TransportKind(transport)
    if transport == TransportKind.LOCAL:
        return LocalTransport()

    if transport == TransportKind.FTP:
        if not host:
            raise ValueError("FTP transport requires 'host'")
        if not port:
            raise ValueError("FTP transport requires 'port'")
        if not username:
            raise ValueError("FTP transport requires 'username'")
        if not password:
            raise ValueError("FTP transport requires 'password'")

        return FTPTransport(
            host=host,
            port=port,
            username=username,
            password=password,
        )

    if transport == TransportKind.SFTP:
        if not host:
            raise ValueError("SFTP transport requires 'host'")
        if not port:
            raise ValueError("SFTP transport requires 'port'")
        if not username:
            raise ValueError("SFTP transport requires 'username'")
        if not password:
            raise ValueError("SFTP transport requires 'password'")

        return SFTPTransport(
            host=host,
            port=port,
            username=username,
            password=password,
        )

    raise ValueError(f"Unsupported transport: {transport}")
