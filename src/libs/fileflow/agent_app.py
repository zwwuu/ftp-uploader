import hashlib
import shutil
import subprocess
import sys
import uuid
from pathlib import Path, PurePosixPath

from libs.fileflow.config import AppConfig
from libs.fileflow.context import Context
from libs.fileflow.entities import Status
from libs.fileflow.manifest import MANIFEST_VERSION, Kind, Manifest, ManifestEntry
from libs.fileflow.persistence import build_repository
from libs.fileflow.transport import TransportKind, build_transport
from libs.simple_app import SimpleApp
from libs.utils import exe_dir


class AgentApp(SimpleApp):
    """Base application for FileFlow agents: source -> staging -> process_file -> manifest -> destination."""

    def __init__(self, argv=None):
        super().__init__(argv)
        self.context = self.init_context()
        self.LOGGER.info(f"Context loaded: {self.context.to_dict()}")
        self.app_config = AppConfig.from_dict(self.CONFIGS["app"], self.context)
        self.source_config = self.app_config.source
        self.staging_config = self.app_config.staging
        self.destination_config = self.app_config.destination
        self.ledger = build_repository(self.app_config.ledger_db)
        self.source_transport = build_transport(
            self.source_config.transport,
            host=self.source_config.host,
            port=self.source_config.port,
            username=self.source_config.username,
            password=self.source_config.password,
            key_filename=self.source_config.key_filename,
        )
        self.destination_transport = build_transport(
            self.destination_config.transport,
            host=self.destination_config.host,
            port=self.destination_config.port,
            username=self.destination_config.username,
            password=self.destination_config.password,
            key_filename=self.destination_config.key_filename,
        )
        self.LOGGER.info(f"App config loaded: job={self.app_config.job}: {self.app_config.to_dict()}")

    # ── Hooks ─────────────────────────────────────────────────────────────

    def init_context(self) -> Context:
        """Hook for subclasses to initialize the template context used to resolve config paths."""
        return Context()

    def process_file(self, staging_dir: Path) -> None:
        """Hook for subclasses to manipulate staged files in-place before manifest generation."""

    # ── Pipeline steps ────────────────────────────────────────────────────

    def _run_generator(self) -> None:
        generator = self.source_config.generator
        if not generator:
            return
        if self.source_config.transport != TransportKind.LOCAL:
            raise ValueError("Generator can only run when source transport is 'local'")
        gen_path = Path(generator)
        if not gen_path.is_absolute():
            candidate = exe_dir() / gen_path
            if candidate.is_file():
                gen_path = candidate
        cmd = [sys.executable, str(gen_path)] if gen_path.suffix.lower() == ".py" else [str(gen_path)]
        cmd.extend(self.source_config.generator_args)
        self.LOGGER.info(f"Source missing; running generator: {cmd}")
        subprocess.run(cmd, check=True)
        self.LOGGER.info("Generator completed")

    def _download_to_staging(self, task_staging_dir: Path) -> int:
        """Download the source into local staging and verify downloaded sizes.

        Files land flat in staging; each directory lands as a tree
        under staging/<dirname>/, preserving relative paths. The
        top-level staged names must be unique across both -- a file
        and a directory sharing a name would overwrite each other.
        Returns the number of files downloaded.
        """
        file_count = 0
        seen: set[str] = set()
        with self.source_transport as source_transport:
            if self.source_config.generator and (
                any(not f.optional and not source_transport.exists(f.resolved_path) for f in self.source_config.files)
                or any(
                    not d.optional and not source_transport.is_dir(d.resolved_path)
                    for d in self.source_config.directories
                )
            ):
                self._run_generator()
                if self.source_config.download_manifest:
                    self._generate_source_manifests()

            for file_cfg in self.source_config.files:
                remote_path = file_cfg.resolved_path
                if not source_transport.exists(remote_path):
                    if file_cfg.optional:
                        self.LOGGER.info(f"Skipping missing optional source file: '{remote_path}'")
                        continue
                    raise FileNotFoundError(f"Required source file not found: {remote_path}")

                if remote_path.name in seen:
                    raise ValueError(
                        f"Two source entries share the name '{remote_path.name}': "
                        f"'{remote_path}' collides with an earlier entry"
                    )
                seen.add(remote_path.name)
                local_path = task_staging_dir / remote_path.name
                self.LOGGER.info(f"Downloading '{remote_path}' to '{local_path}'")
                source_transport.download(remote_path, local_path)
                remote_size = source_transport.size(remote_path)
                if remote_size is not None and local_path.stat().st_size != remote_size:
                    raise ValueError(
                        f"Downloaded size mismatch for {local_path.name}: "
                        f"source={remote_size}, staged={local_path.stat().st_size}"
                    )
                file_count += 1

            for dir_cfg in self.source_config.directories:
                remote_dir = dir_cfg.resolved_path
                if not source_transport.is_dir(remote_dir):
                    if dir_cfg.optional:
                        self.LOGGER.info(f"Skipping missing optional source directory: '{remote_dir}'")
                        continue
                    raise FileNotFoundError(f"Required source directory not found: {remote_dir}")

                dirname = remote_dir.name
                dir_key = f"{dirname}/"
                if dir_key in seen:
                    raise ValueError(
                        f"Two source entries share the name '{dir_key}': '{remote_dir}' collides with an earlier entry"
                    )
                seen.add(dir_key)
                relpaths = source_transport.list_tree(remote_dir)
                for rel in relpaths:
                    remote_path = (
                        remote_dir / rel
                        if self.source_config.transport == TransportKind.LOCAL
                        else f"{str(remote_dir).replace('\\', '/')}/{rel}"
                    )
                    if not source_transport.exists(remote_path):
                        # Listed a moment ago, gone now: skip it.
                        self.LOGGER.info(f"Skipping source file that vanished: '{remote_path}'")
                        continue
                    local_path = task_staging_dir / dirname / rel
                    self.LOGGER.info(f"Downloading '{remote_path}' to '{local_path}'")
                    source_transport.download(remote_path, local_path)
                    remote_size = source_transport.size(remote_path)
                    if remote_size is not None and local_path.stat().st_size != remote_size:
                        raise ValueError(
                            f"Downloaded size mismatch for {dirname}/{rel}: "
                            f"source={remote_size}, staged={local_path.stat().st_size}"
                        )
                    file_count += 1

            if self.source_config.download_manifest and file_count > 0:
                self._download_and_verify_source_manifests(source_transport, task_staging_dir)

        return file_count

    def _download_and_verify_source_manifests(self, source_transport, task_staging_dir: Path) -> None:
        """Download source *.manifest.json files and verify staged payload against them."""
        source_dirs: list[Path] = []
        seen_dirs: set[str] = set()
        for entry in [*self.source_config.files, *self.source_config.directories]:
            parent = entry.resolved_path.parent
            key = str(parent)
            if key not in seen_dirs:
                seen_dirs.add(key)
                source_dirs.append(parent)

        manifests_found = 0
        for source_dir in source_dirs:
            relpaths = source_transport.list_tree(source_dir)
            for rel in relpaths:
                if "/" in rel or not rel.endswith(".manifest.json"):
                    continue
                remote_path = (
                    source_dir / rel
                    if self.source_config.transport == TransportKind.LOCAL
                    else f"{str(source_dir).replace('\\', '/').rstrip('/')}/{rel}"
                )
                local_path = task_staging_dir / rel
                self.LOGGER.info(f"Downloading source manifest '{remote_path}' to '{local_path}'")
                source_transport.download(remote_path, local_path)
                remote_size = source_transport.size(remote_path)
                if remote_size is not None and local_path.stat().st_size != remote_size:
                    raise ValueError(
                        f"Downloaded size mismatch for {rel}: source={remote_size}, staged={local_path.stat().st_size}"
                    )
                manifest = Manifest.from_file(local_path)
                problems = manifest.verify(task_staging_dir)
                if problems:
                    raise ValueError(f"Source manifest verification failed for {rel}: {'; '.join(problems)}")
                manifests_found += 1

        if manifests_found == 0:
            raise FileNotFoundError("Required source manifest (*.manifest.json) not found")

    def _generate_source_manifests(self) -> None:
        """Generate *.manifest.json in place for locally generated source entries."""
        entries_by_dir: dict[Path, list[ManifestEntry]] = {}
        for file_cfg in self.source_config.files:
            path = Path(file_cfg.resolved_path)
            if path.is_file():
                entries_by_dir.setdefault(path.parent, []).append(ManifestEntry.from_file(path))
        for dir_cfg in self.source_config.directories:
            path = Path(dir_cfg.resolved_path)
            if path.is_dir():
                entries_by_dir.setdefault(path.parent, []).append(ManifestEntry.from_dir(path))

        for source_dir, entries in entries_by_dir.items():
            entries.sort(key=lambda e: e.name)
            manifest = self._build_manifest(self.app_config.job, entries)
            manifest.write(source_dir)
            self.LOGGER.info(f"Generated source manifest in place at '{source_dir / f'{manifest.task_id}.manifest.json'}'")

    @staticmethod
    def _build_manifest(job: str, entries: list[ManifestEntry]) -> Manifest:
        fingerprint = "|".join(f"{f.kind}:{f.name}:{f.sha256}" for f in entries)
        task_id = hashlib.sha256(f"{job}|{fingerprint}".encode()).hexdigest()
        manifest = Manifest(version=MANIFEST_VERSION, task_id=task_id, job=job)
        for entry in entries:
            manifest.add_entry(entry)
        return manifest

    def _write_manifest(self, job: str, task_staging_dir: Path) -> Manifest:
        """Build and write the manifest from the processed staging directory.

        The manifest's task_id is derived from the job plus the exact
        processed contents, so identical work re-runs under the same id
        and the ledger claim dedups it, while changed content is a new
        id. A directory is a single entry whose sha256 is the tree
        fingerprint.
        """
        entries: list[ManifestEntry] = []
        dest_cfg = self.destination_config
        if dest_cfg.files or dest_cfg.directories:
            for name in sorted(dest_cfg.files):
                path = task_staging_dir / name
                if not path.is_file():
                    raise FileNotFoundError(f"Expected destination file not found in staging: {name}")
                entries.append(ManifestEntry.from_file(path))
            for name in sorted(dest_cfg.directories):
                path = task_staging_dir / name
                if not path.is_dir():
                    raise FileNotFoundError(f"Expected destination directory not found in staging: {name}")
                entries.append(ManifestEntry.from_dir(path))
            entries.sort(key=lambda e: e.name)
        else:
            for path in sorted(task_staging_dir.iterdir(), key=lambda p: p.name):
                if path.name.endswith(".manifest.json"):
                    continue
                if path.is_dir():
                    entries.append(ManifestEntry.from_dir(path))
                elif path.is_file():
                    entries.append(ManifestEntry.from_file(path))

        manifest = self._build_manifest(job, entries)
        manifest.write(task_staging_dir)
        self.LOGGER.info(f"Manifest written for '{job}#{manifest.task_id}' ({len(manifest.entries)} entries)")
        return manifest

    def _upload_to_destination(self, task_staging_dir: Path, manifest: Manifest) -> None:
        """Upload processed files to destination and verify uploaded sizes."""
        cfg = self.destination_config
        items: list[tuple[Path, str, int]] = []
        for entry in manifest.entries:
            if entry.kind == Kind.DIRECTORY:
                staged_dir = task_staging_dir / entry.name
                for p in sorted(staged_dir.rglob("*")):
                    if p.is_file():
                        items.append((p, p.relative_to(staged_dir).as_posix(), p.stat().st_size))
            else:
                items.append((task_staging_dir / entry.name, entry.name, entry.size))

        with self.destination_transport as dest_transport:
            for staged_file, rel_name, expected_size in items:
                if cfg.transport == TransportKind.LOCAL:
                    dest_path = str(cfg.resolved_path / rel_name)
                else:
                    base = str(cfg.resolved_path).replace("\\", "/")
                    dest_path = (PurePosixPath(base) / rel_name).as_posix()
                self.LOGGER.info(f"Uploading '{staged_file}' to '{dest_path}'")
                dest_transport.upload(staged_file, dest_path)
                uploaded_size = dest_transport.size(dest_path)
                if uploaded_size is not None and uploaded_size != expected_size:
                    raise ValueError(
                        f"Destination size mismatch for {dest_path}: expected {expected_size}, got {uploaded_size}"
                    )

            if cfg.upload_manifest:
                manifest_name = f"{manifest.task_id}.manifest.json"
                manifest_file = task_staging_dir / manifest_name
                if cfg.transport == TransportKind.LOCAL:
                    manifest_dest = str(cfg.resolved_path / manifest_name)
                else:
                    base = str(cfg.resolved_path).replace("\\", "/")
                    manifest_dest = (PurePosixPath(base) / manifest_name).as_posix()
                expected_size = manifest_file.stat().st_size
                self.LOGGER.info(f"Uploading manifest '{manifest_file}' to '{manifest_dest}'")
                dest_transport.upload(manifest_file, manifest_dest)
                uploaded_size = dest_transport.size(manifest_dest)
                if uploaded_size is not None and uploaded_size != expected_size:
                    raise ValueError(
                        f"Destination manifest size mismatch for {manifest_dest}: "
                        f"expected {expected_size}, got {uploaded_size}"
                    )

    # ── Lifecycle ─────────────────────────────────────────────────────────

    def run(self) -> int:
        """Execute the full fileflow pipeline for one job run."""
        job = self.app_config.job
        # Task id is derived from the processed manifest, so stage in a
        # scratch dir first; the id lives in the ledger and manifest.
        scratch_dir = self.staging_config.resolved_path / f"tmp-{uuid.uuid4().hex}"
        task_id: str | None = None
        self.LOGGER.info(f"Starting job: '{job}'")
        try:
            scratch_dir.mkdir(parents=True, exist_ok=True)

            file_count = self._download_to_staging(scratch_dir)
            if file_count == 0:
                self.LOGGER.info(f"No files downloaded for job '{job}'; skipping upload")
                shutil.rmtree(scratch_dir, ignore_errors=True)
                return 0

            self.process_file(scratch_dir)

            if not any(
                p.is_file() and not p.name.endswith(".manifest.json")
                for p in scratch_dir.rglob("*")
            ):
                self.LOGGER.info(f"No files left after processing for job '{job}'; skipping upload")
                shutil.rmtree(scratch_dir, ignore_errors=True)
                return 0

            if self.source_config.download_manifest:
                existing_manifests = sorted(scratch_dir.glob("*.manifest.json"))
                if len(existing_manifests) != 1:
                    raise ValueError(
                        f"Expected 1 downloaded manifest in staging, found {len(existing_manifests)}"
                    )
                manifest = Manifest.from_file(existing_manifests[0])
            else:
                manifest = self._write_manifest(job, scratch_dir)
            task_id = manifest.task_id

            # The claim dedups identical work: the id is the content,
            # so a re-run of the same files collides here by design.
            if not self.ledger.claim(task_id=task_id, job=job):
                existing = self.ledger.get(task_id)
                if existing is not None and existing.status == Status.SUCCESS:
                    self.LOGGER.info(f"Task '{job}#{task_id}' already uploaded; skipping")
                    shutil.rmtree(scratch_dir, ignore_errors=True)
                    return 0
                # Not SUCCESS: the previous attempt never finished, so
                # carry on and complete it (re-uploading the same files
                # is harmless -- atomic .part + rename, same content).
                self.LOGGER.info(f"Task '{job}#{task_id}' was started but not completed; continuing")
            else:
                self.LOGGER.info(f"Claimed Task: '{job}#{task_id}'")

            self.ledger.set_status(task_id=task_id, status=Status.PROCESSING)
            manifest_path = scratch_dir / f"{task_id}.manifest.json"
            self.ledger.set_status(
                task_id=task_id,
                status=Status.STAGED,
                entries=[e.to_dict() for e in manifest.entries],
                manifest=str(manifest_path),
            )

            # STAGED means the manifest is safe; UPLOADING means the
            # transfer is actually in flight, so a row stuck in
            # STAGED never started uploading and a row stuck in
            # UPLOADING died mid-transfer. Both resume on re-run.
            self.ledger.set_status(task_id=task_id, status=Status.UPLOADING)
            self._upload_to_destination(scratch_dir, manifest)
            self.ledger.set_status(
                task_id=task_id, status=Status.SUCCESS, destination=str(self.destination_config.resolved_path)
            )
            self.LOGGER.info(f"Completed Task: '{job}#{task_id}'")
            return 0

        except Exception as e:
            # Keep the staging dir for inspection; never upload a bad file.
            # No logging here: SimpleApp.main() logs the unhandled error.
            # task_id is None before the manifest exists, so there is no
            # ledger row to mark FAILED yet.
            if self.ledger and task_id is not None:
                self.ledger.set_status(task_id=task_id, status=Status.FAILED, error=str(e))
            raise

    def teardown(self) -> None:
        """Close open transports and ledger repository."""
        if getattr(self, "source_transport", None) is not None:
            self.source_transport.close()
        if getattr(self, "destination_transport", None) is not None:
            self.destination_transport.close()
        if getattr(self, "ledger", None) is not None:
            self.ledger.close()
