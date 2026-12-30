"""Minimal authenticated AWS CLI access with conditional S3 writes."""

import json
import os
import subprocess
import tempfile
from pathlib import Path

from hefs_fews_hub.dashboard_funcs import BUCKET_NAME

_SINGLE_PUT_LIMIT = 5 * 1024**3
_MULTIPART_PART_SIZE = 64 * 1024**2


class AdminError(Exception):
    """An operation cannot safely proceed."""


class Conflict(AdminError):
    """An S3 conditional write lost a race or found an existing object."""


class AwsStore:
    def __init__(self, bucket=BUCKET_NAME):
        self.bucket = bucket

    def _run(self, *args, missing_ok=False):
        result = subprocess.run(
            ["aws", *args, "--output", "json"],
            env={**os.environ, "AWS_PAGER": ""},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if result.returncode:
            error = result.stderr.strip()
            if missing_ok and any(code in error for code in ("NoSuchKey", "Not Found", "(404)")):
                return None
            if any(code in error for code in ("PreconditionFailed", "ConditionalRequestConflict", "(412)", "(409)")):
                raise Conflict("Conditional S3 write failed; the object changed or already exists.")
            raise AdminError(f"AWS CLI operation failed: {error}")
        try:
            return json.loads(result.stdout) if result.stdout.strip() else {}
        except ValueError as error:
            raise AdminError("AWS CLI returned invalid JSON.") from error

    def identity(self):
        identity = self._run("sts", "get-caller-identity")
        arn = identity.get("Arn")
        if not isinstance(arn, str) or not arn:
            raise AdminError("STS did not return a caller ARN.")
        return arn

    def list_keys(self, prefix):
        result = self._run("s3api", "list-objects-v2", "--bucket", self.bucket, "--prefix", prefix)
        return [item["Key"] for item in result.get("Contents", [])]

    def download(self, key, path, missing_ok=False):
        result = self._run(
            "s3api", "get-object", "--bucket", self.bucket, "--key", key, str(path),
            missing_ok=missing_ok,
        )
        if result is None:
            return None
        etag = result.get("ETag")
        if not isinstance(etag, str) or not etag:
            raise AdminError(f"S3 did not return an ETag for {key}.")
        return etag

    def read(self, key, missing_ok=False):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "object"
            etag = self.download(key, path, missing_ok=missing_ok)
            return None if etag is None else (path.read_bytes(), etag)

    def delete(self, key):
        self._run("s3api", "delete-object", "--bucket", self.bucket, "--key", key)

    def put(self, key, data, *, etag=None):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "object"
            path.write_bytes(data)
            self.upload(key, path, etag=etag)

    def upload(self, key, path, *, etag=None):
        condition = ["--if-match", etag] if etag is not None else ["--if-none-match", "*"]
        common = ["--bucket", self.bucket, "--key", key]
        # A single PutObject is limited to 5 GiB. Multipart completion is also conditional.
        size = path.stat().st_size
        if size <= _SINGLE_PUT_LIMIT:
            self._run("s3api", "put-object", *common, "--body", str(path), *condition)
            return
        upload = self._run("s3api", "create-multipart-upload", *common)
        upload_id = upload.get("UploadId")
        if not upload_id:
            raise AdminError("S3 did not return a multipart upload ID.")
        parts = []
        part_size = max(_MULTIPART_PART_SIZE, (size + 9999) // 10000)
        with tempfile.TemporaryDirectory() as directory, path.open("rb") as source:
            part_path = Path(directory) / "part"
            remaining = size
            while remaining:
                bytes_in_part = min(part_size, remaining)
                with part_path.open("wb") as target:
                    to_copy = bytes_in_part
                    while to_copy:
                        chunk = source.read(min(to_copy, 1024**2))
                        if not chunk:
                            raise AdminError("Source file changed during multipart upload.")
                        target.write(chunk)
                        to_copy -= len(chunk)
                remaining -= bytes_in_part
                number = len(parts) + 1
                part = self._run(
                    "s3api", "upload-part", *common, "--upload-id", upload_id,
                    "--part-number", str(number), "--body", str(part_path),
                )
                if not isinstance(part.get("ETag"), str):
                    raise AdminError("S3 did not return a multipart part ETag.")
                parts.append({"PartNumber": number, "ETag": part["ETag"]})
            manifest = Path(directory) / "parts.json"
            manifest.write_text(json.dumps({"Parts": parts}), encoding="utf-8")
            self._run(
                "s3api", "complete-multipart-upload", *common, "--upload-id", upload_id,
                "--multipart-upload", f"file://{manifest}", *condition,
            )
