"""Utility functions for the RTI HEFS dashboard."""
import asyncio
import contextlib
import hashlib
import hmac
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
from dataclasses import dataclass, replace
from datetime import UTC, datetime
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
PLUGIN_ARCHIVE_KEY = "shared/ohd/ohdPlugins_25.1.zip"
PATCH_JAR_KEY = "shared/fews/fews-NA-202402-611181617-patch.jar"
PLUGIN_ARCHIVE_NAME = Path(PLUGIN_ARCHIVE_KEY).name
PATCH_JAR_NAME = Path(PATCH_JAR_KEY).name
PLUGINS_DIR = Path("ohdPlugins")
OHD_MODEL_LINK = Path("Models/ohd")
SHARED_CACHE_DIR = ".fews-shared"
PACKAGE_CHANNELS = ("staging", "releases")
LEGACY_CHANNEL = "legacy"
LEGACY_REMOVAL = "February 2027"
CHANNELS = (*PACKAGE_CHANNELS, LEGACY_CHANNEL)
CONFIG_ARCHIVE = "config.zip"
MANIFEST_NAME = "manifest.json"
MAX_MANIFEST_BYTES = 1024**2
REQUIRED_ENTRIES = ("Config/", "Import/", "Models/", "clientConfig.xml", "sa_global.properties")
_PACKAGE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}")
_SAFE_LABEL = re.compile(r"[A-Za-z0-9_.:+-]{1,64}")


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
    extraction_checked_later: bool = False

    def describe(self) -> str:
        estimate = "at least " if self.incomplete or self.extraction_checked_later else ""
        later = (
            "\nExtracted size: checked against free space after the download"
            if self.extraction_checked_later else ""
        )
        return (
            f"Destination: {self.destination}\n"
            f"Estimated required: {estimate}{human_size(self.required)} (includes working margin)\n"
            f"Available: {human_size(self.available)}{later}"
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
    source_label: str = ""
    notes: tuple[str, ...] = ()


class SetupError(Exception):
    def __init__(self, phase: Phase, detail: str, *, needs_confirmation: bool = False):
        self.phase = phase
        self.needs_confirmation = needs_confirmation
        super().__init__(detail)


class ActionableError(Exception):
    """An internally authored message safe to show in the dashboard."""


class ExistingConfigurationError(ActionableError):
    """The RFC folder exists and may only be replaced after explicit confirmation."""


@dataclass(frozen=True)
class S3Object:
    key: str
    size: int | None
    etag: str | None = None


@dataclass(frozen=True)
class PackageManifest:
    rfc: str
    channel: str
    package_id: str
    sha256: str
    status: str
    created_at: str
    required_entries: tuple[str, ...]
    warnings: tuple[str, ...]

    def describe(self) -> str:
        return "\n".join((
            f"Package: {self.channel}/{self.package_id}",
            f"Manifest status: {self.status}",
            f"Created: {self.created_at}",
            f"SHA-256: {self.sha256}",
            *self.warnings,
        ))


@dataclass(frozen=True)
class DownloadJob:
    obj: S3Object
    temporary_path: Path
    destination: Path | None
    name: str


class ObjectSource(Protocol):
    def list_objects(self, prefix: str) -> list[S3Object]: ...

    def read(self, key: str) -> bytes: ...

    def download(self, key: str, target: Path) -> None: ...

    def download_directory(
        self, prefix: str, target: Path, on_file: Callable[[str], None] | None = None,
    ) -> None: ...


class AwsCliSource:
    """Read-only access with the same AWS CLI credentials and bucket as the recursive copy."""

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
            etag = item.get("ETag")
            objects.append(S3Object(
                item["Key"], size if type(size) is int and size >= 0 else None,
                etag if isinstance(etag, str) else None,
            ))
        return objects

    def read(self, key: str) -> bytes:
        process = subprocess.run(
            ["aws", "s3", "cp", f"s3://{BUCKET_NAME}/{key}", "-", "--only-show-errors"],
            env={**os.environ, "AWS_PAGER": ""},
            check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        return process.stdout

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


def check_selection(rfc: str, channel: str, package_id: str | None = None) -> None:
    if rfc not in RFC_IDS:
        raise ActionableError("Select a supported RFC and try again.")
    if channel not in CHANNELS:
        raise ActionableError("Select staging, releases, or the legacy source.")
    if channel in PACKAGE_CHANNELS and package_id is not None and not _PACKAGE_ID.fullmatch(package_id):
        raise ActionableError("Select an available configuration package.")


def package_prefix(rfc: str, channel: str, package_id: str = "") -> str:
    """S3 keys for versioned packages use the lowercase RFC identifier."""
    return f"configs/{rfc.lower()}/{channel}/" + (f"{package_id}/" if package_id else "")


def _natural_key(value: str) -> list[tuple[int, int | str]]:
    return [(0, int(part)) if part.isdigit() else (1, part) for part in re.split(r"(\d+)", value)]


def list_packages(rfc: str, channel: str, source: ObjectSource | None = None) -> list[str]:
    """Return complete package ids (config.zip and manifest.json), newest-looking first."""
    check_selection(rfc, channel)
    if channel == LEGACY_CHANNEL:
        return []
    source = source if source is not None else AwsCliSource()
    prefix = package_prefix(rfc, channel)
    found: dict[str, set[str]] = {}
    for obj in source.list_objects(prefix):
        if not obj.key.startswith(prefix):
            continue
        parts = obj.key[len(prefix):].split("/")
        if len(parts) == 2 and _PACKAGE_ID.fullmatch(parts[0]):
            found.setdefault(parts[0], set()).add(parts[1])
    packages = [name for name, files in found.items() if {CONFIG_ARCHIVE, MANIFEST_NAME} <= files]
    if len(packages) != len(found):
        logger.warning("Ignored %d incomplete %s package(s) for %s", len(found) - len(packages), channel, rfc)
    return sorted(packages, key=_natural_key, reverse=True)


def parse_manifest(data: bytes, rfc: str, channel: str, package_id: str) -> PackageManifest:
    try:
        manifest = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise ActionableError("The package manifest is not valid JSON.") from error
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise ActionableError("The package manifest uses an unsupported schema version.")
    if not isinstance(manifest.get("rfc"), str) or manifest["rfc"].lower() != rfc.lower():
        raise ActionableError("The package manifest is for a different RFC.")
    if channel == "staging" and manifest.get("candidate_id") != package_id:
        raise ActionableError("The package manifest does not match the selected staging candidate.")
    artifact = manifest.get("artifact")
    sha256 = artifact.get("sha256") if isinstance(artifact, dict) else None
    if (
        not isinstance(artifact, dict) or artifact.get("filename") != CONFIG_ARCHIVE
        or not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", sha256)
    ):
        raise ActionableError("The package manifest has no valid config.zip SHA-256 checksum.")
    package = manifest.get("package")
    listed = package.get("required_entries", []) if isinstance(package, dict) else None
    if (
        not isinstance(package, dict) or package.get("format", "zip") != "zip"
        or not isinstance(listed, list)
        or not all(isinstance(entry, str) and re.fullmatch(r"[A-Za-z0-9_.-]+/?", entry)
                   and entry.rstrip("/") not in (".", "..") for entry in listed)
    ):
        raise ActionableError("The package manifest has an invalid package description.")
    required = tuple(dict.fromkeys((*REQUIRED_ENTRIES, *listed)))

    def label(value: object) -> str:
        return value if isinstance(value, str) and _SAFE_LABEL.fullmatch(value) else "unknown"

    build = manifest.get("build")
    validation = manifest.get("validation")
    warnings = []
    if not isinstance(validation, dict) or not validation:
        warnings.append("The package manifest has no validation results.")
    else:
        pending = [label(key) for key, value in validation.items() if value is not True]
        if pending:
            warnings.append("Package validation not yet passed: " + ", ".join(pending) + ".")
    return PackageManifest(
        rfc, channel, package_id, sha256.lower(), label(manifest.get("status")),
        label(build.get("created_at")) if isinstance(build, dict) else "unknown",
        required, tuple(warnings),
    )


def inspect_package(
    rfc: str, channel: str, package_id: str, source: ObjectSource | None = None,
) -> tuple[PackageManifest, S3Object]:
    """Confirm both package objects exist and read the manifest without downloading config.zip."""
    check_selection(rfc, channel, package_id)
    if channel not in PACKAGE_CHANNELS:
        raise ActionableError("The legacy source has no package manifest.")
    source = source if source is not None else AwsCliSource()
    prefix = package_prefix(rfc, channel, package_id)
    objects = {obj.key: obj for obj in source.list_objects(prefix)}
    manifest_object = objects.get(prefix + MANIFEST_NAME)
    archive = objects.get(prefix + CONFIG_ARCHIVE)
    if manifest_object is None:
        raise ActionableError("The selected package has no manifest.json.")
    if archive is None:
        raise ActionableError("The selected package has no config.zip.")
    if manifest_object.size is not None and manifest_object.size > MAX_MANIFEST_BYTES:
        raise ActionableError("The package manifest is unexpectedly large.")
    try:
        data = source.read(manifest_object.key)
    except Exception as error:
        raise ActionableError("Could not read the package manifest. Check AWS access and try again.") from error
    if len(data) > MAX_MANIFEST_BYTES:
        raise ActionableError("The package manifest is unexpectedly large.")
    return parse_manifest(data, rfc, channel, package_id), archive


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024**2):
            digest.update(chunk)
    return digest.hexdigest()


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


def _archive_members(
    archive: zipfile.ZipFile, label: str, root: str | None = None,
) -> list[tuple[zipfile.ZipInfo, Path]]:
    """Validate every entry before anything is written (no traversal, links, or duplicates)."""
    members: list[tuple[zipfile.ZipInfo, Path]] = []
    seen: set[Path] = set()
    for member in archive.infolist():
        invalid = ActionableError(f"The {label} contains an invalid path.")
        if "\\" in member.filename or member.filename.startswith("/") or "\0" in member.filename:
            raise invalid
        raw_parts = member.filename.split("/")
        if member.is_dir() and raw_parts[-1] == "":
            raw_parts.pop()
        if not raw_parts or any(part in ("", ".", "..") for part in raw_parts):
            raise invalid
        if root is not None and raw_parts[0] != root:
            raise invalid
        mode = (member.external_attr >> 16) & 0xFFFF
        if stat.S_IFMT(mode) and not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            raise ActionableError(f"The {label} must contain only regular files and folders.")
        relative_parts = raw_parts[1:] if root is not None else raw_parts
        if not relative_parts:
            if not member.is_dir():
                raise ActionableError(f"The {label} has an invalid root entry.")
            continue
        relative = Path(*relative_parts)
        if relative in seen:
            raise ActionableError(f"The {label} contains duplicate paths.")
        seen.add(relative)
        members.append((member, relative))
    files = {relative for member, relative in members if not member.is_dir()}
    if not files:
        raise ActionableError(f"The {label} contains no files.")
    if any(parent in files for relative in seen for parent in relative.parents):
        raise ActionableError(f"The {label} has a file where a folder is needed.")
    return members


def _extract_members(
    archive_path: Path, members: list[tuple[zipfile.ZipInfo, Path]], target: Path, base: Path, label: str,
) -> None:
    expanded_size = sum(member.file_size for member, _ in members if not member.is_dir())
    required = expanded_size + max(MIN_STORAGE_MARGIN, (expanded_size + 19) // 20)
    if required > destination_free_space(base):
        raise ActionableError(
            f"Insufficient free storage to extract the {label} ({human_size(required)} needed). "
            "Choose another destination."
        )
    with zipfile.ZipFile(archive_path) as archive:
        for member, relative in members:
            path = target / relative
            if member.is_dir():
                path.mkdir(parents=True, exist_ok=True)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as source, path.open("xb") as output:
                shutil.copyfileobj(source, output)
            if member.create_system == 3 and (member.external_attr >> 16) & 0o111:
                path.chmod(0o755)  # Keep executables (for example OHD model binaries) runnable.


def _extract_plugin_archive(archive_path: Path, region_home: Path, base: Path) -> None:
    plugin_directory = region_home / PLUGINS_DIR
    try:
        with zipfile.ZipFile(archive_path) as archive:
            members = _archive_members(archive, "OHD plugins archive", PLUGINS_DIR.name)
        _remove_path(plugin_directory)
        _extract_members(archive_path, members, plugin_directory, base, "OHD plugins")
    except ActionableError:
        raise
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile, zipfile.LargeZipFile) as error:
        raise ActionableError("Could not extract the OHD plugins archive.") from error

    if not plugin_directory.is_dir() or plugin_directory.is_symlink():
        raise ActionableError("The OHD plugins archive did not create the expected folder.")


def _is_managed(relative: Path) -> bool:
    """Paths provided by shared resources instead of RFC configuration content."""
    return (
        relative == Path(PATCH_JAR_NAME) or relative == PLUGINS_DIR or PLUGINS_DIR in relative.parents
        or relative == OHD_MODEL_LINK or OHD_MODEL_LINK in relative.parents
    )


def _check_required_entries(region_home: Path, required: tuple[str, ...]) -> None:
    missing = []
    for entry in required:
        path = region_home / entry.rstrip("/")
        valid = path.is_dir() if entry.endswith("/") else path.is_file()
        if path.is_symlink() or not valid:
            missing.append(entry)
    if missing:
        raise ActionableError("The configuration is missing required entries: " + ", ".join(missing) + ".")


def _extract_config_archive(
    archive_path: Path, region_home: Path, base: Path, required: tuple[str, ...],
) -> int:
    """Extract config.zip directly into RegionHome; return the number of files written."""
    label = "configuration package"
    try:
        with zipfile.ZipFile(archive_path) as archive:
            members = _archive_members(archive, label)
        if any(relative == Path(LAUNCH_SCRIPT) for _, relative in members):
            raise ActionableError("The configuration package contains conflicting file paths.")
        skipped = [item for item in members if _is_managed(item[1])]
        if skipped:
            logger.info("Skipped %d managed OHD/patch entries from %s", len(skipped), label)
        members = [item for item in members if not _is_managed(item[1])]
        _extract_members(archive_path, members, region_home, base, label)
    except ActionableError:
        raise
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile, zipfile.LargeZipFile) as error:
        raise ActionableError("Could not open or extract config.zip. It may be corrupt; retry.") from error
    _check_required_entries(region_home, required)
    return sum(1 for member, _ in members if not member.is_dir())


