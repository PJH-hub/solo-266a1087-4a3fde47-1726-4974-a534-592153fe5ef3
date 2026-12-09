"""Strict x86-64 relocatable-ELF parser and DWARF section stripper.

The split/restore feature only accepts one member shape, validated here:

* ELFCLASS64 (2), ELFDATA2LSB (little endian), ``EV_CURRENT``;
* ``e_machine == EM_X86_64`` (62), ``e_type == ET_REL`` (relocatable object);
* a complete, in-file section header table whose every section's
  ``[sh_offset, sh_offset + sh_size)`` lies inside the member image
  (``SHT_NOBITS`` sections have no file bytes);
* **uncompressed** DWARF: a ``SHF_COMPRESSED`` flag or a ``.zdebug*`` name
  is rejected explicitly instead of being silently mis-stripped.

Stripping removes every debug section together with the relocation sections
that target them (``.rela.debug_*`` / ``.rel.debug_*``), rebuilds the section
header string table, remaps every surviving cross-section reference
(``sh_link`` / ``sh_info``), rewrites ``.symtab`` section indices (dropping
``STT_SECTION`` symbols that described a removed section) and emits a fresh
section header table.  All non-debug payload bytes are copied verbatim, so
code, data, relocations against code and the global symbol set are unchanged
and the stripped object links identically.

The companion :func:`has_debug_sections` lets the caller decide whether an
object needs a supplement entry at all: objects built without ``-g`` are kept
only in the release library and never duplicated into the supplement.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Any

from .errors import DwarfFormatError, ObjectInvalid

ELF_MAGIC = b"\x7fELF"
ELFCLASS64 = 2
ELFDATA2LSB = 1
EV_CURRENT = 1
ET_REL = 1
EM_X86_64 = 62

SHT_PROGBITS = 1
SHT_SYMTAB = 2
SHT_STRTAB = 3
SHT_RELA = 4
SHT_NOBITS = 8
SHT_REL = 9
SHT_GROUP = 17
SHT_SYMTAB_SHNDX = 18

SHF_COMPRESSED = 0x800

STT_SECTION = 3
SHN_UNDEF = 0
SHN_LORESERVE = 0xFF00

ELF64_HDR = "<16sHHIQQQIHHHHHH"
ELF64_SHDR = "<IIQQQQIIQQ"
ELF64_SYM = "<IBBHQQ"
ELF64_RELA = "<QQq"
ELF64_REL = "<QQ"


@dataclass
class Section:
    index: int
    name_offs: int
    name: str
    stype: int
    flags: int
    addr: int
    offset: int
    size: int
    link: int
    info: int
    addralign: int
    entsize: int
    raw: bytes  # original 64-byte section header


@dataclass
class ParsedObject:
    path: str
    data: bytes
    sections: list[Section]          # index 0 is the NULL section
    shstrndx: int
    debug_indices: set[int]
    stripped: bytes


def _err(path: str, message: str, **extra: Any) -> ObjectInvalid:
    loc: dict[str, Any] = {"type": "path", "path": path}
    loc.update(extra)
    return ObjectInvalid(message, location=loc)


def _is_debug_name(name: str) -> bool:
    # GNU debug info is conventionally .debug_*; .zdebug_* is the old
    # binutils compressed form. .gdb_index only appears in linked outputs.
    return name.startswith(".debug") or name.startswith(".zdebug")


def _is_reloc_for(stype: int, target_idx: int, debug: set[int]) -> bool:
    return stype in (SHT_RELA, SHT_REL) and target_idx in debug


def parse_x86_64_rel(data: bytes, path: str = "<bytes>") -> tuple[list[Section], int, set[int]]:
    """Validate ``data`` as an x86-64 relocatable object and return sections."""
    if len(data) < 64 or data[:4] != ELF_MAGIC:
        raise _err(path, f"member {path!r} is not an ELF object (bad magic)",
                   offset=0, actual_magic_hex=data[:8].hex())
    if data[4] != ELFCLASS64:
        raise _err(path,
                   f"member {path!r} is not ELF64 (class byte {data[4]}); only 64-bit "
                   "x86-64 objects are accepted", offset=4)
    if data[5] != ELFDATA2LSB:
        raise _err(path, f"member {path!r} is not little-endian (endian byte {data[5]})",
                   offset=5)
    if data[6] != EV_CURRENT:
        raise _err(path, f"member {path!r} has unsupported ELF version {data[6]}", offset=6)

    try:
        (_ident, e_type, e_machine, _e_version, _e_entry, _e_phoff, e_shoff,
         _e_flags, _e_ehsize, _e_phentsize, _e_phentsize_n, e_shentsize,
         e_shnum, e_shstrndx) = struct.unpack_from(ELF64_HDR, data, 0)
    except struct.error as exc:
        raise _err(path, f"truncated ELF header in {path!r}: {exc}") from exc

    if e_type != ET_REL:
        raise _err(path,
                   f"member {path!r} is not a relocatable object (e_type={e_type}, "
                   "expected ET_REL=1)", offset=16, e_type=e_type)
    if e_machine != EM_X86_64:
        raise _err(path,
                   f"member {path!r} is not x86-64 (e_machine={e_machine}, "
                   f"expected EM_X86_64={EM_X86_64})", offset=18, e_machine=e_machine)
    if e_shoff == 0 or e_shnum == 0:
        raise _err(path, f"member {path!r} has no section header table")
    if e_shentsize < 64:
        raise _err(path, f"member {path!r} has invalid e_shentsize={e_shentsize}")
    if e_shstrndx == 0 or e_shstrndx >= e_shnum:
        raise _err(path, f"member {path!r} has invalid e_shstrndx={e_shstrndx}")
    table_end = e_shoff + e_shnum * e_shentsize
    if table_end > len(data):
        raise _err(path,
                   f"member {path!r} section header table overruns the member: "
                   f"table ends at {table_end}, member size {len(data)}",
                   offset=e_shoff, table_end=table_end, member_size=len(data))

    raw_sections: list[Section] = []
    for i in range(e_shnum):
        off = e_shoff + i * e_shentsize
        fields = struct.unpack_from(ELF64_SHDR, data, off)
        name_offs, stype, flags, addr, soff, ssize, link, info, align, entsize = fields
        raw_sections.append(
            Section(i, name_offs, "", stype, flags, addr, soff, ssize, link, info,
                    align, entsize, data[off:off + 64])
        )

    shstr = raw_sections[e_shstrndx]
    if shstr.stype != SHT_STRTAB:
        raise _err(path, f"member {path!r}: e_shstrndx does not point at a STRTAB section")
    shstr_blob = data[shstr.offset:shstr.offset + shstr.size]
    if shstr.offset + shstr.size > len(data):
        raise _err(path, f"member {path!r}: section name string table overruns the member",
                   section_index=e_shstrndx)

    def cstr(blob: bytes, at: int) -> str:
        if at >= len(blob):
            raise _err(path, f"member {path!r}: section name offset {at} overruns .shstrtab",
                       section_name_offset=at)
        end = blob.find(b"\x00", at)
        if end == -1:
            end = len(blob)
        return blob[at:end].decode("utf-8", errors="replace")

    for sec in raw_sections:
        sec.name = cstr(shstr_blob, sec.name_offs) if sec.index != 0 else ""

    # Every section's file footprint must stay inside the member image. This
    # is the explicit "debug section crosses the member boundary" guard.
    for sec in raw_sections[1:]:
        if sec.stype == SHT_NOBITS:
            continue
        end = sec.offset + sec.size
        if sec.offset >= len(data) or end > len(data):
            raise _err(
                path,
                f"member {path!r} section {sec.index} ({sec.name!r}) crosses the member "
                f"boundary: [0x{sec.offset:x}, 0x{end:x}) but member is 0x{len(data):x} bytes",
                offset=sec.offset, section_index=sec.index, section_name=sec.name,
                section_end=end, member_size=len(data),
            )

    debug: set[int] = set()
    for sec in raw_sections[1:]:
        if _is_debug_name(sec.name):
            debug.add(sec.index)
        if sec.name.startswith(".zdebug") or (sec.flags & SHF_COMPRESSED):
            raise DwarfFormatError(
                f"member {path!r} section {sec.index} ({sec.name!r}) uses compressed DWARF; "
                "only uncompressed debug sections are supported",
                location={"type": "path", "path": path, "section_index": sec.index,
                          "section_name": sec.name},
            )

    # A relocation section whose target is a debug section must be removed
    # together with its target; one whose target is missing is malformed.
    for sec in raw_sections[1:]:
        if sec.stype in (SHT_RELA, SHT_REL):
            if sec.info >= e_shnum:
                raise _err(path,
                           f"member {path!r} reloc section {sec.name!r} references missing "
                           f"section index {sec.info}", section_index=sec.index)
    return raw_sections, e_shstrndx, debug


def has_debug_sections(data: bytes, path: str = "<bytes>") -> bool:
    """True when ``data`` is a valid x86-64 object carrying debug sections."""
    sections, _shstrndx, debug = parse_x86_64_rel(data, path)
    return bool(debug) or any(
        s.stype in (SHT_RELA, SHT_REL) and s.info in debug for s in sections
    )


def _align(value: int, alignment: int) -> int:
    if alignment <= 1:
        return value
    mask = alignment - 1
    return (value + mask) & ~mask


def strip_dwarf(data: bytes, path: str = "<bytes>") -> bytes:
    """Return a copy of ``data`` with all DWARF sections removed.

    Objects without debug sections are returned byte-for-byte unchanged
    (still fully validated first).
    """
    sections, shstrndx, debug = parse_x86_64_rel(data, path)
    if not debug:
        return bytes(data)

    removed = set(debug)
    for sec in sections[1:]:
        if _is_reloc_for(sec.stype, sec.info, debug):
            removed.add(sec.index)

    kept = [s for s in sections if s.index not in removed]
    kept_indices = {s.index for s in kept}

    # Cross-section references that point at a removed section are illegal;
    # sh_link of a symtab/strtab/group must always survive.
    for sec in kept[1:]:
        if sec.link != 0 and sec.link not in kept_indices:
            raise DwarfFormatError(
                f"member {path!r} section {sec.name!r} links to removed section {sec.link}",
                location={"type": "path", "path": path, "section_index": sec.index},
            )
        if sec.stype == SHT_GROUP and sec.info not in kept_indices:
            raise DwarfFormatError(
                f"member {path!r} group section {sec.name!r} references removed symbol",
                location={"type": "path", "path": path, "section_index": sec.index},
            )

    old_to_new = {old: new for new, sec in enumerate(kept) for old in [sec.index]}

    # --- rebuilt .shstrtab ------------------------------------------------
    shstr = bytearray(b"\x00")
    name_offsets: dict[int, int] = {0: 0}
    for sec in kept[1:]:
        name_offsets[sec.index] = len(shstr)
        shstr += sec.name.encode("utf-8") + b"\x00"

    # --- symbol table rewrite (drop symbols bound to removed sections) ----
    symtab_blob: bytes | None = None
    symtab_section: Section | None = None
    # Old symbol index -> new symbol index for every symbol that survives.
    sym_index_map: dict[int, int] = {0: 0}
    for sec in kept[1:]:
        if sec.stype == SHT_SYMTAB:
            symtab_section = sec
            count = sec.size // 24
            out = bytearray()
            local_count = 0
            new_index = 0
            for j in range(count):
                entry = data[sec.offset + j * 24: sec.offset + (j + 1) * 24]
                st_name, st_info, st_other, st_shndx, st_value, st_size = (
                    struct.unpack(ELF64_SYM, entry)
                )
                bind = st_info >> 4
                stype = st_info & 0x0F
                if st_shndx != SHN_UNDEF and st_shndx < SHN_LORESERVE:
                    if st_shndx in removed:
                        # Only compiler-emitted STT_SECTION symbols (and the
                        # rare local label tied to a debug section) land here.
                        if stype == STT_SECTION or bind == 0:
                            continue
                        raise DwarfFormatError(
                            f"member {path!r} non-local symbol {j} is bound to removed "
                            f"section {st_shndx}",
                            location={"type": "path", "path": path, "symbol_index": j},
                        )
                    st_shndx = old_to_new[st_shndx]
                sym_index_map[j] = new_index
                new_index += 1
                out += struct.pack(ELF64_SYM, st_name, st_info, st_other,
                                   st_shndx, st_value, st_size)
                if bind == 0:
                    local_count += 1
            symtab_blob = bytes(out)
            # sh_info = one past the last LOCAL symbol; locals are contiguous
            # and all kept locals still precede globals.
            symtab_section.info = local_count
            break

    def _rewrite_relocations(sec: Section, payload: bytes) -> bytes:
        """Remap every relocation's r_info symbol index to the new symtab."""
        if sec.stype == SHT_RELA:
            ent = 24
            if sec.entsize not in (0, ent):
                raise DwarfFormatError(
                    f"member {path!r} {sec.name!r} has unexpected entsize {sec.entsize}",
                    location={"type": "path", "path": path, "section_index": sec.index},
                )
            n = len(payload) // ent
            buf = bytearray(payload)
            for k in range(n):
                base = k * ent
                r_offset, r_info, r_addend = struct.unpack_from(ELF64_RELA, buf, base)
                old_sym = r_info >> 32
                rtype = r_info & 0xFFFFFFFF
                if old_sym not in sym_index_map:
                    raise DwarfFormatError(
                        f"member {path!r} relocation in {sec.name!r} references removed "
                        f"symbol {old_sym}",
                        location={"type": "path", "path": path,
                                  "section_index": sec.index, "relocation_index": k},
                    )
                r_info = (sym_index_map[old_sym] << 32) | rtype
                struct.pack_into(ELF64_RELA, buf, base, r_offset, r_info, r_addend)
            return bytes(buf)
        # SHT_REL (no addend), 16-byte entries.
        ent = 16
        if sec.entsize not in (0, ent):
            raise DwarfFormatError(
                f"member {path!r} {sec.name!r} has unexpected entsize {sec.entsize}",
                location={"type": "path", "path": path, "section_index": sec.index},
            )
        n = len(payload) // ent
        buf = bytearray(payload)
        for k in range(n):
            base = k * ent
            r_offset, r_info = struct.unpack_from(ELF64_REL, buf, base)
            old_sym = r_info >> 32
            rtype = r_info & 0xFFFFFFFF
            if old_sym not in sym_index_map:
                raise DwarfFormatError(
                    f"member {path!r} relocation in {sec.name!r} references removed "
                    f"symbol {old_sym}",
                    location={"type": "path", "path": path,
                              "section_index": sec.index, "relocation_index": k},
                )
            r_info = (sym_index_map[old_sym] << 32) | rtype
            struct.pack_into(ELF64_REL, buf, base, r_offset, r_info)
        return bytes(buf)

    # --- emit the new image ----------------------------------------------
    ehdr = bytearray(data[:64])
    out = bytearray(ehdr)

    new_offsets: dict[int, int] = {}
    new_sizes: dict[int, int] = {}
    new_payloads: dict[int, bytes] = {}

    for sec in kept[1:]:
        if sec.stype == SHT_NOBITS:
            continue
        if sec.index == shstrndx:
            payload = bytes(shstr)
        elif symtab_section is not None and sec.index == symtab_section.index:
            assert symtab_blob is not None
            payload = symtab_blob
        elif sec.stype in (SHT_RELA, SHT_REL):
            payload = _rewrite_relocations(
                sec, data[sec.offset:sec.offset + sec.size])
        else:
            payload = data[sec.offset:sec.offset + sec.size]
        new_payloads[sec.index] = payload
        new_sizes[sec.index] = len(payload)

    for sec in kept[1:]:
        if sec.stype == SHT_NOBITS:
            # NOBITS occupies no file space; give it the logical offset the
            # layout reached (mirrors how gas/ld place bss-like sections).
            new_offsets[sec.index] = _align(len(out), max(sec.addralign, 1))
            continue
        out.extend(b"\x00" * (_align(len(out), max(sec.addralign, 1)) - len(out)))
        new_offsets[sec.index] = len(out)
        out += new_payloads[sec.index]

    shoff = _align(len(out), 8)
    out.extend(b"\x00" * (shoff - len(out)))

    new_shstrndx = old_to_new[shstrndx]
    for new_idx, sec in enumerate(kept):
        if new_idx == 0:
            out += b"\x00" * 64
            continue
        link = 0
        if sec.link != 0:
            link = old_to_new[sec.link]
        info = sec.info
        if sec.stype in (SHT_RELA, SHT_REL):
            info = old_to_new[sec.info]
        soff = new_offsets.get(sec.index, 0)
        ssize = new_sizes.get(sec.index, sec.size)
        name_off = name_offsets[sec.index]
        out += struct.pack(
            ELF64_SHDR, name_off, sec.stype, sec.flags, sec.addr, soff, ssize,
            link, info, sec.addralign, sec.entsize,
        )

    struct.pack_into("<Q", out, 40, shoff)              # e_shoff
    struct.pack_into("<H", out, 58, 64)                # e_shentsize
    struct.pack_into("<H", out, 60, len(kept))         # e_shnum
    struct.pack_into("<H", out, 62, new_shstrndx)      # e_shstrndx
    return bytes(out)
