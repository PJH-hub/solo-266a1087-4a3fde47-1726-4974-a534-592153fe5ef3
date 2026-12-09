"""Command-line front end to the same packaging core used by the API.

Thin-archive packaging::

    PYTHONPATH=service python3 -m app.cli package \
        --build-root samples/build --entry main.o --thin lib/libfw_thin.a \
        --out samples/work/packed.a --manifest samples/work/packed.manifest.json

DWARF split / restore::

    PYTHONPATH=service python3 -m app.cli split \
        --build-root samples/build --archive lib/libfw.a \
        --release samples/work/libfw_release.a \
        --supplement samples/work/libfw_supplement.tar

    PYTHONPATH=service python3 -m app.cli restore \
        --build-root samples/build \
        --release samples/work/libfw_release.a \
        --supplement samples/work/libfw_supplement.tar \
        --out samples/work/libfw_restored.a
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .errors import PackagingError
from .packager import analyze
from .splitter import restore_files, split_file


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _cmd_package(args: argparse.Namespace) -> int:
    try:
        result = analyze(args.build_root, args.entry, args.thin)
    except PackagingError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False, indent=2), file=sys.stderr)
        return 2

    out = Path(args.out)
    _write(out, result.archive_bytes)
    if args.manifest:
        Path(args.manifest).write_text(
            json.dumps(result.manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    m = result.manifest
    print(
        f"wrote {out} ({m['output']['size_bytes']} bytes, "
        f"{m['output']['member_count']} members, sha256={m['output']['sha256']})"
    )
    for mem in m["members"]:
        print(f"  [{mem['order']}] {mem['name']} <- {','.join(mem['pulled_by'])}")
    for ex in m["excluded"]:
        print(f"  - excluded {ex['name']} ({ex['reason']})")
    return 0


def _cmd_split(args: argparse.Namespace) -> int:
    try:
        result = split_file(args.build_root, args.archive)
    except PackagingError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False, indent=2), file=sys.stderr)
        return 2
    release_path = Path(args.release)
    supplement_path = Path(args.supplement)
    _write(release_path, result.release_bytes)
    _write(supplement_path, result.supplement_bytes)
    if args.manifest:
        _write(Path(args.manifest),
               json.dumps(result.manifest, ensure_ascii=False, indent=2).encode("utf-8"))
    m = result.manifest
    print(
        f"split {m['source_archive']['name']}: {m['source_archive']['member_count']} members, "
        f"{m['debug_member_count']} carried DWARF"
    )
    print(f"  release   -> {release_path} ({m['release_archive']['size_bytes']} bytes, "
          f"sha256={m['release_archive']['sha256']})")
    print(f"  supplement -> {supplement_path} ({m['supplement']['size_bytes']} bytes, "
          f"sha256={m['supplement']['sha256']})")
    for mem in m["members"]:
        flag = "debug" if mem["had_debug"] else "no-dwarf"
        print(f"  [{mem['order']}] {mem['name']} ({flag})")
    return 0


def _cmd_restore(args: argparse.Namespace) -> int:
    try:
        result = restore_files(args.build_root, args.release, args.supplement)
    except PackagingError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False, indent=2), file=sys.stderr)
        return 2
    out = Path(args.out)
    _write(out, result.restored_bytes)
    m = result.manifest
    print(
        f"restored -> {out} ({m['source_archive']['size_bytes']} bytes, "
        f"sha256={m['source_archive']['sha256']}, "
        f"{m['source_archive']['member_count']} members)"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="FW archive packaging / DWARF split-restore CLI")
    ap.add_argument("--build-root", default=__import__("os").environ.get("BUILD_ROOT", "/build"))
    sub = ap.add_subparsers(dest="command", required=True)

    p_pkg = sub.add_parser("package", help="package link-used members of a GNU thin archive")
    p_pkg.add_argument("--entry", required=True, help="entry .o path inside the build root")
    p_pkg.add_argument("--thin", required=True, help="GNU thin archive path inside the build root")
    p_pkg.add_argument("--out", required=True, help="output normal .a path")
    p_pkg.add_argument("--manifest", help="optional JSON manifest output path")
    p_pkg.set_defaults(func=_cmd_package)

    p_split = sub.add_parser("split", help="strip DWARF from a normal .a into release + supplement")
    p_split.add_argument("--archive", required=True, help="normal GNU .a inside the build root")
    p_split.add_argument("--release", required=True, help="output release .a path (no DWARF)")
    p_split.add_argument("--supplement", required=True, help="output internal supplement tar path")
    p_split.add_argument("--manifest", help="optional JSON manifest output path")
    p_split.set_defaults(func=_cmd_split)

    p_res = sub.add_parser("restore", help="rebuild the original .a from release + supplement")
    p_res.add_argument("--release", required=True, help="release .a path inside the build root")
    p_res.add_argument("--supplement", required=True, help="supplement tar path inside the build root")
    p_res.add_argument("--out", required=True, help="restored original .a output path")
    p_res.set_defaults(func=_cmd_restore)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
