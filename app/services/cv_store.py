"""Content-addressed PDF snapshot storage for manual application auditing."""

from __future__ import annotations

import hashlib
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from fastapi import UploadFile

MAX_CV_BYTES = 5 * 1024 * 1024  # 5 MB
PDF_MAGIC = b"%PDF-"
_CHUNK_SIZE = 64 * 1024


class InvalidCVError(Exception):
    """Raised when an uploaded file is empty or does not start with %PDF- magic bytes."""


class CVTooLargeError(Exception):
    """Raised when an uploaded CV exceeds the 5 MB limit."""


@dataclass(frozen=True, slots=True)
class StoredCV:
    """Result of streaming, hashing, and persisting an uploaded CV PDF."""

    sha256: str
    original_filename: str
    size_bytes: int
    storage_path: str


async def store_cv_pdf(upload_file: UploadFile, blob_dir: Path) -> StoredCV:
    """Validate %PDF- magic bytes and <= 5 MB cap, then store atomically by SHA-256."""
    blob_dir.mkdir(parents=True, exist_ok=True)
    safe_filename = Path(upload_file.filename or "cv.pdf").name
    hasher = hashlib.sha256()
    total_bytes = 0
    checked_magic = False

    fd, tmp_name = tempfile.mkstemp(prefix=".cv_upload_", suffix=".tmp", dir=blob_dir)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as tmp_fh:
            while True:
                chunk = await upload_file.read(_CHUNK_SIZE)
                if not chunk:
                    break
                if not checked_magic:
                    if not chunk.startswith(PDF_MAGIC):
                        raise InvalidCVError(
                            "Uploaded file is not a valid PDF (%PDF- header missing)"
                        )
                    checked_magic = True
                total_bytes += len(chunk)
                if total_bytes > MAX_CV_BYTES:
                    raise CVTooLargeError(f"Uploaded CV exceeds {MAX_CV_BYTES} byte limit")
                hasher.update(chunk)
                tmp_fh.write(chunk)

        if not checked_magic or total_bytes == 0:
            raise InvalidCVError("Uploaded file is empty")

        sha256 = hasher.hexdigest()
        target_path = blob_dir / f"{sha256}.pdf"
        if target_path.exists():
            tmp_path.unlink(missing_ok=True)
        else:
            os.replace(tmp_path, target_path)

        return StoredCV(
            sha256=sha256,
            original_filename=safe_filename,
            size_bytes=total_bytes,
            storage_path=str(target_path),
        )
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
