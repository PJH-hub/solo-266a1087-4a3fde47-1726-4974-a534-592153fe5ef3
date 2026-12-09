"""DWARF split / restore orchestration for normal GNU ``.a`` archives.

Split (:func:`split_archive`) takes a *normal* GNU archive whose ordinary
members are x86-64 uncompressed-DWARF relocatable ELF objects and produces:

1. a **release library** -- a normal (fat) GNU ``.a`` with every original
   member in the original order (same-name members retained), each member
   rebuilt with its DWARF sections removed; the ``/`` symbol index and ``//``
   long-name table are regenerated;
2. an **internal supplement** -- a POSIX ustar bundle containing a JSON
   manifest and the *original, unstripped* bytes of exactly those members
   that had debug sections. Objects without DWARF are not duplicated.

Restore (:func:`restore_archive`) validates the pair structurally and by
hash, rebuilds the exact bytes produced at split time for the release
library (the API re-checks them against the bytes actually returned) and
reconstructs an archive byte-identical to the original input.

All failure modes carry a structured location naming the offending file
and/or member, and no output bytes are produced for a failed request.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import arfmt, dwarf
from .elfread import parse_elf_bytes
from .errors import (
    ArchiveFormat,
    ObjectInvalid,
    RequestValidation,
    SupplementCorrupt,
    SupplementMismatch,
)

SCHEMA = "fw-dwarf-supplement/1"
TAR_MANIFEST = "manifest.json"
TAR_DEBUG_PREFIX = "debug/"
TAR_SPECIAL_RECORDS = "origin/special_records.bin"
TAR_MEMBER_HEADERS = "origin/ordinary_headers.bin"

# Limits keep tar parsing bounded even for hostile inputs.
MAX_SUPPLEMENT_BYTES = 2 * 1024 * 1024 * 1024
MAX_MANIFEST_BYTES = 16 * 1024 * 1024


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Input validation
# ---------------------------------------------------------------------------


def _require_normal_fat(archive: arfmt.ArArchive, where: str) -> None:
    if archive.kind != "fat":
        raise ArchiveFormat(
            f"input archive {where!r} is a thin archive (magic {archive.magic!r}); "
            "the split API only accepts normal (fat) GNU .a archives with inline members",
            location={"type": "path", "path": where, "actual_magic": archive.magic.decode(
                "latin-1", errors="replace")},
        )
    for member in archive.members:
        if member.is_sym64_table:
            raise ArchiveFormat(
                f"input archive {where!r} contains a 64-bit /SYM64/ index; only GNU "
                "archives using the 32-bit symbol index are accepted",
                location={"type": "archive_offset", "offset": member.header_offset,
                          "path": where, "member_name": "/SYM64/"},
            )
        if member.thin_external:
            raise ArchiveFormat(
                f"input archive {where!r} member {member.name!r} has no inline payload",
                location={"type": "archive_offset", "offset": member.header_offset,
                          "path": where, "member_name": member.name},
            )


def _validate_member_elf(data: bytes, name: str, archive_path: str) -> None:
    # The generic reader first enforces "relocatable ELF" with a clear error.
    parse_elf_bytes(data, name)
    # The strict reader then enforces the x86-64/ELF64/uncompressed contract,
    # including the section-boundary (no cross-member overrun) checks.
    dwarf.parse_x86_64_rel(data, f"{archive_path}::{name}")


# ---------------------------------------------------------------------------
# Split
# ---------------------------------------------------------------------------


@dataclass
class SplitResult:
    release_bytes: bytes
    supplement_bytes: bytes
    manifest: dict[str, Any]


def split_archive(archive_bytes: bytes, *, source_name: str = "input.a") -> SplitResult:
    """Split one normal GNU archive into a release .a and a DWARF supplement."""
    archive = arfmt.parse_archive(archive_bytes, source_path=source_name)
    _require_normal_fat(archive, source_name)

    records = archive.ordinary_members()
    if not records:
        raise ArchiveFormat(
            f"input archive {source_name!r} contains no ordinary members",
            location={"type": "path", "path": source_name},
        )

    # Snapshot the exact on-disk special records (the GNU "/" symbol index
    # and "//" long-name table). They carry no DWARF but are needed to rebuild
    # a byte-identical original archive at restore time.
    special_blob = arfmt.capture_special_records(archive)
    # The original 60-byte ordinary-member headers preserve the producer's
    # exact name encoding (inline short names vs // references) and metadata.
    ordinary_headers_blob = b"".join(arfmt.capture_ordinary_headers(archive))

    output_members: list[arfmt.OutputMember] = []
    member_entries: list[dict[str, Any]] = []
    debug_blobs: list[tuple[str, bytes]] = []
    total_debug_members = 0

    for order, rec in enumerate(records):
        assert rec.data is not None
        original = rec.data
        _validate_member_elf(original, rec.name, source_name)
        stripped = dwarf.strip_dwarf(original, f"{source_name}::{rec.name}")
        has_dbg = dwarf.has_debug_sections(original, f"{source_name}::{rec.name}")

        # The release archive's symbol index must describe exactly what the
        # original objects provided; stripping never changes global symbols.
        elf = parse_elf_bytes(stripped, rec.name)
        output_members.append(
            arfmt.OutputMember(
                name=rec.name,
                data=stripped,
                symbols=list(elf.defined_globals),
                mtime=rec.mtime or 0,
                uid=rec.uid or 0,
                gid=rec.gid or 0,
                mode=rec.mode or 0o644,
            )
        )

        entry = {
            "order": order,
            "name": rec.name,
            "original_size": len(original),
            "original_sha256": _sha256(original),
            "stripped_size": len(stripped),
            "stripped_sha256": _sha256(stripped),
            "had_debug": has_dbg,
            "debug_payload": None,
        }
        if has_dbg:
            total_debug_members += 1
            payload_name = f"m{order:06d}.o"
            entry["debug_payload"] = TAR_DEBUG_PREFIX + payload_name
            entry["debug_sha256"] = _sha256(original)
            debug_blobs.append((payload_name, original))
        member_entries.append(entry)

    release = arfmt.write_fat_archive(output_members)

    manifest = {
        "schema": SCHEMA,
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source_archive": {
            "name": os.path.basename(source_name),
            "size_bytes": len(archive_bytes),
            "sha256": _sha256(archive_bytes),
            "member_count": len(records),
        },
        "release_archive": {
            "size_bytes": len(release),
            "sha256": _sha256(release),
            "member_count": len(records),
        },
        "special_records": {
            "tar_entry": TAR_SPECIAL_RECORDS,
            "size_bytes": len(special_blob),
            "sha256": _sha256(special_blob),
        },
        "ordinary_headers": {
            "tar_entry": TAR_MEMBER_HEADERS,
            "count": len(records),
            "size_bytes": len(ordinary_headers_blob),
            "sha256": _sha256(ordinary_headers_blob),
        },
        "debug_member_count": total_debug_members,
        "members": member_entries,
    }
    supplement = _write_supplement(manifest, debug_blobs, special_blob, ordinary_headers_blob)
    manifest["supplement"] = {"size_bytes": len(supplement), "sha256": _sha256(supplement)}
    # Re-serialize so the on-bundle manifest includes the supplement hash.
    supplement = _write_supplement(manifest, debug_blobs, special_blob, ordinary_headers_blob)
    manifest["supplement"] = {"size_bytes": len(supplement), "sha256": _sha256(supplement)}
    return SplitResult(release, supplement, manifest)


def _write_supplement(manifest: dict[str, Any], debug_blobs: list[tuple[str, bytes]],
                      special_blob: bytes, ordinary_headers_blob: bytes) -> bytes:
    bio = io.BytesIO()
    with tarfile.open(fileobj=bio, mode="w", format=tarfile.USTAR_FORMAT) as tf:
        meta = json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=1).encode("utf-8")
        info = tarfile.TarInfo(TAR_MANIFEST)
        info.size = len(meta)
        info.mode = 0o644
        info.mtime = 0
        info.uid = 0
        info.gid = 0
        info.uname = ""
        info.gname = ""
        tf.addfile(info, io.BytesIO(meta))

        for entry_name, blob in (
            (TAR_SPECIAL_RECORDS, special_blob),
            (TAR_MEMBER_HEADERS, ordinary_headers_blob),
        ):
            info = tarfile.TarInfo(entry_name)
            info.size = len(blob)
            info.mode = 0o644
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            tf.addfile(info, io.BytesIO(blob))

        for payload_name, blob in debug_blobs:
            info = tarfile.TarInfo(TAR_DEBUG_PREFIX + payload_name)
            info.size = len(blob)
            info.mode = 0o644
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            tf.addfile(info, io.BytesIO(blob))
    return bio.getvalue()


# ---------------------------------------------------------------------------
# Supplement parsing (strict)
# ---------------------------------------------------------------------------


def _read_supplement(raw: bytes, *, source_name: str) -> tuple[dict[str, Any], dict[str, bytes]]:
    if len(raw) > MAX_SUPPLEMENT_BYTES:
        raise SupplementCorrupt(
            f"supplement {source_name!r} is larger than the {MAX_SUPPLEMENT_BYTES}-byte limit",
            location={"type": "path", "path": source_name, "size_bytes": len(raw)},
        )
    try:
        tf = tarfile.open(fileobj=io.BytesIO(raw), mode="r:")
    except tarfile.TarError as exc:
        raise SupplementCorrupt(
            f"supplement {source_name!r} is not a valid tar archive: {exc}",
            location={"type": "path", "path": source_name},
        ) from exc

    payloads: dict[str, bytes] = {}
    manifest_blob: bytes | None = None
    special_blob: bytes | None = None
    headers_blob: bytes | None = None
    try:
        for member in tf:
            name = member.name
            if member.isdir() or member.issym() or member.islnk() or member.isfifo() or member.isdev():
                raise SupplementCorrupt(
                    f"supplement {source_name!r} contains unsupported tar entry {name!r}",
                    location={"type": "path", "path": source_name, "tar_entry": name},
                )
            if not member.isfile():
                raise SupplementCorrupt(
                    f"supplement {source_name!r} entry {name!r} is not a regular file",
                    location={"type": "path", "path": source_name, "tar_entry": name},
                )
            # Confine every entry to the expected prefixes; reject traversal.
            norm = os.path.normpath(name)
            if norm.startswith("..") or os.path.isabs(norm):
                raise SupplementCorrupt(
                    f"supplement {source_name!r} contains an unsafe tar entry name {name!r}",
                    location={"type": "path", "path": source_name, "tar_entry": name},
                )
            if name == TAR_MANIFEST:
                if member.size > MAX_MANIFEST_BYTES:
                    raise SupplementCorrupt(
                        f"supplement manifest is implausibly large ({member.size} bytes)",
                        location={"type": "path", "path": source_name, "tar_entry": name},
                    )
                manifest_blob = tf.extractfile(member).read()  # type: ignore[union-attr]
            elif name == TAR_SPECIAL_RECORDS:
                special_blob = tf.extractfile(member).read()  # type: ignore[union-attr]
            elif name == TAR_MEMBER_HEADERS:
                headers_blob = tf.extractfile(member).read()  # type: ignore[union-attr]
            elif name.startswith(TAR_DEBUG_PREFIX):
                payloads[name] = tf.extractfile(member).read()  # type: ignore[union-attr]
            else:
                raise SupplementCorrupt(
                    f"supplement {source_name!r} contains unexpected tar entry {name!r}",
                    location={"type": "path", "path": source_name, "tar_entry": name},
                )
    except tarfile.TarError as exc:
        raise SupplementCorrupt(
            f"supplement {source_name!r} cannot be read: {exc}",
            location={"type": "path", "path": source_name},
        ) from exc

    if manifest_blob is None:
        raise SupplementCorrupt(
            f"supplement {source_name!r} is missing {TAR_MANIFEST}",
            location={"type": "path", "path": source_name},
        )
    if special_blob is None:
        raise SupplementCorrupt(
            f"supplement {source_name!r} is missing {TAR_SPECIAL_RECORDS}",
            location={"type": "path", "path": source_name},
        )
    if headers_blob is None:
        raise SupplementCorrupt(
            f"supplement {source_name!r} is missing {TAR_MEMBER_HEADERS}",
            location={"type": "path", "path": source_name},
        )
    try:
        manifest = json.loads(manifest_blob.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SupplementCorrupt(
            f"supplement {source_name!r} manifest is not valid UTF-8 JSON: {exc}",
            location={"type": "path", "path": source_name, "tar_entry": TAR_MANIFEST},
        ) from exc
    if not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA:
        raise SupplementCorrupt(
            f"supplement {source_name!r} manifest has an unsupported schema",
            location={"type": "path", "path": source_name, "schema": manifest.get("schema")
                      if isinstance(manifest, dict) else None},
        )
    recorded_special = manifest.get("special_records") or {}
    if _sha256(special_blob) != recorded_special.get("sha256"):
        raise SupplementCorrupt(
            f"supplement {source_name!r} special-records blob fails its sha256 check",
            location={"type": "path", "path": source_name,
                      "tar_entry": TAR_SPECIAL_RECORDS,
                      "actual_sha256": _sha256(special_blob),
                      "expected_sha256": recorded_special.get("sha256")},
        )
    recorded_headers = manifest.get("ordinary_headers") or {}
    if _sha256(headers_blob) != recorded_headers.get("sha256"):
        raise SupplementCorrupt(
            f"supplement {source_name!r} ordinary-headers blob fails its sha256 check",
            location={"type": "path", "path": source_name,
                      "tar_entry": TAR_MEMBER_HEADERS,
                      "actual_sha256": _sha256(headers_blob),
                      "expected_sha256": recorded_headers.get("sha256")},
        )
    expected_count = recorded_headers.get("count")
    if not isinstance(expected_count, int) or len(headers_blob) != expected_count * arfmt.HEADER_SIZE:
        raise SupplementCorrupt(
            f"supplement {source_name!r} ordinary-headers blob has the wrong length",
            location={"type": "path", "path": source_name,
                      "actual_bytes": len(headers_blob), "expected_count": expected_count},
        )
    return manifest, payloads, special_blob, headers_blob


# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------


@dataclass
class RestoreResult:
    restored_bytes: bytes
    release_bytes: bytes
    manifest: dict[str, Any]


def restore_archive(release_bytes: bytes, supplement_bytes: bytes, *,
                    release_name: str = "release.a",
                    supplement_name: str = "supplement.tar") -> RestoreResult:
    """Rebuild the original archive from a validated release/supplement pair."""
    manifest, payloads, special_blob, headers_blob = _read_supplement(
        supplement_bytes, source_name=supplement_name)

    try:
        members_meta = manifest["members"]
        expected_release = manifest["release_archive"]
        expected_source = manifest["source_archive"]
    except (KeyError, TypeError) as exc:
        raise SupplementCorrupt(
            f"supplement {supplement_name!r} manifest is missing field {exc}",
            location={"type": "path", "path": supplement_name},
        ) from exc
    if not isinstance(members_meta, list):
        raise SupplementCorrupt(
            f"supplement {supplement_name!r} manifest 'members' is not a list",
            location={"type": "path", "path": supplement_name},
        )

    # The release library handed back must be byte-identical to what split
    # produced. Any change (or the wrong library entirely) is a mismatch.
    actual_release_hash = _sha256(release_bytes)
    if actual_release_hash != expected_release.get("sha256"):
        raise SupplementMismatch(
            "release library does not match the supplement: release sha256 "
            f"{actual_release_hash} but supplement records {expected_release.get('sha256')}",
            location={
                "type": "mismatch",
                "release_file": release_name,
                "supplement_file": supplement_name,
                "actual_release_sha256": actual_release_hash,
                "expected_release_sha256": expected_release.get("sha256"),
            },
        )
    if len(release_bytes) != expected_release.get("size_bytes"):
        raise SupplementMismatch(
            "release library size does not match the supplement record",
            location={"type": "mismatch", "release_file": release_name,
                      "actual_size": len(release_bytes),
                      "expected_size": expected_release.get("size_bytes")},
        )

    release_arc = arfmt.parse_archive(release_bytes, source_path=release_name)
    _require_normal_fat(release_arc, release_name)
    release_records = release_arc.ordinary_members()

    if len(release_records) != len(members_meta):
        raise SupplementMismatch(
            f"member count differs: release library has {len(release_records)} members, "
            f"supplement records {len(members_meta)}",
            location={"type": "mismatch", "release_file": release_name,
                      "supplement_file": supplement_name,
                      "actual_member_count": len(release_records),
                      "expected_member_count": len(members_meta)},
        )

    # Every debug payload referenced by the manifest must be present and hash-match.
    referenced = {m.get("debug_payload") for m in members_meta if m.get("debug_payload")}
    missing_blobs = sorted(referenced - set(payloads))
    extra_blobs = sorted(set(payloads) - referenced)
    if missing_blobs or extra_blobs:
        raise SupplementCorrupt(
            f"supplement {supplement_name!r} debug payload set is inconsistent with its manifest",
            location={"type": "path", "path": supplement_name,
                      "missing_payloads": missing_blobs, "unexpected_payloads": extra_blobs},
        )

    # Recover the original 60-byte member headers captured at split time;
    # they preserve the producer's exact name encoding and metadata fields.
    member_count = len(release_records)
    original_headers = [
        headers_blob[i * arfmt.HEADER_SIZE:(i + 1) * arfmt.HEADER_SIZE]
        for i in range(member_count)
    ]

    original_payloads: list[bytes] = []
    for i, (rec, meta) in enumerate(zip(release_records, members_meta)):
        where = {"type": "member", "release_file": release_name,
                 "supplement_file": supplement_name, "order": i, "member_name": rec.name}
        if not isinstance(meta, dict):
            raise SupplementCorrupt(f"manifest member entry {i} is not an object",
                                    location=where)
        if rec.name != meta.get("name") or i != meta.get("order"):
            raise SupplementMismatch(
                f"member {i} differs: release has {rec.name!r}, supplement records "
                f"{meta.get('name')!r} at order {meta.get('order')}",
                location=where,
            )
        assert rec.data is not None
        actual_stripped_hash = _sha256(rec.data)
        if actual_stripped_hash != meta.get("stripped_sha256"):
            raise SupplementMismatch(
                f"member {rec.name!r} stripped bytes do not match the supplement record",
                location={**where, "actual_stripped_sha256": actual_stripped_hash,
                          "expected_stripped_sha256": meta.get("stripped_sha256")},
            )
        if len(rec.data) != meta.get("stripped_size"):
            raise SupplementMismatch(
                f"member {rec.name!r} stripped size mismatch", location=where,
            )
        # The captured original header must agree with this member's identity.
        orig_header = original_headers[i]
        if orig_header[58:60] != arfmt.END_MARKER:
            raise SupplementCorrupt(
                f"stored header for member {rec.name!r} has a bad ar end marker",
                location=where,
            )
        hdr_size = int(orig_header[48:58].decode("ascii", errors="replace").strip() or "-1")
        if hdr_size != meta.get("original_size"):
            raise SupplementCorrupt(
                f"stored header size for member {rec.name!r} disagrees with the manifest",
                location={**where, "header_size": hdr_size,
                          "manifest_size": meta.get("original_size")},
            )

        if meta.get("had_debug"):
            payload_name = meta.get("debug_payload")
            if not isinstance(payload_name, str) or payload_name not in payloads:
                raise SupplementCorrupt(
                    f"member {rec.name!r} declares debug but its payload is missing",
                    location={**where, "payload": payload_name},
                )
            original = payloads[payload_name]
            if _sha256(original) != meta.get("original_sha256"):
                raise SupplementCorrupt(
                    f"debug payload for member {rec.name!r} fails its sha256 check",
                    location={**where, "payload": payload_name,
                              "actual_sha256": _sha256(original),
                              "expected_sha256": meta.get("original_sha256")},
                )
            if len(original) != meta.get("original_size"):
                raise SupplementCorrupt(
                    f"debug payload for member {rec.name!r} has the wrong size",
                    location={**where, "payload": payload_name},
                )
            # The stored original must strip back to exactly the release bytes.
            re_stripped = dwarf.strip_dwarf(original, f"{release_name}::{rec.name}")
            if _sha256(re_stripped) != actual_stripped_hash:
                raise SupplementMismatch(
                    f"member {rec.name!r}: re-stripping the supplement's original object "
                    "does not reproduce the release member",
                    location=where,
                )
            member_bytes = original
        else:
            # No debug was split out; the release member already is the original.
            if meta.get("original_sha256") != actual_stripped_hash:
                raise SupplementCorrupt(
                    f"member {rec.name!r} manifest hashes are internally inconsistent",
                    location=where,
                )
            member_bytes = rec.data

        if len(member_bytes) != hdr_size:
            raise SupplementCorrupt(
                f"member {rec.name!r} payload size disagrees with its stored ar header",
                location=where,
            )
        original_payloads.append(member_bytes)

    restored = arfmt.rebuild_from_headers(
        special_blob, original_headers, original_payloads)
    if _sha256(restored) != expected_source.get("sha256"):
        raise SupplementMismatch(
            "reconstructed archive does not match the original archive hash recorded "
            "in the supplement",
            location={"type": "mismatch", "supplement_file": supplement_name,
                      "actual_sha256": _sha256(restored),
                      "expected_sha256": expected_source.get("sha256")},
        )
    if len(restored) != expected_source.get("size_bytes"):
        raise SupplementMismatch(
            "reconstructed archive size does not match the recorded original",
            location={"type": "mismatch", "actual_size": len(restored),
                      "expected_size": expected_source.get("size_bytes")},
        )
    return RestoreResult(restored, release_bytes, manifest)


# ---------------------------------------------------------------------------
# Filesystem helpers (shared by API and CLI)
# ---------------------------------------------------------------------------


def split_file(build_root: str | Path, archive_path: str) -> SplitResult:
    from .packager import resolve_under_root

    root = Path(build_root)
    if not root.is_dir():
        raise RequestValidation(
            f"configured BUILD_ROOT does not exist or is not a directory: {root}",
            location={"type": "build_root", "path": str(root)},
        )
    resolved = resolve_under_root(root, archive_path, what="archive")
    if not resolved.is_file():
        raise RequestValidation(
            f"archive does not exist: {resolved}",
            location={"type": "path", "path": str(resolved)},
        )
    try:
        data = resolved.read_bytes()
    except OSError as exc:
        raise ObjectInvalid(f"cannot read archive {resolved}: {exc}",
                            location={"type": "path", "path": str(resolved)}) from exc
    return split_archive(data, source_name=str(resolved))


def restore_files(build_root: str | Path, release_path: str, supplement_path: str) -> RestoreResult:
    from .packager import resolve_under_root

    root = Path(build_root)
    if not root.is_dir():
        raise RequestValidation(
            f"configured BUILD_ROOT does not exist or is not a directory: {root}",
            location={"type": "build_root", "path": str(root)},
        )
    rel_resolved = resolve_under_root(root, release_path, what="release archive")
    sup_resolved = resolve_under_root(root, supplement_path, what="supplement")
    for p in (rel_resolved, sup_resolved):
        if not p.is_file():
            raise RequestValidation(
                f"input file does not exist: {p}",
                location={"type": "path", "path": str(p)},
            )
    try:
        rel_bytes = rel_resolved.read_bytes()
    except OSError as exc:
        raise ObjectInvalid(f"cannot read release archive {rel_resolved}: {exc}",
                            location={"type": "path", "path": str(rel_resolved)}) from exc
    try:
        sup_bytes = sup_resolved.read_bytes()
    except OSError as exc:
        raise SupplementCorrupt(f"cannot read supplement {sup_resolved}: {exc}",
                                location={"type": "path", "path": str(sup_resolved)}) from exc
    return restore_archive(rel_bytes, sup_bytes,
                           release_name=str(rel_resolved),
                           supplement_name=str(sup_resolved))