@dataclass(frozen=True)
class SharedResource:
    name: str
    obj: S3Object
    entry: Path
    content: Path  # Relative to the cache entry.


def _shared_resources(base: Path, plugin: S3Object, patch: S3Object) -> list[SharedResource]:
    def entry(obj: S3Object) -> Path:
        identity = json.dumps([obj.key, obj.size, obj.etag]).encode()
        name = f"{Path(obj.key).stem}-{hashlib.sha256(identity).hexdigest()[:12]}"
        return base / SHARED_CACHE_DIR / PurePosixPath(obj.key).parent.name / name

    return [
        SharedResource("OHD plugins archive", plugin, entry(plugin), PLUGINS_DIR),
        SharedResource("FEWS patch JAR", patch, entry(patch), Path(PATCH_JAR_NAME)),
    ]


def _cache_stamp(resource: SharedResource, files: dict[str, int]) -> dict:
    obj = resource.obj
    return {"key": obj.key, "size": obj.size, "etag": obj.etag, "files": files}


def _cached(resource: SharedResource) -> bool:
    """Reuse a published cache entry only if its stamp and files still match."""
    entry = resource.entry
    if not os.path.lexists(entry):
        return False
    damaged = ActionableError(
        f"The shared resource cache at {entry} is incomplete. Move it aside and retry."
    )
    try:
        if entry.is_symlink() or not entry.is_dir():
            raise damaged
        stamp = json.loads((entry / "source.json").read_text(encoding="utf-8"))
        if {key: stamp.get(key) for key in ("key", "size", "etag")} != {
            key: value for key, value in _cache_stamp(resource, {}).items() if key != "files"
        } or not stamp.get("files"):
            raise damaged
        for relative, size in stamp["files"].items():
            info = (entry / relative).lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                raise damaged
    except (OSError, ValueError, AttributeError, TypeError) as error:
        raise damaged from error
    return True


