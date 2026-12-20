"""Agent application for flat FileFlow.

Pipeline: resume sealed tasks -> download -> process_file -> seal
manifest -> claim lease -> move payload to staging/tasks/<task_id>
-> upload data, verify hashes, upload manifest last -> SUCCESS.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path, PurePosixPath

from common.simple_app import SimpleApp

from .config import AppConfig, ConfigError
from .context import Context, exe_dir
from .entities import Status
from .manifest import MANIFEST_VERSION, Kind, Manifest, ManifestEntry, validate_relative_path
from .persistence import ClaimOutcome, build_repository
from .transport import TransportKind, build_transport


class AgentApp(SimpleApp):
    """Base application for FileFlow agents."""

    lease_seconds = 6 * 60 * 60

    def __init__(self, argv=None):
        super().__init__(argv)
        self.ledger = None
        self.source_transport = None
        self.destination_transport = None
        try:
            self.context = self.init_context()
            configs = getattr(self, "CONFIGS", None)
            if not isinstance(configs, dict) or "app" not in configs:
                raise ConfigError("AgentApp requires CONFIGS['app']")
            self.app_config = AppConfig.from_dict(configs["app"], self.context)
            self.source_config = self.app_config.source
            self.staging_config = self.app_config.staging
            self.destination_config = self.app_config.destination
            self.owner_token = uuid.uuid4().hex
            self.ledger = build_repository(self.app_config.ledger_db)
            self.source_transport = build_transport(
                self.source_config.transport,
                host=self.source_config.host,
                port=self.source_config.port,
                username=self.source_config.username,
                password=self.source_config.password,
                key_filename=self.source_config.key_filename,
                host_key_policy=self.source_config.host_key_policy,
            )
            self.destination_transport = build_transport(
                self.destination_config.transport,
                host=self.destination_config.host,
                port=self.destination_config.port,
                username=self.destination_config.username,
                password=self.destination_config.password,
                key_filename=self.destination_config.key_filename,
                host_key_policy=self.destination_config.host_key_policy,
            )
        except Exception:
            self.teardown()
            raise
        self.LOGGER.info(
            "App config loaded: job=%s source=%s destination=%s",
            self.app_config.job,
            self.source_config.transport.value,
            self.destination_config.transport.value,
        )

    # Hooks -------------------------------------------------------------

    def init_context(self) -> Context:
        """Hook for subclasses to initialize the template context."""

        return Context()

    def process_file(self, staging_dir: Path) -> None:
        """Hook to manipulate staged files in-place before sealing."""

    # Identity ----------------------------------------------------------

    @property
    def destination_identity(self) -> dict:
        return self.destination_config.identity()

    def _task_id(self, entries: list[ManifestEntry]) -> str:
        payload = {
            "job": self.app_config.job,
            "destination": self.destination_identity,
            "entries": [
                {
                    "kind": entry.kind.value,
                    "name": entry.name,
                    "size": entry.size,
                    "sha256": entry.sha256,
                }
                for entry in sorted(entries, key=lambda item: item.name.casefold())
            ],
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    # Generator ---------------------------------------------------------

    def _run_generator(self) -> None:
        generator = self.source_config.generator
        if not generator:
            return
        gen_path = Path(generator)
        if not gen_path.is_absolute():
            gen_path = exe_dir() / gen_path
        cmd = (
            [sys.executable, str(gen_path)] if gen_path.suffix.lower() == ".py" else [str(gen_path)]
        )
        cmd.extend(self.source_config.generator_args)
        # Never log generator arguments: they may contain secrets.
        self.LOGGER.info("Required source missing; running generator: %s", gen_path.name)
        subprocess.run(
            cmd,
            check=True,
            cwd=exe_dir(),
            timeout=self.source_config.generator_timeout_seconds,
        )
        self.LOGGER.info("Generator completed")

    # Download ----------------------------------------------------------

    def _source_top_level_names(self) -> list[str]:
        names: list[str] = []
        for config in [*self.source_config.files, *self.source_config.directories]:
            name = PurePosixPath(str(config.resolved_path).replace("\\", "/")).name
            if not name:
                raise ValueError(f"Source path has no final name: {config.resolved_path}")
            validate_relative_path(name, "source entry name")
            names.append(name)
        seen: dict[str, str] = {}
        for name in names:
            key = name.casefold()
            if key in seen:
                raise ValueError(
                    f"Two source entries share the name '{name}': collides with '{seen[key]}'"
                )
            seen[key] = name
        return names

    def _verify_download(self, transport, remote_path, local_path: Path, label: str) -> None:
        remote_size = transport.size(remote_path)
        if remote_size is None:
            raise FileNotFoundError(f"Source file vanished: {remote_path}")
        local_size = local_path.stat().st_size
        if local_size != remote_size:
            raise ValueError(
                f"Downloaded size mismatch for {label}: source={remote_size}, staged={local_size}"
            )
        remote_sha = transport.sha256(remote_path)
        if remote_sha is None:
            raise FileNotFoundError(f"Source file vanished: {remote_path}")
        from .manifest import file_fingerprint

        local_sha = file_fingerprint(local_path)
        if local_sha != remote_sha:
            raise ValueError(
                f"Downloaded sha256 mismatch for {label}: source={remote_sha}, staged={local_sha}"
            )

    def _download_to_staging(self, task_staging_dir: Path) -> int:
        """Download sources; return satisfied source-entry count.

        An existing required empty directory is satisfied payload.
        """

        self._source_top_level_names()
        satisfied = 0
        with self.source_transport as source_transport:
            if self.source_config.generator and (
                any(
                    not item.optional and source_transport.size(item.resolved_path) is None
                    for item in self.source_config.files
                )
                or any(
                    not item.optional and not source_transport.is_dir(item.resolved_path)
                    for item in self.source_config.directories
                )
            ):
                self._run_generator()

            for file_cfg in self.source_config.files:
                remote_path = file_cfg.resolved_path
                remote_size = source_transport.size(remote_path)
                if remote_size is None:
                    if file_cfg.optional:
                        self.LOGGER.info("Skipping missing optional source file: %s", remote_path)
                        continue
                    raise FileNotFoundError(f"Required source file not found: {remote_path}")
                local_path = task_staging_dir / remote_path.name
                self.LOGGER.info(
                    "Downloading %s (%d bytes) to %s", remote_path, remote_size, local_path
                )
                source_transport.download(remote_path, local_path)
                self._verify_download(source_transport, remote_path, local_path, remote_path.name)
                satisfied += 1

            for dir_cfg in self.source_config.directories:
                remote_dir = dir_cfg.resolved_path
                if not source_transport.is_dir(remote_dir):
                    if dir_cfg.optional:
                        self.LOGGER.info(
                            "Skipping missing optional source directory: %s", remote_dir
                        )
                        continue
                    raise FileNotFoundError(f"Required source directory not found: {remote_dir}")
                dirname = remote_dir.name
                staged_dir = task_staging_dir / dirname
                staged_dir.mkdir(parents=True, exist_ok=True)

                directories = source_transport.list_directories(remote_dir)
                files = source_transport.list_tree(remote_dir)
                seen: dict[str, str] = {}
                for rel in [*directories, *files]:
                    validate_relative_path(rel, "remote tree path")
                    key = rel.casefold()
                    if key in seen:
                        raise ValueError(
                            f"Remote tree path collision: {rel!r} collides with {seen[key]!r}"
                        )
                    seen[key] = rel
                for rel in files:
                    for other in files:
                        if other != rel and other.casefold().startswith(f"{rel.casefold()}/"):
                            raise ValueError(
                                f"Remote tree path conflict: {rel!r} conflicts with {other!r}"
                            )

                for rel in sorted(directories, key=lambda item: (item.count("/"), item)):
                    target = staged_dir.joinpath(*rel.split("/"))
                    if not target.resolve().is_relative_to(staged_dir.resolve()):
                        raise ValueError(f"Remote tree path escapes staging: {rel}")
                    target.mkdir(parents=True, exist_ok=True)

                for rel in files:
                    if self.source_config.transport == TransportKind.LOCAL:
                        remote_path = Path(remote_dir).joinpath(*rel.split("/"))
                    else:
                        remote_path = f"{str(remote_dir).rstrip('/')}/{rel}"
                    remote_size = source_transport.size(remote_path)
                    if remote_size is None:
                        raise FileNotFoundError(f"Source file vanished: {remote_path}")
                    local_path = staged_dir.joinpath(*rel.split("/"))
                    if not local_path.resolve().is_relative_to(staged_dir.resolve()):
                        raise ValueError(f"Remote tree path escapes staging: {rel}")
                    self.LOGGER.info(
                        "Downloading %s (%d bytes) to %s", remote_path, remote_size, local_path
                    )
                    source_transport.download(remote_path, local_path)
                    self._verify_download(
                        source_transport, remote_path, local_path, f"{dirname}/{rel}"
                    )
                satisfied += 1
        return satisfied

    # Manifest ----------------------------------------------------------

    @staticmethod
    def _staged_path(task_staging_dir: Path, name: str) -> Path:
        validate_relative_path(name, "destination name")
        current = task_staging_dir
        for part in name.split("/"):
            current = current / part
            if current.is_symlink():
                raise ValueError(f"Symlink is not allowed in staged payload: {name}")
        return current

    @staticmethod
    def _prune_to_entries(task_staging_dir: Path, entries: list[ManifestEntry]) -> None:
        """Drop unselected process leftovers so the sealed payload is exact."""

        allowed: set[str] = set()
        for entry in entries:
            parts = entry.name.split("/")
            for index in range(1, len(parts) + 1):
                allowed.add("/".join(parts[:index]))
            if entry.kind == Kind.DIRECTORY:
                root = task_staging_dir.joinpath(*parts)
                for current, dirnames, filenames in os.walk(root):
                    current_path = Path(current)
                    for name in [*dirnames, *filenames]:
                        allowed.add((current_path / name).relative_to(task_staging_dir).as_posix())
        for current, dirnames, filenames in os.walk(task_staging_dir, topdown=False):
            current_path = Path(current)
            for name in filenames:
                path = current_path / name
                if path.relative_to(task_staging_dir).as_posix() not in allowed:
                    path.unlink()
            for name in dirnames:
                path = current_path / name
                rel = path.relative_to(task_staging_dir).as_posix()
                if rel not in allowed:
                    if path.is_symlink():
                        path.unlink()
                    else:
                        shutil.rmtree(path, ignore_errors=True)

    def _build_manifest(self, task_staging_dir: Path) -> Manifest:
        entries: list[ManifestEntry] = []
        dest_cfg = self.destination_config
        if dest_cfg.files or dest_cfg.directories:
            for name in sorted(dest_cfg.files, key=str.casefold):
                path = self._staged_path(task_staging_dir, name)
                if not path.is_file():
                    raise FileNotFoundError(
                        f"Expected destination file not found in staging: {name}"
                    )
                entries.append(ManifestEntry.from_file(path, name=name))
            for name in sorted(dest_cfg.directories, key=str.casefold):
                path = self._staged_path(task_staging_dir, name)
                if not path.is_dir():
                    raise FileNotFoundError(
                        f"Expected destination directory not found in staging: {name}"
                    )
                entries.append(ManifestEntry.from_dir(path, name=name))
        else:
            for path in sorted(task_staging_dir.iterdir(), key=lambda item: item.name.casefold()):
                if path.is_symlink():
                    raise ValueError(f"Symlink is not allowed in staged payload: {path.name}")
                if path.is_dir():
                    entries.append(ManifestEntry.from_dir(path, name=path.name))
                elif path.is_file():
                    entries.append(ManifestEntry.from_file(path, name=path.name))
                else:
                    raise ValueError(f"Special file is not allowed in staged payload: {path.name}")
        if not entries:
            raise ValueError("No payload entries to seal")
        if dest_cfg.files or dest_cfg.directories:
            self._prune_to_entries(task_staging_dir, entries)
        entries.sort(key=lambda entry: entry.name.casefold())
        manifest = Manifest(
            version=MANIFEST_VERSION,
            task_id=self._task_id(entries),
            job=self.app_config.job,
        )
        for entry in entries:
            manifest.add_entry(entry)
        manifest.write(task_staging_dir)
        self.LOGGER.info(
            "Manifest written for %s#%s (%d entries)",
            self.app_config.job,
            manifest.task_id,
            len(manifest.entries),
        )
        return manifest

    # Upload ------------------------------------------------------------

    def _destination_path(self, rel_name: str) -> str:
        validate_relative_path(rel_name, "destination relative path")
        cfg = self.destination_config
        if cfg.transport == TransportKind.LOCAL:
            return str(Path(cfg.resolved_path).joinpath(*rel_name.split("/")))
        return (PurePosixPath(str(cfg.resolved_path)) / rel_name).as_posix()

    def _upload_payload(self, payload_dir: Path, manifest: Manifest) -> None:
        problems = manifest.verify(payload_dir)
        if problems:
            raise ValueError(f"Staged payload does not verify: {'; '.join(problems)}")

        directories: set[str] = set()
        files: list[tuple[Path, str]] = []

        def add_directory(rel: str) -> None:
            parts = rel.split("/")
            for index in range(1, len(parts) + 1):
                directories.add("/".join(parts[:index]))

        for entry in manifest.entries:
            staged = payload_dir.joinpath(*entry.name.split("/"))
            if entry.kind == Kind.DIRECTORY:
                add_directory(entry.name)
                for current, dirnames, filenames in os.walk(staged):
                    dirnames.sort(key=str.casefold)
                    filenames.sort(key=str.casefold)
                    current_path = Path(current)
                    for dirname in dirnames:
                        child = current_path / dirname
                        if child.is_symlink():
                            raise ValueError(f"Symlink is not allowed in staged payload: {child}")
                        rel = child.relative_to(payload_dir).as_posix()
                        add_directory(rel)
                    for filename in filenames:
                        child = current_path / filename
                        if child.is_symlink() or not child.is_file():
                            raise ValueError(f"Invalid staged payload file: {child}")
                        files.append((child, child.relative_to(payload_dir).as_posix()))
            else:
                parent = PurePosixPath(entry.name).parent.as_posix()
                if parent != ".":
                    add_directory(parent)
                files.append((staged, entry.name))

        manifest_rel = manifest.filename
        all_paths = [*directories, *[rel for _path, rel in files], manifest_rel]
        seen: dict[str, str] = {}
        for rel in all_paths:
            validate_relative_path(rel, "destination relative path")
            key = rel.casefold()
            if key in seen:
                raise ValueError(f"Destination path collision: {rel!r} collides with {seen[key]!r}")
            seen[key] = rel
        file_paths = [rel for _path, rel in files] + [manifest_rel]
        for rel in file_paths:
            for other in all_paths:
                if other != rel and other.casefold().startswith(f"{rel.casefold()}/"):
                    raise ValueError(f"Destination path conflict: {rel!r} conflicts with {other!r}")

        from .manifest import file_fingerprint

        with self.destination_transport as dest_transport:
            dest_transport.mkdir(str(self.destination_config.resolved_path))
            for rel in sorted(directories, key=lambda item: (item.count("/"), item.casefold())):
                dest_transport.mkdir(self._destination_path(rel))

            for staged_file, rel_name in sorted(files, key=lambda item: item[1].casefold()):
                dest_path = self._destination_path(rel_name)
                expected_size = staged_file.stat().st_size
                expected_sha = file_fingerprint(staged_file)
                self.LOGGER.info("Uploading %s to %s", staged_file, dest_path)
                dest_transport.upload(staged_file, dest_path)
                uploaded_size = dest_transport.size(dest_path)
                if uploaded_size is None:
                    raise ValueError(f"Destination file missing after upload: {dest_path}")
                if uploaded_size != expected_size:
                    raise ValueError(
                        f"Destination size mismatch for {dest_path}: "
                        f"expected {expected_size}, got {uploaded_size}"
                    )
                uploaded_sha = dest_transport.sha256(dest_path)
                if uploaded_sha is None:
                    raise ValueError(f"Destination file missing after upload: {dest_path}")
                if uploaded_sha != expected_sha:
                    raise ValueError(
                        f"Destination sha256 mismatch for {dest_path}: "
                        f"expected {expected_sha}, got {uploaded_sha}"
                    )

            manifest_file = payload_dir / manifest_rel
            manifest_dest = self._destination_path(manifest_rel)
            expected_size = manifest_file.stat().st_size
            expected_sha = file_fingerprint(manifest_file)
            self.LOGGER.info("Uploading manifest %s to %s", manifest_file, manifest_dest)
            dest_transport.upload(manifest_file, manifest_dest)
            uploaded_size = dest_transport.size(manifest_dest)
            uploaded_sha = dest_transport.sha256(manifest_dest)
            if uploaded_size != expected_size or uploaded_sha != expected_sha:
                raise ValueError(
                    f"Destination manifest verification failed for {manifest_dest}: "
                    f"size={uploaded_size}, sha256={uploaded_sha}"
                )

    # Resume ------------------------------------------------------------

    def _resume_incomplete(self) -> int:
        """Resume sealed tasks; return how many completed this run."""

        completed = 0
        identity = self.destination_identity
        for task in self.ledger.list_incomplete(self.app_config.job):
            detail = task.detail_dict()
            if detail.get("destination") != identity:
                continue
            claim = self.ledger.claim(
                task_id=task.task_id,
                job=self.app_config.job,
                owner_token=self.owner_token,
                lease_seconds=self.lease_seconds,
                detail={"destination": identity},
            )
            if claim.outcome == ClaimOutcome.SUCCESS:
                continue
            if claim.outcome == ClaimOutcome.IN_PROGRESS:
                raise RuntimeError(
                    f"Task {self.app_config.job}#{task.task_id} is already in progress "
                    "under a live lease"
                )
            detail = claim.detail or detail
            payload_value = detail.get("payload_dir")
            manifest_value = detail.get("manifest")
            payload_dir = Path(payload_value) if isinstance(payload_value, str) else None
            expected_payload = (
                self.staging_config.resolved_path / "tasks" / task.task_id
            ).resolve()
            try:
                if payload_dir is None or payload_dir.resolve() != expected_payload:
                    raise ValueError("ledger detail has no valid payload_dir")
                manifest_path = payload_dir / f"{task.task_id}.manifest.json"
                if not manifest_path.is_file() or manifest_path.is_symlink():
                    raise ValueError("staged manifest is missing")
                manifest = Manifest.from_file(manifest_path)
                if manifest.task_id != task.task_id or manifest.job != self.app_config.job:
                    raise ValueError("staged manifest identity does not match ledger task")
                problems = manifest.verify(payload_dir)
                if problems:
                    raise ValueError("; ".join(problems))
                if isinstance(manifest_value, str):
                    receipt = Path(manifest_value)
                    if not receipt.is_file():
                        receipt.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(manifest_path, receipt)
            except Exception as e:  # noqa: BLE001 -- corrupt resume payload must not block fresh work
                self.LOGGER.error(
                    "Discarding unresumable staged task %s#%s: %s",
                    self.app_config.job,
                    task.task_id,
                    e,
                )
                self.ledger.set_status(
                    task.task_id,
                    Status.FAILED,
                    owner_token=self.owner_token,
                    lease_seconds=self.lease_seconds,
                    error=f"unresumable staged payload: {e}",
                )
                if payload_dir is not None and payload_dir.resolve() == expected_payload:
                    shutil.rmtree(payload_dir, ignore_errors=True)
                continue

            self.LOGGER.info("Resuming staged task %s#%s", self.app_config.job, task.task_id)
            try:
                self.ledger.set_status(
                    task.task_id,
                    Status.UPLOADING,
                    owner_token=self.owner_token,
                    lease_seconds=self.lease_seconds,
                    payload_dir=str(payload_dir),
                    manifest=str(manifest_value) if manifest_value else str(manifest_path),
                    destination=identity,
                    entries=[entry.to_dict() for entry in manifest.entries],
                )
                self._upload_payload(payload_dir, manifest)
                self.ledger.set_status(
                    task.task_id,
                    Status.SUCCESS,
                    owner_token=self.owner_token,
                    lease_seconds=self.lease_seconds,
                    destination=identity,
                )
            except Exception as e:
                try:
                    self.ledger.set_status(
                        task.task_id,
                        Status.FAILED,
                        owner_token=self.owner_token,
                        lease_seconds=self.lease_seconds,
                        error=str(e),
                    )
                except Exception as status_error:  # noqa: BLE001 -- preserve upload failure
                    self.LOGGER.error("Could not mark resumed task FAILED: %s", status_error)
                raise
            shutil.rmtree(payload_dir, ignore_errors=True)
            completed += 1
            self.LOGGER.info("Completed resumed task %s#%s", self.app_config.job, task.task_id)
        return completed

    # Lifecycle ---------------------------------------------------------

    def run(self) -> int:
        job = self.app_config.job
        self.LOGGER.info("Starting job: %s", job)
        if self._resume_incomplete():
            # A resumed sealed batch is this run's work; fresh source
            # content is picked up on the next run. This also lets a
            # resume succeed after the source has gone away.
            self.LOGGER.info("Resumed staged work for job %s; skipping fresh download", job)
            return 0

        scratch_dir = self.staging_config.resolved_path / f"tmp-{uuid.uuid4().hex}"
        payload_dir: Path | None = None
        task_id: str | None = None
        claimed = False
        sealed = False
        try:
            scratch_dir.mkdir(parents=True, exist_ok=False)
            satisfied = self._download_to_staging(scratch_dir)
            if satisfied == 0:
                self.LOGGER.info("No source entries satisfied for job %s; skipping", job)
                shutil.rmtree(scratch_dir, ignore_errors=True)
                return 0

            self.process_file(scratch_dir)
            if not any(True for _ in scratch_dir.iterdir()):
                self.LOGGER.info("No payload left after processing for job %s; skipping", job)
                shutil.rmtree(scratch_dir, ignore_errors=True)
                return 0

            manifest = self._build_manifest(scratch_dir)
            task_id = manifest.task_id
            claim = self.ledger.claim(
                task_id=task_id,
                job=job,
                owner_token=self.owner_token,
                lease_seconds=self.lease_seconds,
                detail={"destination": self.destination_identity},
            )
            if claim.outcome == ClaimOutcome.SUCCESS:
                self.LOGGER.info("Task %s#%s already uploaded; skipping", job, task_id)
                shutil.rmtree(scratch_dir, ignore_errors=True)
                return 0
            if claim.outcome == ClaimOutcome.IN_PROGRESS:
                shutil.rmtree(scratch_dir, ignore_errors=True)
                raise RuntimeError(
                    f"Task {job}#{task_id} is already in progress under a live lease"
                )
            claimed = True
            self.ledger.set_status(
                task_id,
                Status.PROCESSING,
                owner_token=self.owner_token,
                lease_seconds=self.lease_seconds,
                destination=self.destination_identity,
            )

            payload_dir = self.staging_config.resolved_path / "tasks" / task_id
            payload_dir.parent.mkdir(parents=True, exist_ok=True)
            if payload_dir.exists():
                # Same task identity means same job/destination/content.
                # Reuse only a payload that verifies exactly; otherwise
                # replace the corrupt leftover while holding the lease.
                reuse = False
                try:
                    existing = Manifest.from_file(payload_dir / manifest.filename)
                    reuse = (
                        existing.task_id == task_id
                        and existing.job == job
                        and [entry.to_dict() for entry in existing.entries]
                        == [entry.to_dict() for entry in manifest.entries]
                        and not existing.verify(payload_dir)
                    )
                except Exception:  # noqa: BLE001 -- corrupt leftover is replaced below
                    reuse = False
                if reuse:
                    manifest = existing
                    shutil.rmtree(scratch_dir, ignore_errors=True)
                else:
                    shutil.rmtree(payload_dir)
                    shutil.move(str(scratch_dir), str(payload_dir))
            else:
                shutil.move(str(scratch_dir), str(payload_dir))
            sealed = True

            manifests_dir = self.staging_config.resolved_path / "manifests"
            manifests_dir.mkdir(parents=True, exist_ok=True)
            manifest_receipt = manifests_dir / manifest.filename
            shutil.copy2(payload_dir / manifest.filename, manifest_receipt)
            self.ledger.set_status(
                task_id,
                Status.STAGED,
                owner_token=self.owner_token,
                lease_seconds=self.lease_seconds,
                entries=[entry.to_dict() for entry in manifest.entries],
                manifest=str(manifest_receipt),
                payload_dir=str(payload_dir),
                destination=self.destination_identity,
            )
            self.ledger.set_status(
                task_id,
                Status.UPLOADING,
                owner_token=self.owner_token,
                lease_seconds=self.lease_seconds,
            )
            self._upload_payload(payload_dir, manifest)
            self.ledger.set_status(
                task_id,
                Status.SUCCESS,
                owner_token=self.owner_token,
                lease_seconds=self.lease_seconds,
                destination=self.destination_identity,
            )
            shutil.rmtree(payload_dir, ignore_errors=True)
            self.LOGGER.info("Completed task %s#%s", job, task_id)
            return 0
        except Exception as e:
            if claimed and task_id is not None:
                try:
                    self.ledger.set_status(
                        task_id,
                        Status.FAILED,
                        owner_token=self.owner_token,
                        lease_seconds=self.lease_seconds,
                        error=str(e),
                        destination=self.destination_identity,
                        payload_dir=str(payload_dir) if payload_dir is not None else None,
                    )
                except Exception as status_error:  # noqa: BLE001 -- preserve original failure
                    self.LOGGER.error("Could not mark task FAILED: %s", status_error)
            if not sealed:
                shutil.rmtree(scratch_dir, ignore_errors=True)
            raise

    def teardown(self) -> None:
        if getattr(self, "source_transport", None) is not None:
            self.source_transport.close()
            self.source_transport = None
        if getattr(self, "destination_transport", None) is not None:
            self.destination_transport.close()
            self.destination_transport = None
        if getattr(self, "ledger", None) is not None:
            self.ledger.close()
            self.ledger = None
