from __future__ import annotations

import gzip
import hashlib
import re
import tarfile
import time
import zlib
from pathlib import PurePosixPath
from typing import Any, BinaryIO, cast

BACKUP_ROOTS = {"/tmp", "/home/bee/Backups/bs22"}
BACKUP_LIMITS = {
    "max_archive_bytes": 512 * 1024**2,
    "max_decompressed_bytes": 2 * 1024**3,
    "max_members": 100_000,
    "timeout_seconds": 30,
}
CHUNK_SIZE = 64 * 1024
ZERO_BLOCK = bytes(tarfile.BLOCKSIZE)
PAX_FIELDS = {b"path", b"linkpath", b"size"}
PAX_RECORD_PREFIX = re.compile(rb"([1-9][0-9]{0,5}) ")
REGULAR_TYPES = (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.CONTTYPE)


class InspectionLimit(Exception):
    """A bound prevented full verification."""


class InvalidTar(Exception):
    """TAR framing or member policy failed."""


def validate_backup_config(settings: Any) -> None:
    if not isinstance(settings, dict) or type(settings.get("enabled")) is not bool:
        raise RuntimeError("backup_inspection must be a mapping with boolean enabled")
    if settings.keys() - {"enabled", "roots", *BACKUP_LIMITS}:
        raise RuntimeError("backup_inspection contains unsupported settings")
    roots = settings.get("roots", [])
    if (
        not isinstance(roots, list)
        or (settings["enabled"] and not roots)
        or any(not isinstance(root, str) or root not in BACKUP_ROOTS for root in roots)
        or len(set(roots)) != len(roots)
    ):
        raise RuntimeError("backup_inspection.roots must list distinct approved roots")
    for key, default in BACKUP_LIMITS.items():
        value = settings.get(key, default)
        if type(value) is not int or value < 1:
            raise RuntimeError(f"backup_inspection.{key} must be a positive integer")


def relative_archive_path(name: str) -> str:
    path = PurePosixPath(name)
    if (
        not name
        or path.is_absolute()
        or ".." in path.parts
        or "\\" in name
        or any(ord(char) < 32 or ord(char) == 127 for char in name)
        or re.match(r"^[A-Za-z]:", path.as_posix())
    ):
        raise InvalidTar("unsafe TAR member path or link target")
    return path.as_posix()


class CompressedInput:
    """Hash the exact compressed bytes being inspected, without reopening."""

    def __init__(self, stream: BinaryIO, limit: int, deadline: float):
        self.stream = stream
        self.limit = limit
        self.deadline = deadline
        self.size = 0
        self.digest = hashlib.sha256()

    def check_time(self) -> None:
        if time.monotonic() >= self.deadline:
            raise InspectionLimit("inspection time limit exceeded")

    def read(self, size: int) -> bytes:
        self.check_time()
        data = self.stream.read(min(size, self.limit - self.size + 1))
        self.size += len(data)
        if self.size > self.limit:
            raise InspectionLimit("compressed archive byte limit exceeded")
        self.digest.update(data)
        self.check_time()
        return data


class TarInput:
    def __init__(self, stream: gzip.GzipFile, source: CompressedInput, limit: int):
        self.stream = stream
        self.source = source
        self.limit = limit
        self.size = 0

    def read(self, size: int) -> bytes:
        self.source.check_time()
        data = self.stream.read(min(size, self.limit - self.size + 1))
        self.size += len(data)
        if self.size > self.limit:
            raise InspectionLimit("decompressed byte limit exceeded")
        self.source.check_time()
        return data

    def exact(self, size: int) -> bytes:
        data = self.read(size)
        if len(data) != size:
            raise InvalidTar("truncated TAR structure")
        return data

    def padding(self, size: int) -> None:
        if any(self.exact(-size % tarfile.BLOCKSIZE)):
            raise InvalidTar("invalid TAR member padding")


def _pax_fields(data: bytes, *, global_header: bool) -> dict[bytes, str]:
    fields = {}
    pos = 0
    while pos < len(data):
        match = PAX_RECORD_PREFIX.match(data, pos)
        if not match:
            raise InvalidTar("malformed PAX metadata")
        end = pos + int(match[1])
        if not match.end() + 2 < end <= len(data) or data[end - 1] != 10:
            raise InvalidTar("malformed PAX metadata")
        key, equals, value = data[match.end() : end - 1].partition(b"=")
        if not key or not equals:
            raise InvalidTar("malformed PAX metadata")
        if key.startswith(b"GNU.sparse.") or key in {
            b"SCHILY.realsize",
            b"GNU.dumpdir",
        }:
            raise InvalidTar("unsupported sparse or incremental TAR metadata")
        if key in PAX_FIELDS:
            if global_header:
                raise InvalidTar("unsupported global PAX member override")
            if key == b"size" and (len(value) > 20 or not value.isdigit()):
                raise InvalidTar("invalid PAX member size")
            decoded = value.decode("utf-8", "surrogateescape")
            if key != b"size":
                decoded = relative_archive_path(decoded)
            fields[key] = decoded
        pos = end
    return fields


