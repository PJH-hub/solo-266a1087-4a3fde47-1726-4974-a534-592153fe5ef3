"""Unit tests for the DWARF split/restore feature (stdlib unittest).

The pure byte-craft tests run everywhere; the integration tests build real
x86-64 objects with the system GNU toolchain and exercise stripping,
byte-identical restore, same-name members, relink equivalence and every
required negative path (truncation, boundary overrun, corrupt supplement,
pair mismatch).
"""

from __future__ import annotations

import io
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import arfmt, dwarf, splitter  # noqa: E402
from app.errors import (  # noqa: E402
    ArchiveFormat,
    DwarfFormatError,
    ObjectInvalid,
    PackagingError,
    SupplementCorrupt,
    SupplementMismatch,
)


def _have_toolchain() -> bool:
    return bool(shutil.which("gcc") and shutil.which("ar"))


# ---------------------------------------------------------------------------
# Pure byte-craft: ELF validation/error paths without a toolchain
# ---------------------------------------------------------------------------


class ElfValidationTests(unittest.TestCase):
    def test_non_elf_rejected(self) -> None:
        with self.assertRaises(ObjectInvalid) as cm:
            dwarf.parse_x86_64_rel(b"not an elf file at all", "x.o")
        self.assertEqual(cm.exception.location["path"], "x.o")

    def test_elf32_rejected(self) -> None:
        # ELFCLASS32 byte, little endian, current version.
        data = b"\x7fELF" + bytes([1, 1, 1]) + b"\x00" * 64
        with self.assertRaises(ObjectInvalid) as cm:
            dwarf.parse_x86_64_rel(data, "x32.o")
        self.assertIn("ELF64", cm.exception.message)

    def test_big_endian_rejected(self) -> None:
        data = b"\x7fELF" + bytes([2, 2, 1]) + b"\x00" * 64
        with self.assertRaises(ObjectInvalid) as cm:
            dwarf.parse_x86_64_rel(data, "be.o")
        self.assertIn("little-endian", cm.exception.message)

    def test_section_table_overrun_reports_member(self) -> None:
        # Valid ELF64 little-endian header; give a plausible shstrndx so the
        # overrun check (not the index-validity check) fires first.
        ehdr = bytearray(64)
        ehdr[0:4] = b"\x7fELF"
        ehdr[4], ehdr[5], ehdr[6] = 2, 1, 1
        struct.pack_into("<HH", ehdr, 16, 1, 62)      # ET_REL, EM_X86_64
        struct.pack_into("<Q", ehdr, 40, 0x1000)      # e_shoff beyond EOF
        struct.pack_into("<HHH", ehdr, 58, 64, 4, 3)  # 4 sections, shstrndx=3
        with self.assertRaises(ObjectInvalid) as cm:
            dwarf.parse_x86_64_rel(bytes(ehdr), "overrun.o")
        self.assertIn("section header table overruns", cm.exception.message)
        self.assertEqual(cm.exception.location["path"], "overrun.o")


