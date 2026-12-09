#!/usr/bin/env python3
"""Build negative fixtures for the DWARF split/restore API.

All fixtures are byte-crafted or produced by the system compiler so that each
failure mode is deterministic. Only the Python standard library is used; safe
to run with ``python3 -I``.

Produced under ``<build>/lib``:

* ``truncated_dwarf.a``  -- a fat archive cut in the middle of a member;
* ``libelf32.a``         -- a fat archive whose second member is an ELF32
  object (when a 32-bit multilib compiler is available; skipped otherwise);
* ``libcompressed_dwarf.a`` -- members use ``-gz=zlib-gnu`` (``.zdebug``);
* ``dwarf_cuts/``        -- systematic single-byte-cut truncations at every
  member boundary of the flagship fat archive.

Usage: python3 make_dwarf_fixtures.py --build-root samples/build
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
from pathlib import Path

AR_MAGIC_FAT = b"!<arch>\n"
HEADER_SIZE = 60


def _ar_header(name_field: bytes, size: int, mode: str = "644") -> bytes:
    def field(value: bytes, width: int) -> bytes:
        assert len(value) <= width, (value, width)
        return value + b" " * (width - len(value))

    return (
        field(name_field, 16)
        + field(b"0", 12)
        + field(b"0", 6)
        + field(b"0", 6)
        + field(mode.encode(), 8)
        + field(str(size).encode(), 10)
        + b"`\n"
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--build-root", required=True, type=Path)
    args = ap.parse_args()
    build: Path = args.build_root.resolve()
    lib = build / "lib"
    lib.mkdir(parents=True, exist_ok=True)

    flagship = lib / "libfw_dwarf.a"
    if not flagship.exists():
        raise SystemExit(f"missing {flagship}; run the main sample build first")
    raw = flagship.read_bytes()

    # 1) Fat archive truncated in the middle of a member payload. ----------
    # Find the first ordinary member's data start by skipping magic + the two
    # special records ("/", "//") using simple header walking.
    off = len(AR_MAGIC_FAT)
    member_starts: list[int] = []
    while off < len(raw):
        member_starts.append(off)
        size = int(raw[off + 48:off + 58].decode("ascii").strip())
        off += HEADER_SIZE + size + (size & 1)
    # Cut inside the first ordinary member's data.
    first_ordinary = member_starts[2] if len(member_starts) > 2 else member_starts[-1]
    cut_at = first_ordinary + HEADER_SIZE + 17
    (lib / "truncated_dwarf.a").write_bytes(raw[:cut_at])

    # 2) Systematic cuts: one truncation just past each member header. ------
    cuts_dir = lib / "dwarf_cuts"
    cuts_dir.mkdir(exist_ok=True)
    for idx, start in enumerate(member_starts):
        size = int(raw[start + 48:start + 58].decode("ascii").strip())
        for delta in (1, HEADER_SIZE - 1, HEADER_SIZE + 1,
                      HEADER_SIZE + max(1, size // 2)):
            point = min(start + delta, len(raw))
            (cuts_dir / f"cut_{idx:02d}_{point}.a").write_bytes(raw[:point])

    gcc = shutil.which("gcc")
    ar = shutil.which("ar")

    # 3) ELF32 member (only if the multilib can actually emit one). --------
    elf32_src = build / "obj" / "elf32_demo.c"
    elf32_obj = build / "obj" / "elf32_demo.o"
    elf32_src.write_text("int elf32_fn(void){ return 32; }\n")
    can_32 = False
    if gcc:
        probe = subprocess.run(
            [gcc, "-m32", "-c", str(elf32_src), "-o", str(elf32_obj)],
            capture_output=True, text=True)
        can_32 = probe.returncode == 0 and elf32_obj.exists()
    if can_32 and ar:
        good64 = build / "obj" / "d1" / "util.o"
        subprocess.run([ar, "rc", str(lib / "libelf32.a"),
                        str(good64), str(elf32_obj)], check=True, capture_output=True)
        print("elf32 fixture: libelf32.a (32-bit member present)")
    else:
        print("elf32 fixture: skipped (no working -m32 multilib)")

    # 4) Compressed DWARF member (.zdebug). ---------------------------------
    if gcc and ar:
        comp_obj = build / "obj" / "compressed_demo.o"
        comp_src = build / "obj" / "compressed_demo.c"
        comp_src.write_text("int compressed_fn(void){ return 64; }\n")
        probe = subprocess.run(
            [gcc, "-g", "-gz=zlib-gnu", "-c", str(comp_src), "-o", str(comp_obj)],
            capture_output=True, text=True)
        if probe.returncode == 0 and comp_obj.exists():
            head = comp_obj.read_bytes()
            # Confirm the producer really emitted .zdebug before claiming it.
            if b".zdebug" in head:
                good64 = build / "obj" / "d2" / "util.o"
                subprocess.run([ar, "rc", str(lib / "libcompressed_dwarf.a"),
                                str(good64), str(comp_obj)],
                               check=True, capture_output=True)
                print("compressed-DWARF fixture: libcompressed_dwarf.a")
            else:
                print("compressed-DWARF fixture: compiler ignored -gz; skipped")
        else:
            print("compressed-DWARF fixture: toolchain rejected -gz; skipped")

    print("DWARF negative fixtures written under", lib)
    for p in sorted(lib.glob("*.a")):
        print(f"  {p.relative_to(build)}: {p.stat().st_size} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
