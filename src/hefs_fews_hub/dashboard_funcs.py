"""Utility functions for the RTI HEFS dashboard."""
import asyncio
import contextlib
import json
import logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import threading
import traceback
import zipfile
from collections.abc import Callable
from concurrent import futures
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Protocol

logger = logging.getLogger("HEFS-Dashboard")
logger.setLevel(logging.INFO)
_logger_lock = threading.Lock()
_provision_lock = threading.Lock()

with contextlib.suppress(ImportError):
    import s3fs
    s3 = s3fs.S3FileSystem(anon=False)

BUCKET_NAME = "ciroh-rti-hefs-data-use1"
FEWS_INSTALL_DIR = Path("/opt", "fews")
RFC_IDS = (
    "ABRFC", "APRFC", "CBRFC", "CNRFC", "LMRFC", "MARFC", "MBRFC",
    "NCRFC", "NERFC", "NWRFC", "OHRFC", "SERFC", "WGRFC",
)
DESTINATION_ENV = "HEFS_FEWS_DOWNLOAD_DIR"
LAUNCH_SCRIPT = "start_fews_standalone.sh"
MIN_STORAGE_MARGIN = 64 * 1024**2
DOWNLOAD_WORKERS = 4
PLUGIN_ARCHIVE_KEY = "HEFS_FEWS/ohdPlugins_25.1.zip"
PATCH_JAR_KEY = "HEFS_FEWS/fews-NA-202402-611181617-patch.jar"
PLUGIN_ARCHIVE_NAME = Path(PLUGIN_ARCHIVE_KEY).name
PATCH_JAR_NAME = Path(PATCH_JAR_KEY).name
PLUGINS_DIR = Path("ohdPlugins")
OHD_MODEL_LINK = Path("Models/ohd")


