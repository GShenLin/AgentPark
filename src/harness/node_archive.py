"""Safe zip and tar.gz extraction for official Node.js distributions."""
from __future__ import annotations

import io
import os
from pathlib import Path, PurePosixPath
import stat
import tarfile
import zipfile

MAX_EXTRACTED_BYTES = 512 * 1024 * 1024
MAX_EXTRACTED_ENTRIES = 20_000
_COPY_CHUNK_BYTES = 64 * 1024


def _strip_expected_prefix(raw_name: str, expected_root: str) -> PurePosixPath | None:
    normalized = raw_name.replace("\\", "/")
    if normalized.startswith("/") or "\x00" in normalized:
        raise ValueError(f"Unsafe archive entry path: {raw_name!r}")
    parts = PurePosixPath(normalized).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Unsafe archive entry path: {raw_name!r}")
    if parts[0] != expected_root:
        raise ValueError(
            f"Unexpected top-level directory in Node.js archive: expected {expected_root!r}, got {parts[0]!r}."
        )
    return None if len(parts) == 1 else PurePosixPath(*parts[1:])


def _record_unique_entry(
    seen: dict[PurePosixPath, str],
    seen_casefold: dict[str, str],
    rel: PurePosixPath,
    kind: str,
    raw_name: str,
) -> None:
    folded = rel.as_posix().casefold()
    existing = seen.get(rel)
    folded_existing = seen_casefold.get(folded)
    if existing is None and folded_existing is None:
        seen[rel] = kind
        seen_casefold[folded] = kind
        return
    if existing == "dir" and folded_existing == "dir" and kind == "dir":
        return
    raise ValueError(f"Duplicate archive entry path: {raw_name!r}")


def _resolve_symbolic_path(
    rel: PurePosixPath,
    symlinks: dict[PurePosixPath, str],
    *,
    max_hops: int = 32,
) -> PurePosixPath:
    """Resolve chained relative symlinks strictly within archive root, rejecting escapes/cycles."""
    hops = 0
    resolved_parts: list[str] = []
    pending = list(rel.parts)
    visited: set[tuple[tuple[str, ...], tuple[str, ...]]] = set()
    while pending:
        state = (tuple(resolved_parts), tuple(pending))
        if state in visited:
            raise ValueError(f"Cyclic symlink detected in Node.js archive at {rel.as_posix()!r}.")
        visited.add(state)
        part = pending.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            if not resolved_parts:
                raise ValueError(f"Symlink escapes Node.js destination at {rel.as_posix()!r}.")
            resolved_parts.pop()
            continue
        candidate = PurePosixPath(*resolved_parts, part)
        target = symlinks.get(candidate)
        if target is not None:
            hops += 1
            if hops > max_hops:
                raise ValueError(f"Symlink chain too deep in Node.js archive at {rel.as_posix()!r}.")
            if not target or target.startswith("/") or "\\" in target or Path(target).is_absolute():
                raise ValueError(f"Refusing unsafe symlink in Node.js archive: {candidate.as_posix()!r} -> {target!r}")
            pending = list(PurePosixPath(target).parts) + pending
            continue
        resolved_parts.append(part)
    if not resolved_parts:
        raise ValueError(f"Symlink resolves to archive root: {rel.as_posix()!r}")
    return PurePosixPath(*resolved_parts)


def _extract_zip(archive_bytes: bytes, *, expected_root: str, destination: Path) -> int:
    dest_root = destination.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    entry_count = 0
    total_bytes = 0
    seen: dict[PurePosixPath, str] = {}
    seen_casefold: dict[str, str] = {}
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        for info in archive.infolist():
            entry_count += 1
            if entry_count > MAX_EXTRACTED_ENTRIES:
                raise ValueError(f"Node.js archive exceeds {MAX_EXTRACTED_ENTRIES} entry limit.")
            mode = (info.external_attr >> 16) & 0o170000
            if stat.S_ISLNK(mode):
                raise ValueError(f"Refusing symlink in Node.js zip archive: {info.filename!r}")
            rel = _strip_expected_prefix(info.filename, expected_root)
            if rel is None:
                continue
            _record_unique_entry(seen, seen_casefold, rel, "dir" if info.is_dir() else "file", info.filename)
            out_path = (dest_root / Path(*rel.parts)).resolve()
            if not out_path.is_relative_to(dest_root):
                raise ValueError(f"Archive entry escapes destination: {info.filename!r}")
            if info.is_dir():
                out_path.mkdir(parents=True, exist_ok=True)
                continue
            out_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                dst = out_path.open("xb")
            except FileExistsError as exc:
                raise ValueError(f"Duplicate archive entry path: {info.filename!r}") from exc
            with archive.open(info, "r") as src, dst:
                while chunk := src.read(_COPY_CHUNK_BYTES):
                    total_bytes += len(chunk)
                    if total_bytes > MAX_EXTRACTED_BYTES:
                        raise ValueError(f"Node.js archive exceeds {MAX_EXTRACTED_BYTES} byte limit.")
                    dst.write(chunk)
    return entry_count