def _publish_shared(resource: SharedResource, download: Path, base: Path) -> None:
    """Build the cache entry beside its final name, then publish it with one rename."""
    resource.entry.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=".tmp-", dir=resource.entry.parent))
    try:
        if resource.content == PLUGINS_DIR:
            _extract_plugin_archive(download, work, base)
        else:
            _verify_file(download, resource.obj, resource.name)
            download.replace(work / resource.content)
        files = {
            path.relative_to(work).as_posix(): path.stat().st_size
            for path in work.rglob("*") if path.is_file() and not path.is_symlink()
        }
        (work / "source.json").write_text(json.dumps(_cache_stamp(resource, files), indent=2), encoding="utf-8")
        try:
            work.rename(resource.entry)
        except OSError:
            if not _cached(resource):  # Another dashboard process may have published it first.
                raise
    finally:
        if work.exists():
            shutil.rmtree(work)


def _link_shared(region_home: Path, resources: list[SharedResource]) -> None:
    for resource in resources:
        link = region_home / resource.content
        if os.path.lexists(link):
            raise ActionableError("The configuration contains conflicting file paths.")
        link.symlink_to(resource.entry / resource.content)
    if not (region_home / PLUGINS_DIR).is_dir() or not (region_home / PATCH_JAR_NAME).is_file():
        raise ActionableError("The shared OHD plugins or FEWS patch JAR could not be linked.")


