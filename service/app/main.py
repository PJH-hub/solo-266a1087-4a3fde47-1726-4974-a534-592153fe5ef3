"""FW archive service (FastAPI).

Run locally:

    BUILD_ROOT=/path/to/build PYTHONPATH=service \
        python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000

In Docker Compose the build root is mounted at ``/samples/build``.

Endpoints:

* ``/api/v1/package`` / ``/api/v1/analyze`` -- thin-archive link closure;
* ``/api/v1/dwarf/split`` -- split a normal DWARF-bearing ``.a`` into a
  release library (no DWARF) plus an internal supplement tar;
* ``/api/v1/dwarf/restore`` -- upload a release library + supplement and get
  back the byte-identical original archive.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, UploadFile
from fastapi.exceptions import RequestValidationError as FastapiValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from . import packager, splitter
from .errors import PackagingError, RequestValidation


def _default_build_root() -> str:
    return os.environ.get("BUILD_ROOT", "/build")


BUILD_ROOT = Path(_default_build_root())

app = FastAPI(
    title="FW Thin Archive Packager",
    version="1.0.0",
    description=(
        "Package the members actually pulled by a link from a GNU ar thin "
        "archive into a self-contained normal .a, preserving original order."
    ),
)


class PackageRequest(BaseModel):
    entry: str = Field(
        ...,
        min_length=1,
        max_length=4096,
        description="Entry .o path, relative to BUILD_ROOT or absolute inside it.",
        examples=["main.o"],
    )
    thin_archive: str = Field(
        ...,
        min_length=1,
        max_length=4096,
        description="GNU ar thin archive path, relative to BUILD_ROOT or absolute inside it.",
        examples=["lib/libfw_thin.a"],
    )
    output_name: str = Field(
        default="packed.a",
        max_length=255,
        description="Suggested download filename (sanitized).",
    )


def _toolchain_info() -> dict[str, Any]:
    info: dict[str, Any] = {"ar": shutil.which("ar"), "gcc": shutil.which("gcc"),
                            "nm": shutil.which("nm"), "readelf": shutil.which("readelf")}
    for tool in ("ar", "gcc"):
        path = info.get(tool)
        if path:
            try:
                proc = subprocess.run([path, "--version"], capture_output=True, text=True,
                                      timeout=5, check=False)
                info[f"{tool}_version"] = (proc.stdout or proc.stderr).splitlines()[0] if (
                    proc.stdout or proc.stderr) else ""
            except (OSError, subprocess.SubprocessError):
                info[f"{tool}_version"] = None
    return info


@app.get("/healthz", tags=["meta"])
@app.get("/health", tags=["meta"])
def healthz() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "fw-thin-packager",
        "version": app.version,
        "build_root": str(BUILD_ROOT),
        "build_root_exists": BUILD_ROOT.is_dir(),
        "toolchain": _toolchain_info(),
    }


@app.get("/", tags=["meta"])
def root() -> dict[str, Any]:
    return {
        "service": "fw-thin-packager",
        "endpoints": {
            "health": "GET /healthz",
            "package": "POST /api/v1/package -> application/x-gnu-ar (normal .a)",
            "analyze": "POST /api/v1/analyze -> selection manifest JSON",
            "dwarf_split": "POST /api/v1/dwarf/split -> tar bundle (release .a + supplement)",
            "dwarf_restore": "POST /api/v1/dwarf/restore (multipart) -> original .a bytes",
            "docs": "/docs",
        },
        "build_root": str(BUILD_ROOT),
    }


@app.post("/api/v1/analyze", tags=["package"])
@app.post("/analyze", tags=["package"])
def analyze(req: PackageRequest) -> dict[str, Any]:
    """Run the full analysis and return the selection manifest (no archive)."""
    result = packager.analyze(BUILD_ROOT, req.entry, req.thin_archive)
    return result.manifest


@app.post("/api/v1/package", tags=["package"])
@app.post("/package", tags=["package"])
def package(req: PackageRequest) -> Response:
    """Return a normal GNU ``.a`` containing only the link-used members.

    Success: ``200`` with ``application/x-gnu-ar`` bytes and an
    ``X-Pack-Manifest-B64`` header carrying the full JSON manifest.

    Failure: ``4xx`` JSON ``{"error": {code, message, location, details}}``;
    no archive body is produced and the service keeps serving later requests.
    """
    result = packager.analyze(BUILD_ROOT, req.entry, req.thin_archive)

    filename = os.path.basename(req.output_name or "packed.a")
    if not filename.endswith(".a"):
        filename += ".a"
    # Strip anything that could break the Content-Disposition header.
    filename = "".join(c for c in filename if c.isprintable() and c not in '"\r\n') or "packed.a"

    manifest_b64 = packager.manifest_header_value(result.manifest)
    return Response(
        content=result.archive_bytes,
        media_type="application/x-gnu-ar",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Pack-Member-Count": str(result.manifest["output"]["member_count"]),
            "X-Pack-Archive-Sha256": result.manifest["output"]["sha256"],
            "X-Pack-Manifest-B64": manifest_b64,
            "Cache-Control": "no-store",
        },
    )


class DwarfSplitRequest(BaseModel):
    archive: str = Field(
        ...,
        min_length=1,
        max_length=4096,
        description="Normal GNU .a path (fat, 32-bit index), relative to BUILD_ROOT "
                    "or absolute inside it.",
        examples=["lib/libfw.a"],
    )
    output_name: str = Field(
        default="release.a",
        max_length=255,
        description="Suggested filename for the release library (sanitized).",
    )


def _sanitize_filename(name: str, default: str, suffix: str) -> str:
    filename = os.path.basename(name or default)
    if not filename.endswith(suffix):
        filename += suffix
    return "".join(c for c in filename if c.isprintable() and c not in '"\r\n') or default


def _bundle_filename(release_name: str) -> str:
    stem = release_name[:-2] if release_name.endswith(".a") else release_name
    return _sanitize_filename(f"{stem}.split.tar", "release.split.tar", ".tar")


@app.post("/api/v1/dwarf/split", tags=["dwarf"])
@app.post("/dwarf/split", tags=["dwarf"])
def dwarf_split(req: DwarfSplitRequest) -> Response:
    """Split a normal DWARF-bearing archive into a release library + supplement.

    Success ``200`` returns a POSIX ustar bundle (``application/x-tar``) named
    ``<stem>.split.tar`` containing ``release.a``, ``supplement.tar`` and a
    ``manifest.json``. Hash/count metadata is also exposed via ``X-Split-*``
    headers. On failure a structured 4xx JSON error is returned and no bundle
    is produced; later valid requests are unaffected.
    """
    result = splitter.split_file(BUILD_ROOT, req.archive)

    release_name = _sanitize_filename(req.output_name, "release.a", ".a")
    supplement_name = release_name[:-2] + ".supplement.tar"
    bundle = splitter.io.BytesIO()
    with splitter.tarfile.open(fileobj=bundle, mode="w",
                               format=splitter.tarfile.USTAR_FORMAT) as tf:
        for arcname, payload in (
            (release_name, result.release_bytes),
            (supplement_name, result.supplement_bytes),
            ("manifest.json", json.dumps(result.manifest, ensure_ascii=False,
                                         sort_keys=True, indent=1).encode("utf-8")),
        ):
            info = splitter.tarfile.TarInfo(arcname)
            info.size = len(payload)
            info.mode = 0o644
            info.mtime = 0
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            tf.addfile(info, splitter.io.BytesIO(payload))
    bundle_bytes = bundle.getvalue()

    return Response(
        content=bundle_bytes,
        media_type="application/x-tar",
        headers={
            "Content-Disposition": f'attachment; filename="{_bundle_filename(release_name)}"',
            "X-Split-Member-Count": str(result.manifest["source_archive"]["member_count"]),
            "X-Split-Debug-Member-Count": str(result.manifest["debug_member_count"]),
            "X-Split-Release-Sha256": result.manifest["release_archive"]["sha256"],
            "X-Split-Supplement-Sha256": result.manifest["supplement"]["sha256"],
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/v1/dwarf/restore", tags=["dwarf"])
@app.post("/dwarf/restore", tags=["dwarf"])
async def dwarf_restore(
    release: UploadFile = File(..., description="The release .a returned at split time"),
    supplement: UploadFile = File(..., description="The internal supplement tar"),
    output_name: str = Form(default="restored.a"),
) -> Response:
    """Reconstruct the original archive from an uploaded release/supplement pair.

    Both files are treated as untrusted input and validated structurally and
    by hash. Success ``200`` returns the original ``.a`` bytes
    (``application/x-gnu-ar``); any truncation, corruption or pair mismatch
    yields a structured 4xx naming the offending file/member and no download.
    """
    release_bytes = await release.read()
    supplement_bytes = await supplement.read()
    if not release_bytes:
        raise RequestValidation(
            "uploaded release archive is empty",
            location={"type": "upload", "field": "release", "filename": release.filename},
        )
    if not supplement_bytes:
        raise RequestValidation(
            "uploaded supplement is empty",
            location={"type": "upload", "field": "supplement",
                      "filename": supplement.filename},
        )
    result = splitter.restore_archive(
        release_bytes,
        supplement_bytes,
        release_name=release.filename or "release.a",
        supplement_name=supplement.filename or "supplement.tar",
    )
    filename = _sanitize_filename(output_name, "restored.a", ".a")
    return Response(
        content=result.restored_bytes,
        media_type="application/x-gnu-ar",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Restore-Member-Count": str(
                result.manifest["source_archive"]["member_count"]),
            "X-Restore-Sha256": result.manifest["source_archive"]["sha256"],
            "Cache-Control": "no-store",
        },
    )


@app.exception_handler(PackagingError)
async def packaging_error_handler(_request: Any, exc: PackagingError) -> JSONResponse:
    return JSONResponse(status_code=exc.http_status, content=exc.to_dict())


@app.exception_handler(FastapiValidationError)
async def request_validation_handler(_request: Any,
                                     exc: FastapiValidationError) -> JSONResponse:
    # Normalize framework-level body/form validation into the same envelope as
    # domain errors so clients never see two different error shapes.
    return JSONResponse(
        status_code=400,
        content={
            "error": {
                "code": "bad_request",
                "message": "request validation failed",
                "location": {"type": "request", "issues": exc.errors()},
                "details": {},
            }
        },
    )