def set_up_logger(file_path: str | Path) -> logging.Logger:
    """Share one timestamped technical log among Panel sessions."""
    path = Path(file_path).resolve()
    with _logger_lock:
        if not any(
            isinstance(handler, logging.FileHandler) and handler.baseFilename == str(path)
            for handler in logger.handlers
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            handler = logging.FileHandler(path, encoding="utf-8")
            handler.setFormatter(logging.Formatter(
                "%(asctime)s | %(levelname)s | %(name)s | %(message)s"
            ))
            logger.addHandler(handler)
    return logger


def log_failure(context: str, error: BaseException) -> None:
    """Log the original exception chain and stack locations without secret-bearing values."""
    chain = []
    seen: set[int] = set()
    while id(error) not in seen:
        seen.add(id(error))
        frames = traceback.extract_tb(error.__traceback__)
        locations = "\n".join(
            f"  {Path(frame.filename).name}:{frame.lineno} in {frame.name}" for frame in frames
        )
        errno = error.errno if isinstance(error, OSError) else None
        code = error.returncode if isinstance(error, subprocess.CalledProcessError) else errno
        chain.append(f"{type(error).__name__} (code={code if type(code) is int else None})\n{locations}")
        next_error = error.__cause__ or (
            None if error.__suppress_context__ else error.__context__
        )
        if next_error is None:
            break
        error = next_error
    logger.error("%s\n%s", context, "\nCaused by: ".join(chain))


def extract_archive(
        archive: str | Path,
        extract_path: str | Path
 ) -> None:
    """Extract the file from an archive to a specified directory."""
    # NOTE: Assumes only a single file.
    shutil.unpack_archive(archive, extract_path)
    Path(archive).unlink()


def s3_download_file(remote_filepath: str, local_filepath: str) -> None:
    """Download a file from an S3 bucket."""
    Path(local_filepath).parent.mkdir(exist_ok=True, parents=True)
    s3_path = f"{BUCKET_NAME}/{remote_filepath}"
    s3.get(s3_path, local_filepath)


def s3_download_directory(prefix, local, bucket=BUCKET_NAME):
    """Download a directory from an S3 bucket using s3fs."""
    # Ensure local directory exists
    Path(local).mkdir(exist_ok=True, parents=True)
    
    # Construct S3 path
    s3_path = f"{bucket}/{prefix}"
    
    # Get all files in the directory
    files = s3.glob(f"{s3_path}/**")
    
    def download_file(s3_file):
        # Skip directories
        if s3_file.endswith('/'):
            return
        
        # Calculate relative path and local destination
        relative_path = s3_file.replace(f"{bucket}/{prefix}", "").lstrip('/')
        dest_pathname = os.path.join(local, relative_path)
        
        # Create parent directory if needed
        os.makedirs(os.path.dirname(dest_pathname), exist_ok=True)
        
        # Download file
        s3.get(s3_file, dest_pathname)
    
    # Download files in parallel
    with futures.ThreadPoolExecutor() as executor:
        futures.wait(
            [executor.submit(download_file, f) for f in files],
            return_when=futures.FIRST_EXCEPTION,
        )
    print("Download complete.")


def s3_list_contents(prefix: str) -> list[str]:
    """List the contents of an S3 bucket."""
    s3_path = f"{BUCKET_NAME}/{prefix}"
    files = s3.ls(s3_path, detail=False)
    # Remove bucket name from paths to match original behavior
    filelist = [f.replace(f"{BUCKET_NAME}/", "") for f in files]
    return filelist


class Phase(Enum):
    SELECTION = "Validating the RFC/configuration selection"
    DESTINATION = "Validating the destination"
    LISTING = "Retrieving the S3 object list"
    DIRECTORIES = "Preparing local directories"
    DOWNLOAD = "Downloading configuration files"
    VERIFY = "Verifying downloaded files"
    SHORTCUT = "Creating or updating the FEWS shortcut"
    COMPLETE = "Completing configuration setup"


@dataclass(frozen=True)
class Storage:
    destination: Path
    available: int
    required: int
    incomplete: bool

    def describe(self) -> str:
        estimate = "at least " if self.incomplete else ""
        return (
            f"Destination: {self.destination}\n"
            f"Estimated required: {estimate}{human_size(self.required)} (includes working margin)\n"
            f"Available: {human_size(self.available)}"
        )


@dataclass(frozen=True)
class Progress:
    phase: Phase
    file_number: int = 0
    total: int = 0
    filename: str = ""
    storage: Storage | None = None


@dataclass(frozen=True)
class SetupResult:
    rfc: str
    destination: Path
    file_count: int
    shortcut: Path
    fews_root: Path
    warnings: tuple[str, ...] = ()


class SetupError(Exception):
    def __init__(self, phase: Phase, detail: str):
        self.phase = phase
        super().__init__(detail)


class ActionableError(Exception):
    """An internally authored message safe to show in the dashboard."""


@dataclass(frozen=True)
class S3Object:
    key: str
    size: int | None


@dataclass(frozen=True)
class DownloadJob:
    obj: S3Object
    temporary_path: Path
    destination: Path | None
    name: str


class ObjectSource(Protocol):
    def list_objects(self, prefix: str) -> list[S3Object]: ...

    def download(self, key: str, target: Path) -> None: ...

    def download_directory(
        self, prefix: str, target: Path, on_file: Callable[[str], None] | None = None,
    ) -> None: ...


class AwsCliSource:
    """Use the same AWS CLI credentials and bucket as the recursive copy."""

    def list_objects(self, prefix: str) -> list[S3Object]:
        process = subprocess.run(
            ["aws", "s3api", "list-objects-v2", "--bucket", BUCKET_NAME,
             "--prefix", prefix, "--output", "json"],
            env={**os.environ, "AWS_PAGER": ""},
            check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        # AWS CLI auto-paginates JSON output unless --no-paginate is specified.
        listing = json.loads(process.stdout)
        objects = []
        for item in listing.get("Contents", []):
            size = item.get("Size")
            objects.append(S3Object(
                item["Key"], size if type(size) is int and size >= 0 else None
            ))
        return objects

    def download(self, key: str, target: Path) -> None:
        subprocess.run(
            ["aws", "s3", "cp", f"s3://{BUCKET_NAME}/{key}", str(target), "--only-show-errors"],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    def download_directory(
        self, prefix: str, target: Path, on_file: Callable[[str], None] | None = None,
    ) -> None:
        target.mkdir(parents=True, exist_ok=True)
        source_uri = f"s3://{BUCKET_NAME}/{prefix}"
        command = [
            "aws", "s3", "cp", source_uri, str(target), "--recursive", "--no-progress",
            "--exclude", PATCH_JAR_NAME,
            "--exclude", f"{PLUGINS_DIR.as_posix()}/*",
            "--exclude", OHD_MODEL_LINK.as_posix(),
            "--exclude", f"{OHD_MODEL_LINK.as_posix()}/*",
        ]
        process = subprocess.Popen(
            command, env={**os.environ, "AWS_PAGER": ""},
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1,
        )
        if process.stdout is None:
            raise RuntimeError("Could not read AWS CLI transfer progress.")
        try:
            for line in process.stdout:
                if not line.startswith("download: "):
                    continue
                source_path = line[len("download: "):].split(" to ", 1)[0]
                if not source_path.startswith(source_uri):
                    continue
                relative = Path(source_path[len(source_uri):])
                if on_file is not None:
                    on_file(display_filename(relative) or "a configuration file")
            return_code = process.wait()
        finally:
            process.stdout.close()
        if return_code:
            raise subprocess.CalledProcessError(return_code, command)


def read_configured_destination(config_dir: Path) -> str:
    """Read the dashboard settings from the user's Jupyter configuration directory."""
    try:
        settings = json.loads(
            (config_dir / "hefs_fews_dashboard.json").read_text(encoding="utf-8")
        )
    except FileNotFoundError:
        return ""
    if not isinstance(settings, dict) or not isinstance(settings.get("download_dir", ""), str):
        raise ActionableError("Dashboard settings must contain a string download_dir.")
    return settings.get("download_dir", "")


def resolve_destination(selected: str = "", configured: str = "") -> Path:
    value = next(
        (value for value in (selected, configured, os.getenv(DESTINATION_ENV, "")) if value.strip()),
        str(Path.home()),
    )
    path = Path(value).expanduser().resolve()
    if any(ord(char) < 32 or ord(char) == 127 for char in str(path)):
        raise ActionableError("The destination contains unsupported control characters.")
    return path


def human_size(size: int) -> str:
    for unit, divisor in (("GiB", 1024**3), ("MiB", 1024**2), ("KiB", 1024)):
        if size >= divisor:
            return f"{size / divisor:.1f} {unit}"
    return f"{size} B"


def destination_free_space(path: Path) -> int:
    """Preview the filesystem of the nearest existing parent without creating anything."""
    directory = path
    while not directory.exists() and directory != directory.parent:
        directory = directory.parent
    return shutil.disk_usage(directory).free


def validate_destination(path: Path) -> None:
    if path.exists() and not path.is_dir():
        raise ActionableError("The destination is a file. Choose a directory.")
    try:
        path.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=path) as probe:
            probe.write(b"\0")
    except OSError as error:
        raise ActionableError("Cannot create or write to the destination. Choose a writable directory.") from error


def display_filename(relative: Path) -> str:
    name = relative.as_posix()
    # Do not render URLs, query strings, token-like values, or known credential values.
    if not re.fullmatch(r"[a-zA-Z0-9_./() -]{1,180}", name):
        return ""
    if re.search(r"[A-Za-z0-9_+\-]{20,}", name) or any(
        value and value in name for key, value in os.environ.items()
        if any(word in key.upper() for word in ("PASSWORD", "TOKEN", "SECRET", "ACCESS_KEY"))
    ):
        return ""
    return name


def _object_files(objects: list[S3Object], prefix: str) -> dict[Path, S3Object]:
    files: dict[Path, S3Object] = {}
    has_files = False
    for obj in objects:
        if not obj.key.startswith(prefix):
            raise ActionableError("S3 returned a file outside the selected configuration.")
        if obj.key.endswith("/"):
            continue  # S3 directory markers are not files.
        has_files = True
        parts = obj.key[len(prefix):].split("/")
        if any(part in ("", ".", "..") or "\0" in part for part in parts):
            raise ActionableError("The configuration contains an invalid relative file path.")
        relative = Path(PurePosixPath(*parts))
        if (
            relative == Path(PATCH_JAR_NAME)
            or relative == PLUGINS_DIR
            or PLUGINS_DIR in relative.parents
            or relative == OHD_MODEL_LINK
            or OHD_MODEL_LINK in relative.parents
        ):
            continue
        if parts[0] == LAUNCH_SCRIPT or relative in files:
            raise ActionableError("The configuration contains conflicting file paths.")
        files[relative] = obj
    if not has_files:
        raise ActionableError("No configuration files were found for this RFC.")
    if any(parent in files for file in files for parent in file.parents):
        raise ActionableError("The configuration has a file where a directory is needed.")
    return files


def _required_s3_object(source: ObjectSource, key: str) -> S3Object:
    for obj in source.list_objects(key):
        if obj.key == key:
            return obj
    raise ActionableError(f"Required S3 object is missing: {Path(key).name}.")


def _verify_file(path: Path, obj: S3Object, filename: str | None = None) -> None:
    filename = filename or Path(obj.key).name
    try:
        info = path.lstat()
    except FileNotFoundError as error:
        raise ActionableError(f"Missing downloaded file: {filename}.") from error
    if not stat.S_ISREG(info.st_mode) or (obj.size is not None and info.st_size != obj.size):
        raise ActionableError(f"Downloaded file did not match the expected type or size: {filename}.")


def _verify_files(staged: Path, files: dict[Path, S3Object]) -> None:
    for relative, obj in files.items():
        filename = display_filename(relative) or "a configuration file"
        _verify_file(staged / relative, obj, filename)


def _remove_path(path: Path) -> None:
    if not os.path.lexists(path):
        return
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def _extract_plugin_archive(archive_path: Path, region_home: Path, base: Path) -> None:
    plugin_directory = region_home / PLUGINS_DIR
    members: list[tuple[zipfile.ZipInfo, Path]] = []
    seen: set[Path] = set()
    expanded_size = 0
    try:
        with zipfile.ZipFile(archive_path) as archive:
            for member in archive.infolist():
                if "\\" in member.filename:
                    raise ActionableError("The OHD plugins archive contains an invalid path.")
                raw_parts = member.filename.split("/")
                if member.is_dir() and raw_parts[-1] == "":
                    raw_parts.pop()
                if (
                    member.filename.startswith("/")
                    or not raw_parts
                    or raw_parts[0] != PLUGINS_DIR.name
                    or any(part in ("", ".", "..") for part in raw_parts)
                ):
                    raise ActionableError("The OHD plugins archive contains an invalid path.")
                mode = (member.external_attr >> 16) & 0xFFFF
                if stat.S_ISLNK(mode):
                    raise ActionableError("The OHD plugins archive must not contain symbolic links.")
                relative_parts = raw_parts[1:]
                if not relative_parts:
                    if not member.is_dir():
                        raise ActionableError("The OHD plugins archive has an invalid root entry.")
                    continue
                relative = Path(*relative_parts)
                if relative in seen:
                    raise ActionableError("The OHD plugins archive contains duplicate paths.")
                seen.add(relative)
                members.append((member, relative))
                if not member.is_dir():
                    expanded_size += member.file_size

        if not any(not member.is_dir() for member, _ in members):
            raise ActionableError("The OHD plugins archive contains no files.")
        available = destination_free_space(base)
        required = expanded_size + max(MIN_STORAGE_MARGIN, (expanded_size + 19) // 20)
        if required > available:
            raise ActionableError("Insufficient free storage to extract the OHD plugins. Choose another destination.")

        _remove_path(plugin_directory)
        with zipfile.ZipFile(archive_path) as archive:
            for member, relative in members:
                target = plugin_directory / relative
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
    except ActionableError:
        raise
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile, zipfile.LargeZipFile) as error:
        raise ActionableError("Could not extract the OHD plugins archive.") from error

    if not plugin_directory.is_dir() or plugin_directory.is_symlink():
        raise ActionableError("The OHD plugins archive did not create the expected folder.")


def _install_ohd_link(region_home: Path) -> None:
    plugin_directory = region_home / PLUGINS_DIR
    if not plugin_directory.is_dir() or plugin_directory.is_symlink():
        raise ActionableError("The extracted OHD plugins folder is missing or invalid.")
    models_directory = region_home / "Models"
    if os.path.lexists(models_directory) and (
        not models_directory.is_dir() or models_directory.is_symlink()
    ):
        raise ActionableError("The RegionHome Models path is not a directory.")
    models_directory.mkdir(exist_ok=True)
    link = region_home / OHD_MODEL_LINK
    _remove_path(link)
    link.symlink_to("../ohdPlugins")
    if not link.is_symlink() or os.readlink(link) != "../ohdPlugins":
        raise ActionableError("Could not create the Models/ohd plugins link.")


def _launch_argv(fews_root: Path, configuration: Path) -> list[str]:
    return [
        str(fews_root / "linux/jre/bin/java"),
        f"-Dregion.home={configuration}", "-Xmx100m", f"-splash:{fews_root}/fews-splash.jpg",
        f"-Djava.library.path={fews_root}/linux", f"-XX:ErrorFile={configuration}/jvm-error.txt",
        "-XX:-UsePerfData", "-cp", f"{fews_root}/*", "Delft.FEWS",
    ]


def _script_text(result: SetupResult) -> str:
    return (
        "#!/bin/bash\n"
        f"cd -- {shlex.quote(str(result.destination))} || exit 1\n"
        f"exec {shlex.join(_launch_argv(result.fews_root, result.destination))}\n"
    )


def _desktop_value(path: Path) -> str:
    return str(path).replace("\\", "\\\\").replace(" ", "\\s")


def _desktop_text(result: SetupResult) -> str:
    # Keep user paths out of Exec field-code parsing; the desktop supplies the working directory.
    icon = result.fews_root / "linux/fews_large.png"
    return (
        f"[Desktop Entry]\nName=FEWS.{result.rfc}\nType=Application\nExec=/bin/bash ./{LAUNCH_SCRIPT}\n"
        f"Path={_desktop_value(result.destination)}\nTerminal=false\n"
        + (f"Icon={_desktop_value(icon)}\n" if icon.is_file() else "")
    )


def _validate_launcher(result: SetupResult, directory: Path) -> None:
    if not os.access("/bin/bash", os.X_OK):
        raise ActionableError("The Bash executable required by the FEWS shortcut is unavailable.")
    java = Path(_launch_argv(result.fews_root, result.destination)[0])
    if not java.is_file() or not os.access(java, os.X_OK):
        raise ActionableError("The bundled FEWS launcher is missing or not executable.")
    for required in ("fews-splash.jpg", "Delft_FEWS.jar"):
        if not (result.fews_root / required).is_file():
            raise ActionableError(f"{required} is missing from the bundled FEWS runtime.")
    script = directory / LAUNCH_SCRIPT
    if (
        not script.is_file() or script.is_symlink() or not os.access(script, os.X_OK)
        or script.read_text(encoding="utf-8") != _script_text(result)
    ):
        raise ActionableError("The FEWS launch script is missing or invalid.")


def _validate_desktop(result: SetupResult) -> None:
    shortcut = result.shortcut
    if (
        shortcut.is_symlink() or not shortcut.is_file() or not os.access(shortcut, os.X_OK)
        or shortcut.read_bytes() != _desktop_text(result).encode()
    ):
        raise ActionableError(
            "The FEWS shortcut is invalid or points elsewhere. Move the existing desktop shortcut and retry."
        )


def _install_desktop(result: SetupResult) -> str:
    shortcut = result.shortcut
    shortcut.parent.mkdir(exist_ok=True)
    if os.path.lexists(shortcut):
        _validate_desktop(result)
        return "reused"
    with tempfile.TemporaryDirectory(prefix=".fews-shortcut-", dir=shortcut.parent) as temp:
        candidate = Path(temp) / shortcut.name
        candidate.write_text(_desktop_text(result), encoding="utf-8")
        candidate.chmod(0o755)
        try:
            os.link(candidate, shortcut)
        except FileExistsError:
            _validate_desktop(result)
            return "reused"
        try:
            _validate_desktop(result)
        except Exception:
            if shortcut.exists() and not shortcut.is_symlink() and candidate.samefile(shortcut):
                shortcut.unlink()
            raise
    return "created"


_PHASE_ERRORS = {
    Phase.SELECTION: "Select a supported RFC and try again.",
    Phase.DESTINATION: "Cannot use the destination. Check the path, permissions, and free storage.",
    Phase.LISTING: "Could not list configuration files. Check AWS access and try again.",
    Phase.DIRECTORIES: "Could not prepare the configuration folders. Check permissions and free storage.",
    Phase.DOWNLOAD: "A required download failed. Check AWS access and free storage, then retry.",
    Phase.VERIFY: "Could not verify the downloaded configuration files.",
    Phase.SHORTCUT: "Could not create or verify the FEWS shortcut. Check the Desktop and FEWS installation.",
    Phase.COMPLETE: "Could not finish configuration setup.",
}


def install_fews_standalone(
    download_dir: str,
    rfc: str,
    *,
    configured_dir: str = "",
    report: Callable[[Progress], None] | None = None,
    source: ObjectSource | None = None,
    fews_root: Path = FEWS_INSTALL_DIR,
    desktop: Path | None = None,
) -> SetupResult:
    """Provision one RFC. Only return a launchable result after validation."""
    phase = Phase.SELECTION
    if not _provision_lock.acquire(blocking=False):
        raise SetupError(phase, "A provisioning operation is already running. Wait for it to finish and retry.")

    def advance(value: Phase) -> None:
        nonlocal phase
        phase = value
        logger.info("Provisioning %s: %s", rfc if rfc in RFC_IDS else "(invalid RFC)", phase.name)
        if report is not None:
            report(Progress(phase))

    try:
        advance(Phase.SELECTION)
        if rfc not in RFC_IDS:
            raise ActionableError(_PHASE_ERRORS[phase])

        advance(Phase.DESTINATION)
        base = resolve_destination(download_dir, configured_dir)
        validate_destination(base)
        final = base / rfc
        collision = "This RFC already exists here. Choose another base directory or move the existing configuration."
        if os.path.lexists(final):
            raise ActionableError(collision)

        advance(Phase.LISTING)
        source = source if source is not None else AwsCliSource()
        prefix = f"HEFS_FEWS/{rfc}/"
        files = _object_files(source.list_objects(prefix), prefix)
        plugin_object = _required_s3_object(source, PLUGIN_ARCHIVE_KEY)
        patch_object = _required_s3_object(source, PATCH_JAR_KEY)
        objects = [*files.values(), plugin_object, patch_object]
        phase = Phase.DESTINATION
        known_bytes = sum(obj.size or 0 for obj in objects)
        incomplete = any(obj.size is None for obj in objects)
        storage = Storage(
            base, destination_free_space(base),
            known_bytes + max(MIN_STORAGE_MARGIN, (known_bytes + 19) // 20), incomplete,
        )
        # The estimate needs the listing; this update does not advance the displayed phase.
        if report is not None:
            report(Progress(Phase.LISTING, storage=storage))
        logger.info(
            "Storage for %s: required estimate=%d, available=%d, incomplete=%s",
            rfc, storage.required, storage.available, incomplete,
        )
        if storage.required > storage.available:
            raise ActionableError("Insufficient free storage for this configuration. Choose another destination.")

        advance(Phase.DIRECTORIES)
        warnings = (
            ("S3 size metadata was incomplete; available space and file sizes could not be fully verified.",)
            if incomplete else ()
        )
        result = SetupResult(
            rfc, final, len(objects), (desktop or Path.home() / "Desktop") / f"{rfc}.desktop",
            fews_root.resolve(), warnings,
        )
        with tempfile.TemporaryDirectory(prefix=f".hefs-{rfc}-", dir=base) as temp:
            work = Path(temp)
            staged = work / "region"
            staged.mkdir()
            downloads = work / "downloads"
            downloads.mkdir()
            plugin_archive = downloads / "ohdPlugins.part"
            jobs = [
                DownloadJob(plugin_object, plugin_archive, None, "OHD plugins archive"),
            ]
            patch_path = staged / PATCH_JAR_NAME
            jobs.append(DownloadJob(
                patch_object, downloads / f"{len(jobs)}.part", patch_path,
                "FEWS patch JAR",
            ))
            patch_path.parent.mkdir(parents=True, exist_ok=True)

            advance(Phase.DOWNLOAD)
            completed = 0
            progress_lock = threading.Lock()

            def downloaded(filename: str) -> None:
                nonlocal completed
                with progress_lock:
                    completed += 1
                    number = completed
                logger.info("Downloaded file %d of %d for %s", number, len(objects), rfc)
                if report is not None:
                    report(Progress(phase, number, len(objects), filename))

            with futures.ThreadPoolExecutor(max_workers=min(DOWNLOAD_WORKERS, len(jobs) + 1)) as pool:
                recursive = pool.submit(source.download_directory, prefix, staged, downloaded)
                pending = {recursive: None}
                pending.update({pool.submit(source.download, job.obj.key, job.temporary_path): job for job in jobs})
                for future in futures.as_completed(pending):
                    job = pending[future]
                    try:
                        future.result()
                    except Exception as error:
                        for item in pending:
                            item.cancel()
                        if job is None:
                            raise ActionableError(
                                "Could not download the RFC configuration tree. Check AWS access and try again."
                            ) from error
                        raise ActionableError(
                            f"Download failed for {job.name}. "
                            "Check AWS access and free storage, then retry."
                        ) from error
                    if job is None:
                        continue
                    if not job.temporary_path.is_file():
                        for item in pending:
                            item.cancel()
                        raise ActionableError(
                            f"Download did not produce {job.name.lower()}."
                        )
                    if job.destination is not None:
                        job.temporary_path.replace(job.destination)
                    downloaded(job.name)

            advance(Phase.VERIFY)
            verification_files = dict(files)
            verification_files[Path(PATCH_JAR_NAME)] = patch_object
            _verify_files(staged, verification_files)
            _verify_file(plugin_archive, plugin_object)
            _extract_plugin_archive(plugin_archive, staged, base)
            _install_ohd_link(staged)

            advance(Phase.SHORTCUT)
            script = staged / LAUNCH_SCRIPT
            script.write_text(_script_text(result), encoding="utf-8")
            script.chmod(0o755)
            _validate_launcher(result, staged)
            try:
                final.mkdir(mode=0o700)
            except FileExistsError as error:
                raise ActionableError(collision) from error
            try:
                # Publish all verified files at once, replacing only our empty reservation.
                staged.rename(final)
            except OSError:
                final.rmdir()
                raise
            try:
                _validate_launcher(result, final)
                outcome = _install_desktop(result)
            except Exception:
                final.rename(staged)
                raise
            logger.info("FEWS shortcut %s for %s", outcome, rfc)

        advance(Phase.COMPLETE)
        logger.info("Setup ready for %s with %d files and %d warnings", rfc, len(files), len(warnings))
        return result
    except Exception as error:
        log_failure(f"Provisioning failed in {phase.name}", error)
        detail = str(error) if isinstance(error, ActionableError) else _PHASE_ERRORS[phase]
        raise SetupError(phase, detail) from error
    finally:
        _provision_lock.release()


_NO_DESKTOP = (
    "Open Desktop in JupyterLab and try again. If multiple desktops are running, "
    "use the FEWS shortcut in the intended desktop."
)


def _launch_environment(result: SetupResult) -> dict[str, str]:
    _validate_launcher(result, result.destination)
    _validate_desktop(result)
    env = dict(os.environ)
    if not env.get("DISPLAY"):
        vncserver = shutil.which("vncserver")
        if not vncserver:
            raise ActionableError(_NO_DESKTOP)
        try:
            # TurboVNC lists the running sessions in the current user's VNC directory.
            listing = subprocess.run(
                [vncserver, "-list"], check=True, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, timeout=5,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise ActionableError(_NO_DESKTOP) from error
        displays = re.findall(r"^(:[0-9]+)[ \t]+[0-9]+", listing.stdout, flags=re.MULTILINE)
        if len(displays) != 1:
            raise ActionableError(_NO_DESKTOP)
        env["DISPLAY"] = displays[0]
    return env


async def launch_fews(result: SetupResult, on_start: Callable[[], None] | None = None) -> None:
    """Run the validated launcher and report failures without claiming FEWS loaded."""
    try:
        env = await asyncio.to_thread(_launch_environment, result)
        process = await asyncio.create_subprocess_exec(
            str(result.destination / LAUNCH_SCRIPT), cwd=result.destination, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        logger.info("FEWS process started for %s; configuration load is not confirmed", result.rfc)
        if on_start is not None:
            on_start()
        status = await process.wait()
        if status:
            raise ActionableError(
                f"FEWS exited with code {status}. Check the remote desktop or try the shortcut there."
            )
        logger.info("FEWS process exited for %s", result.rfc)
    except (ActionableError, OSError, ValueError) as error:
        log_failure("FEWS launch failed", error)
        if isinstance(error, ActionableError):
            raise
        raise ActionableError(
            "Could not start FEWS. Check the remote desktop and the FEWS installation, then retry."
        ) from error