def _backup_path(final: Path) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    candidate = final.with_name(f"{final.name}.backup-{stamp}")
    number = 1
    while os.path.lexists(candidate):
        candidate = final.with_name(f"{final.name}.backup-{stamp}-{number}")
        number += 1
    return candidate


def _install_ohd_link(region_home: Path) -> None:
    plugin_directory = region_home / PLUGINS_DIR
    if not plugin_directory.is_dir():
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
    channel: str = LEGACY_CHANNEL,
    package_id: str = "",
    replace_existing: bool = False,
    configured_dir: str = "",
    report: Callable[[Progress], None] | None = None,
    source: ObjectSource | None = None,
    fews_root: Path = FEWS_INSTALL_DIR,
    desktop: Path | None = None,
) -> SetupResult:
    """Provision one RFC. Only return a launchable result after validation.

    ``channel`` is ``staging`` or ``releases`` for versioned config.zip packages, or the
    deprecated ``legacy`` per-file ``HEFS_FEWS/<RFC>/`` copy.
    """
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
        check_selection(rfc, channel, package_id)
        is_package = channel in PACKAGE_CHANNELS
        if is_package:
            source_label = f"{channel}/{package_id}"
        else:
            source_label = f"legacy HEFS_FEWS/{rfc}/ (deprecated; removal planned {LEGACY_REMOVAL})"
            logger.warning("Legacy HEFS_FEWS source selected; removal planned %s", LEGACY_REMOVAL)

        advance(Phase.DESTINATION)
        base = resolve_destination(download_dir, configured_dir)
        validate_destination(base)
        final = base / rfc
        collision = ExistingConfigurationError(
            f"{rfc} already exists in this base directory. Confirm replacement to move it to a "
            "timestamped backup, or choose another base directory."
        )
        if os.path.lexists(final) and not replace_existing:
            raise collision

        advance(Phase.LISTING)
        source = source if source is not None else AwsCliSource()
        manifest: PackageManifest | None = None
        files: dict[Path, S3Object] = {}
        prefix = f"HEFS_FEWS/{rfc}/"
        if is_package:
            manifest, archive_object = inspect_package(rfc, channel, package_id, source)
            transfers = [archive_object]
        else:
            files = _object_files(source.list_objects(prefix), prefix)
            transfers = list(files.values())
        plugin_object = _required_s3_object(source, PLUGIN_ARCHIVE_KEY)
        patch_object = _required_s3_object(source, PATCH_JAR_KEY)
        shared = _shared_resources(base, plugin_object, patch_object)
        missing = [resource for resource in shared if not _cached(resource)]
        objects = [*transfers, *(resource.obj for resource in missing)]
        phase = Phase.DESTINATION
        known_bytes = sum(obj.size or 0 for obj in objects)
        incomplete = any(obj.size is None for obj in (*transfers, plugin_object, patch_object))
        storage = Storage(
            base, destination_free_space(base),
            known_bytes + max(MIN_STORAGE_MARGIN, (known_bytes + 19) // 20), incomplete, is_package,
        )
        # The estimate needs the listing; this update does not advance the displayed phase.
        if report is not None:
            report(Progress(Phase.LISTING, storage=storage))
        logger.info(
            "Storage for %s: required estimate=%d, available=%d, incomplete=%s, shared cached=%d/%d",
            rfc, storage.required, storage.available, incomplete, len(shared) - len(missing), len(shared),
        )
        if storage.required > storage.available:
            raise ActionableError("Insufficient free storage for this configuration. Choose another destination.")

        advance(Phase.DIRECTORIES)
        warnings = (
            *(manifest.warnings if manifest else ()),
            *(("S3 size metadata was incomplete; available space and file sizes could not be fully verified.",)
              if incomplete else ()),
        )
        shortcut = (desktop or Path.home() / "Desktop") / f"{rfc}.desktop"
        with tempfile.TemporaryDirectory(prefix=f".hefs-{rfc}-", dir=base) as temp:
            work = Path(temp)
            staged = work / "region"
            staged.mkdir()
            downloads = work / "downloads"
            downloads.mkdir()
            jobs = []
            archive_path = downloads / f"{CONFIG_ARCHIVE}.part"
            if is_package:
                jobs.append(DownloadJob(transfers[0], archive_path, None, CONFIG_ARCHIVE))
            shared_paths: dict[Path, Path] = {}
            for resource in missing:
                shared_paths[resource.entry] = downloads / f"shared-{len(jobs)}.part"
                jobs.append(DownloadJob(resource.obj, shared_paths[resource.entry], None, resource.name))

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
                pending: dict[futures.Future, DownloadJob | None] = {}
                if not is_package:
                    pending[pool.submit(source.download_directory, prefix, staged, downloaded)] = None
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
                        raise ActionableError(f"Download did not produce {job.name}.")
                    downloaded(job.name)

            advance(Phase.VERIFY)
            if manifest is not None:
                _verify_file(archive_path, transfers[0], CONFIG_ARCHIVE)
                if not hmac.compare_digest(_sha256(archive_path), manifest.sha256):
                    raise ActionableError(
                        "config.zip does not match the manifest SHA-256 checksum. "
                        "The download may be corrupt; retry."
                    )
                logger.info("Verified config.zip SHA-256 for %s %s", rfc, source_label)
                file_count = _extract_config_archive(archive_path, staged, base, manifest.required_entries)
                archive_path.unlink()
            else:
                _verify_files(staged, files)
                file_count = len(files)
            for resource in missing:
                _publish_shared(resource, shared_paths[resource.entry], base)
                logger.info("Cached shared resource %s", resource.name)
            if not all(_cached(resource) for resource in shared):
                raise ActionableError("The shared resource cache could not be verified.")
            _link_shared(staged, shared)
            _install_ohd_link(staged)
            notes = tuple(
                f"{resource.name}: {'downloaded to' if resource in missing else 'reused from'} {resource.entry}"
                for resource in shared
            )
            result = SetupResult(
                rfc, final, file_count + len(shared), shortcut, fews_root.resolve(), warnings,
                source_label, notes,
            )

            advance(Phase.SHORTCUT)
            script = staged / LAUNCH_SCRIPT
            script.write_text(_script_text(result), encoding="utf-8")
            script.chmod(0o755)
            _validate_launcher(result, staged)
            backup: Path | None = None
            if os.path.lexists(final):
                if not replace_existing:
                    raise collision
                backup = _backup_path(final)
                final.rename(backup)
                logger.info("Moved existing %s configuration to %s", rfc, backup.name)

            def restore_backup() -> None:
                if backup is not None and not os.path.lexists(final):
                    backup.rename(final)
                    logger.info("Restored previous %s configuration", rfc)

            try:
                final.mkdir(mode=0o700)
            except FileExistsError as error:
                restore_backup()
                raise collision from error
            try:
                # Publish all verified files at once, replacing only our empty reservation.
                staged.rename(final)
            except OSError:
                final.rmdir()
                restore_backup()
                raise
            try:
                _validate_launcher(result, final)
                outcome = _install_desktop(result)
            except Exception:
                final.rename(staged)
                restore_backup()
                raise
            logger.info("FEWS shortcut %s for %s", outcome, rfc)
            if backup is not None:
                result = replace(result, notes=(*notes, f"Previous configuration moved to {backup}"))

        advance(Phase.COMPLETE)
        logger.info("Setup ready for %s with %d files and %d warnings", rfc, result.file_count, len(warnings))
        return result
    except Exception as error:
        log_failure(f"Provisioning failed in {phase.name}", error)
        detail = str(error) if isinstance(error, ActionableError) else _PHASE_ERRORS[phase]
        raise SetupError(
            phase, detail, needs_confirmation=isinstance(error, ExistingConfigurationError),
        ) from error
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