def _extract_tar_gz(archive_bytes: bytes, *, expected_root: str, destination: Path) -> int:
    dest_root = destination.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    entry_count = 0
    total_bytes = 0
    seen: dict[PurePosixPath, str] = {}
    seen_casefold: dict[str, str] = {}
    symlinks: dict[PurePosixPath, str] = {}
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
        for member in archive:
            entry_count += 1
            if entry_count > MAX_EXTRACTED_ENTRIES:
                raise ValueError(f"Node.js archive exceeds {MAX_EXTRACTED_ENTRIES} entry limit.")
            rel = _strip_expected_prefix(member.name, expected_root)
            if rel is None:
                continue
            out_path = dest_root.joinpath(*rel.parts)
            if member.isdir():
                _record_unique_entry(seen, seen_casefold, rel, "dir", member.name)
                out_path.mkdir(parents=True, exist_ok=True)
                continue
            if member.issym():
                linkname = member.linkname
                if not linkname or linkname.startswith("/") or "\\" in linkname or Path(linkname).is_absolute():
                    raise ValueError(f"Refusing absolute symlink in Node.js archive: {member.name!r} -> {linkname!r}")
                _record_unique_entry(seen, seen_casefold, rel, "symlink", member.name)
                symlinks[rel] = linkname
                continue
            if not member.isfile():
                raise ValueError(f"Refusing non-regular file in Node.js archive: {member.name!r}")
            _record_unique_entry(seen, seen_casefold, rel, "file", member.name)
            if member.size < 0 or total_bytes + member.size > MAX_EXTRACTED_BYTES:
                raise ValueError(f"Node.js archive exceeds {MAX_EXTRACTED_BYTES} byte limit.")
            extracted = archive.extractfile(member)
            if extracted is None:
                raise ValueError(f"Could not read member from Node.js archive: {member.name!r}")
            out_path.parent.mkdir(parents=True, exist_ok=True)
            if out_path.exists() or out_path.is_symlink():
                raise ValueError(f"Duplicate archive entry path: {member.name!r}")
            try:
                dst = out_path.open("xb")
            except FileExistsError as exc:
                raise ValueError(f"Duplicate archive entry path: {member.name!r}") from exc
            with dst:
                while chunk := extracted.read(_COPY_CHUNK_BYTES):
                    total_bytes += len(chunk)
                    if total_bytes > MAX_EXTRACTED_BYTES:
                        raise ValueError(f"Node.js archive exceeds {MAX_EXTRACTED_BYTES} byte limit.")
                    dst.write(chunk)
            perms = member.mode & 0o777
            if perms:
                out_path.chmod(perms)
    for existing_rel in seen:
        for ancestor in list(existing_rel.parents)[:-1]:
            if ancestor in symlinks:
                raise ValueError(f"Archive entry traverses symlink directory: {existing_rel.as_posix()!r}")
    for rel in symlinks:
        _resolve_symbolic_path(rel, symlinks)
    for rel, linkname in symlinks.items():
        link_path = dest_root.joinpath(*rel.parts)
        link_path.parent.mkdir(parents=True, exist_ok=True)
        if link_path.exists() or link_path.is_symlink():
            raise ValueError(f"Duplicate archive entry path: {rel.as_posix()!r}")
        os.symlink(linkname, link_path)
    for rel in symlinks:
        link_path = dest_root.joinpath(*rel.parts)
        if link_path.is_symlink() and not link_path.resolve().is_relative_to(dest_root):
            raise ValueError(f"Symlink escapes Node.js destination: {rel.as_posix()!r}")
    return entry_count


def extract_node_archive(
    archive_bytes: bytes,
    *,
    expected_root: str,
    archive_ext: str,
    destination: Path,
) -> int:
    if archive_ext == ".zip":
        return _extract_zip(archive_bytes, expected_root=expected_root, destination=destination)
    if archive_ext == ".tar.gz":
        return _extract_tar_gz(archive_bytes, expected_root=expected_root, destination=destination)
    raise ValueError(f"Unsupported Node.js archive format: {archive_ext!r}")