@unittest.skipUnless(_have_toolchain(), "GNU toolchain required")
class StripperIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="dwarf-test-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _cc(self, src: str, name: str, *extra: str) -> Path:
        src_path = self.tmp / src
        out = self.tmp / name
        subprocess.run(["gcc", "-std=c11", "-O0", "-g", "-c", str(src_path),
                        "-o", str(out), *extra], check=True, capture_output=True)
        return out

    def _write_src(self, name: str, text: str) -> None:
        (self.tmp / name).write_text(text)

    def test_strip_removes_all_dwarf_and_keeps_global_symbols(self) -> None:
        self._write_src("s.c", "int pub(int x){ return x+1; }\n")
        self._cc("s.c", "s.o")
        data = (self.tmp / "s.o").read_bytes()
        self.assertTrue(dwarf.has_debug_sections(data, "s.o"))
        stripped = dwarf.strip_dwarf(data, "s.o")
        secs, _sh, dbg = dwarf.parse_x86_64_rel(stripped, "s.strip.o")
        names = [s.name for s in secs]
        self.assertFalse(any(n.startswith(".debug") or n.startswith(".zdebug") for n in names))
        self.assertFalse(any(n.startswith(".rela.debug") or n.startswith(".rel.debug")
                             for n in names))
        self.assertIn(".symtab", names)
        self.assertIn(".text", names)
        # binutils must accept the rebuilt object (passed as a real file).
        sp = self.tmp / "s.strip.o"
        sp.write_bytes(stripped)
        r = subprocess.run(["readelf", "-h", str(sp)], capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        r2 = subprocess.run(["nm", str(sp)], capture_output=True)
        self.assertEqual(r2.returncode, 0, r2.stderr)

    def test_object_without_debug_is_returned_unchanged(self) -> None:
        self._write_src("n.c", "int nodbg(void){ return 7; }\n")
        # Compile without -g so the object carries no DWARF sections.
        subprocess.run(["gcc", "-std=c11", "-O0", "-c", str(self.tmp / "n.c"),
                        "-o", str(self.tmp / "plain.o")], check=True, capture_output=True)
        plain = (self.tmp / "plain.o").read_bytes()
        self.assertFalse(dwarf.has_debug_sections(plain, "plain.o"))
        self.assertEqual(dwarf.strip_dwarf(plain, "plain.o"), plain)

    def test_relink_equivalence_after_strip(self) -> None:
        self._write_src("lib.c", "int calc(int a){ return a*3; }\n")
        self._write_src("m.c",
                        "#include <stdio.h>\nint calc(int);\n"
                        "int main(void){ printf(\"R=%d\\n\", calc(14)); return 0; }\n")
        lib = self._cc("lib.c", "lib.o")
        main = self._cc("m.c", "m.o")
        stripped = dwarf.strip_dwarf(lib.read_bytes(), "lib.o")
        sp = self.tmp / "lib.strip.o"
        sp.write_bytes(stripped)
        subprocess.run(["gcc", str(main), str(lib), "-o", str(self.tmp / "orig")],
                       check=True, capture_output=True)
        subprocess.run(["gcc", str(main), str(sp), "-o", str(self.tmp / "stripped")],
                       check=True, capture_output=True)
        a = subprocess.run([str(self.tmp / "orig")], capture_output=True)
        b = subprocess.run([str(self.tmp / "stripped")], capture_output=True)
        self.assertEqual(a.stdout, b.stdout)
        self.assertEqual(a.returncode, b.returncode)
        self.assertEqual(a.stdout, b"R=42\n")

    def test_compressed_dwarf_rejected(self) -> None:
        self._write_src("z.c", "int zf(void){ return 1; }\n")
        obj = self._cc("z.c", "z.o", "-gz=zlib-gnu")
        data = obj.read_bytes()
        with self.assertRaises(DwarfFormatError) as cm:
            dwarf.strip_dwarf(data, "z.o")
        self.assertIn("compressed DWARF", cm.exception.message)
        self.assertEqual(cm.exception.location["path"], "z.o")

    def test_debug_section_crossing_member_boundary_rejected(self) -> None:
        self._write_src("b.c", "int bf(void){ return 2; }\n")
        obj = self._cc("b.c", "b.o")
        data = bytearray(obj.read_bytes())
        # Corrupt the .debug_info section header's sh_size so it runs past EOF.
        secs, shstrndx, dbg = dwarf.parse_x86_64_rel(bytes(data), "b.o")
        e_shoff = struct.unpack_from("<Q", data, 40)[0]
        target = next(iter(dbg))
        off = e_shoff + target * 64 + 32  # sh_size field offset within shdr
        struct.pack_into("<Q", data, off, len(data) + 4096)
        with self.assertRaises(ObjectInvalid) as cm:
            dwarf.parse_x86_64_rel(bytes(data), "b.o")
        self.assertIn("crosses the member boundary", cm.exception.message)
        self.assertEqual(cm.exception.location["section_index"], target)


@unittest.skipUnless(_have_toolchain(), "GNU toolchain required")
class SplitRestoreIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="split-test-"))
        (self.tmp / "d1").mkdir()
        (self.tmp / "d2").mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _build_archive(self, *, with_plain: bool = True) -> tuple[Path, Path]:
        (self.tmp / "d1" / "u.c").write_text("int util_d1(void){ return 1000; }\n")
        (self.tmp / "d2" / "u.c").write_text("int util_d2(void){ return 2000; }\n")
        (self.tmp / "hub.c").write_text(
            "int util_d1(void);\nint util_d2(void);\n"
            "int hub(void){ return util_d1()+util_d2(); }\n")
        (self.tmp / "plain.c").write_text("int plain_fn(void){ return 5; }\n")
        for src, out in [("d1/u.c", "d1/u.o"), ("d2/u.c", "d2/u.o"),
                         ("hub.c", "hub.o")]:
            subprocess.run(["gcc", "-g", "-std=c11", "-O0", "-c",
                            str(self.tmp / src), "-o", str(self.tmp / out)],
                           check=True, capture_output=True)
        if with_plain:
            subprocess.run(["gcc", "-std=c11", "-O0", "-c",
                            str(self.tmp / "plain.c"), "-o", str(self.tmp / "plain.o")],
                           check=True, capture_output=True)
        arch = self.tmp / "libfw.a"
        members = ["d2/u.o", "d1/u.o", "hub.o"] + (["plain.o"] if with_plain else [])
        subprocess.run(["ar", "rc", str(arch), *members], cwd=self.tmp,
                       check=True, capture_output=True)
        # A driver that links the archive.
        (self.tmp / "main.c").write_text(
            "#include <stdio.h>\nint hub(void);\n"
            "int main(void){ printf(\"FW=%d\\n\", hub()); return 0; }\n")
        subprocess.run(["gcc", "-c", str(self.tmp / "main.c"),
                        "-o", str(self.tmp / "main.o")], check=True, capture_output=True)
        return arch, self.tmp / "main.o"

    def test_split_keeps_all_members_order_and_same_names(self) -> None:
        arch, _ = self._build_archive()
        result = splitter.split_archive(arch.read_bytes(), source_name="libfw.a")
        original_names = [m.name for m in
                          arfmt.parse_archive(arch.read_bytes()).ordinary_members()]
        parsed = arfmt.parse_archive(result.release_bytes)
        names = [m.name for m in parsed.ordinary_members()]
        # Member set and order are preserved exactly.
        self.assertEqual(names, original_names)
        self.assertEqual(len(names), 4)
        # Same basename u.o appears twice (different directories) and both
        # survive as distinct records in order.
        self.assertEqual([Path(n).name for n in names].count("u.o"), 2)
        # No member retains debug sections.
        for m in parsed.ordinary_members():
            secs, _s, dbg = dwarf.parse_x86_64_rel(m.data, m.name)
            self.assertFalse(dbg)

    def test_supplement_skips_objects_without_dwarf(self) -> None:
        arch, _ = self._build_archive()
        result = splitter.split_archive(arch.read_bytes(), source_name="libfw.a")
        with tarfile.open(fileobj=io.BytesIO(result.supplement_bytes)) as tf:
            entries = tf.getnames()
        debug_entries = [n for n in entries if n.startswith("debug/")]
        self.assertEqual(len(debug_entries), 3)  # only the three -g objects
        self.assertIn("manifest.json", entries)
        # plain.o must not appear as a debug payload.
        manifest = result.manifest
        plain = next(m for m in manifest["members"] if m["name"] == "plain.o")
        self.assertFalse(plain["had_debug"])
        self.assertIsNone(plain["debug_payload"])

    def test_restore_is_byte_identical_to_original(self) -> None:
        arch, _ = self._build_archive()
        original = arch.read_bytes()
        result = splitter.split_archive(original, source_name="libfw.a")
        restored = splitter.restore_archive(
            result.release_bytes, result.supplement_bytes,
            release_name="release.a", supplement_name="sup.tar")
        self.assertEqual(restored.restored_bytes, original)

    def test_relink_with_release_matches_original_output(self) -> None:
        arch, main_o = self._build_archive()
        original = arch.read_bytes()
        result = splitter.split_archive(original, source_name="libfw.a")
        release_path = self.tmp / "release.a"
        release_path.write_bytes(result.release_bytes)
        # Original link.
        subprocess.run(["gcc", str(main_o), str(arch), "-o", str(self.tmp / "p_orig")],
                       check=True, capture_output=True)
        # Release-library link through the same entry.
        subprocess.run(["gcc", str(main_o), str(release_path), "-o",
                        str(self.tmp / "p_rel")], check=True, capture_output=True)
        a = subprocess.run([str(self.tmp / "p_orig")], capture_output=True)
        b = subprocess.run([str(self.tmp / "p_rel")], capture_output=True)
        self.assertEqual(a.stdout, b.stdout)
        self.assertEqual(b.stdout, b"FW=3000\n")
        # -l form as well.
        libdir = self.tmp / "libdir"
        libdir.mkdir()
        shutil.copy2(release_path, libdir / "libpacked.a")
        r = subprocess.run(["gcc", str(main_o), "-L", str(libdir), "-lpacked",
                            "-o", str(self.tmp / "p_l")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        c = subprocess.run([str(self.tmp / "p_l")], capture_output=True)
        self.assertEqual(c.stdout, a.stdout)

    def test_release_library_is_normal_fat_archive(self) -> None:
        arch, _ = self._build_archive()
        result = splitter.split_archive(arch.read_bytes(), source_name="libfw.a")
        self.assertTrue(result.release_bytes.startswith(arfmt.AR_MAGIC_FAT))
        parsed = arfmt.parse_archive(result.release_bytes)
        self.assertEqual(parsed.kind, "fat")
        self.assertTrue(all(not m.thin_external for m in parsed.ordinary_members()))
        # GNU ar and nm accept it.
        rp = self.tmp / "r.a"
        rp.write_bytes(result.release_bytes)
        self.assertEqual(subprocess.run(["ar", "t", str(rp)], capture_output=True).returncode, 0)
        self.assertEqual(subprocess.run(["nm", "-s", str(rp)], capture_output=True).returncode, 0)

    # ------------------------------------------------------------------
    # Negative paths
    # ------------------------------------------------------------------
    def test_truncated_archive_is_rejected_with_offset(self) -> None:
        arch, _ = self._build_archive()
        cut = arch.read_bytes()[: len(arch.read_bytes()) - 7]
        with self.assertRaises(Exception) as cm:
            splitter.split_archive(cut, source_name="libfw.a")
        self.assertIn("truncated", cm.exception.code)
        self.assertIn("offset", cm.exception.location)

    def test_thin_archive_rejected(self) -> None:
        arch, _ = self._build_archive()
        thin = self.tmp / "thin.a"
        subprocess.run(["ar", "rcT", str(thin), "d2/u.o", "d1/u.o"],
                       cwd=self.tmp, check=True, capture_output=True)
        with self.assertRaises(ArchiveFormat) as cm:
            splitter.split_archive(thin.read_bytes(), source_name="thin.a")
        self.assertIn("thin archive", cm.exception.message)

    def test_non_x86_64_member_rejected_names_member(self) -> None:
        arch, _ = self._build_archive()
        # Splice a 32-bit object in as the second member by rebuilding the ar.
        subprocess.run(["gcc", "-m32", "-g", "-c", str(self.tmp / "hub.c"),
                        "-o", str(self.tmp / "hub32.o")], check=True, capture_output=True)
        bad = self.tmp / "lib32.a"
        subprocess.run(["ar", "rc", str(bad), "d2/u.o", "hub32.o", "d1/u.o"],
                       cwd=self.tmp, check=True, capture_output=True)
        with self.assertRaises(ObjectInvalid) as cm:
            splitter.split_archive(bad.read_bytes(), source_name="lib32.a")
        self.assertIn("hub32.o", cm.exception.location["path"])

    def test_corrupt_supplement_tar_rejected(self) -> None:
        arch, _ = self._build_archive()
        result = splitter.split_archive(arch.read_bytes(), source_name="libfw.a")
        broken = bytearray(result.supplement_bytes)
        broken[512] ^= 0xFF  # flip a payload byte
        with self.assertRaises((SupplementCorrupt, SupplementMismatch)):
            splitter.restore_archive(result.release_bytes, bytes(broken))

    def test_truncated_supplement_rejected(self) -> None:
        arch, _ = self._build_archive()
        result = splitter.split_archive(arch.read_bytes(), source_name="libfw.a")
        with self.assertRaises(SupplementCorrupt):
            splitter.restore_archive(
                result.release_bytes, result.supplement_bytes[:120])

    def test_mismatched_pair_rejected(self) -> None:
        arch, _ = self._build_archive()
        r1 = splitter.split_archive(arch.read_bytes(), source_name="libfw.a")
        # Build a second, different archive and split it; cross the pairs.
        (self.tmp / "other.c").write_text("int other(void){ return 99; }\n")
        subprocess.run(["gcc", "-g", "-c", str(self.tmp / "other.c"),
                        "-o", str(self.tmp / "other.o")], check=True, capture_output=True)
        arch2 = self.tmp / "libother.a"
        subprocess.run(["ar", "rc", str(arch2), "other.o"], cwd=self.tmp,
                       check=True, capture_output=True)
        r2 = splitter.split_archive(arch2.read_bytes(), source_name="libother.a")
        with self.assertRaises(SupplementMismatch) as cm:
            splitter.restore_archive(r2.release_bytes, r1.supplement_bytes)
        loc = cm.exception.location
        self.assertEqual(loc["type"], "mismatch")

    def test_modified_release_member_detected(self) -> None:
        arch, _ = self._build_archive()
        result = splitter.split_archive(arch.read_bytes(), source_name="libfw.a")
        # Tamper a release member byte inside the archive image.
        parsed = arfmt.parse_archive(result.release_bytes)
        member = parsed.ordinary_members()[0]
        tampered = bytearray(result.release_bytes)
        pos = member.data_offset + 8
        tampered[pos] ^= 0x01
        with self.assertRaises((SupplementMismatch, ObjectInvalid)):
            splitter.restore_archive(bytes(tampered), result.supplement_bytes)

    def test_recovery_after_failure_still_splits(self) -> None:
        arch, _ = self._build_archive()
        good = arch.read_bytes()
        with self.assertRaises(PackagingError):
            splitter.split_archive(good[:40], source_name="cut.a")
        # A subsequent valid input must still work.
        result = splitter.split_archive(good, source_name="libfw.a")
        restored = splitter.restore_archive(result.release_bytes, result.supplement_bytes)
        self.assertEqual(restored.restored_bytes, good)

    def test_no_debug_archive_roundtrip(self) -> None:
        arch, _ = self._build_archive(with_plain=False)
        # Rebuild all members without -g.
        for src in ("d1/u.c", "d2/u.c", "hub.c"):
            out = src.replace(".c", ".o")
            subprocess.run(["gcc", "-std=c11", "-O0", "-c",
                            str(self.tmp / src), "-o", str(self.tmp / out)],
                           check=True, capture_output=True)
        arch_no_dbg = self.tmp / "libnodbg.a"
        subprocess.run(["ar", "rc", str(arch_no_dbg), "d2/u.o", "d1/u.o", "hub.o"],
                       cwd=self.tmp, check=True, capture_output=True)
        original = arch_no_dbg.read_bytes()
        result = splitter.split_archive(original, source_name="libnodbg.a")
        self.assertEqual(result.manifest["debug_member_count"], 0)
        restored = splitter.restore_archive(result.release_bytes, result.supplement_bytes)
        self.assertEqual(restored.restored_bytes, original)


if __name__ == "__main__":
    unittest.main(verbosity=2)