def _scan_tar(
    tar: TarInput, required: set[str], max_members: int
) -> tuple[dict[str, int], set[str]]:
    totals = {
        "regular_files": 0,
        "directories": 0,
        "links": 0,
        "uncompressed_file_bytes": 0,
    }
    found = set()
    overrides = {}
    pending_metadata = False
    headers = 0
    while True:
        block = tar.exact(tarfile.BLOCKSIZE)
        if block == ZERO_BLOCK:
            if pending_metadata or tar.exact(tarfile.BLOCKSIZE) != ZERO_BLOCK:
                raise InvalidTar("invalid TAR end-of-archive marker")
            while padding := tar.read(CHUNK_SIZE):
                if padding.count(0) != len(padding):
                    raise InvalidTar("unexpected data after TAR end-of-archive marker")
            if tar.size % tarfile.BLOCKSIZE:
                raise InvalidTar("invalid TAR record alignment")
            return totals, found

        headers += 1
        if headers > max_members:
            raise InspectionLimit("TAR member limit exceeded")
        try:
            member = tarfile.TarInfo.frombuf(block, "utf-8", "surrogateescape")
        except tarfile.HeaderError, ValueError, OverflowError:
            raise InvalidTar("invalid TAR header") from None
        if member.size < 0:
            raise InvalidTar("invalid TAR member size")
        name = relative_archive_path(member.name)

        if member.type in (
            tarfile.XHDTYPE,
            tarfile.XGLTYPE,
            tarfile.GNUTYPE_LONGNAME,
            tarfile.GNUTYPE_LONGLINK,
        ):
            if member.size > CHUNK_SIZE:
                raise InspectionLimit("TAR metadata byte limit exceeded")
            data = tar.exact(member.size)
            tar.padding(member.size)
            if member.type in (tarfile.XHDTYPE, tarfile.XGLTYPE):
                global_header = member.type == tarfile.XGLTYPE
                overrides.update(_pax_fields(data, global_header=global_header))
                pending_metadata |= not global_header
            else:
                if not data.endswith(b"\0"):
                    raise InvalidTar("malformed GNU TAR long-name metadata")
                key = (
                    b"path" if member.type == tarfile.GNUTYPE_LONGNAME else b"linkpath"
                )
                overrides[key] = relative_archive_path(
                    data[:-1].decode("utf-8", "surrogateescape")
                )
                pending_metadata = True
            continue

        name = overrides.get(b"path", name)
        size = int(overrides.get(b"size", member.size))
        if member.type in REGULAR_TYPES:
            if name == ".":
                raise InvalidTar("invalid TAR file path")
            totals["regular_files"] += 1
            totals["uncompressed_file_bytes"] += size
        elif member.isdir():
            totals["directories"] += 1
        elif member.issym() or member.islnk():
            relative_archive_path(member.linkname)
            if name == ".":
                raise InvalidTar("invalid TAR link path")
            totals["links"] += 1
        else:
            raise InvalidTar("unsupported TAR member type")
        if size and member.type not in REGULAR_TYPES:
            raise InvalidTar("invalid TAR directory or link size")
        overrides.clear()
        pending_metadata = False
        if name in required:
            found.add(name)

        remaining = size
        while remaining:
            remaining -= len(tar.exact(min(remaining, CHUNK_SIZE)))
        tar.padding(size)


def inspect_stream(
    stream: BinaryIO,
    size: int,
    limits: dict[str, int],
    deadline: float,
    expected: str | None,
    required: list[str],
    result: dict[str, Any],
) -> None:
    if size > limits["max_archive_bytes"]:
        raise InspectionLimit("compressed archive byte limit exceeded")
    source = CompressedInput(stream, limits["max_archive_bytes"], deadline)
    try:
        # Sequential GZIP reads only need read(). The stub also requires seek().
        with gzip.GzipFile(fileobj=cast(BinaryIO, source), mode="rb") as gzip_stream:
            tar = TarInput(gzip_stream, source, limits["max_decompressed_bytes"])
            try:
                totals, found = _scan_tar(tar, set(required), limits["max_members"])
            except InvalidTar as exc:
                result.update(tar_integrity=False, reason=str(exc))
                while tar.read(CHUNK_SIZE):
                    pass
            else:
                result.update(
                    tar_integrity=True,
                    **totals,
                    required_paths_present=[name in found for name in required],
                )
            result["gzip_integrity"] = source.size > 0
    except gzip.BadGzipFile, EOFError, zlib.error:
        result.update(gzip_integrity=False, reason="invalid or truncated GZIP stream")

    while source.read(CHUNK_SIZE):
        pass
    if source.size != size:
        raise InspectionLimit("archive changed during inspection")
    digest = source.digest.hexdigest()
    result.update(
        sha256=digest,
        sha256_matches=None if expected is None else expected == digest,
    )
    if not result["gzip_integrity"]:
        result["reason"] = "invalid or truncated GZIP stream"
    elif not result["tar_integrity"]:
        return
    elif result["sha256_matches"] is False:
        result["reason"] = "SHA-256 mismatch"
    elif not all(result["required_paths_present"]):
        result["reason"] = "one or more required archive paths are missing"
    else:
        result.update(status="PASS", reason="all requested checks passed")
