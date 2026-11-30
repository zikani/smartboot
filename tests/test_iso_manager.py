"""Real binary ISO9660, El Torito, Hybrid, extraction, and checksum tests."""

import hashlib
import os
import struct
import tempfile
import unittest

from core.iso_manager import ISOManager, PVD_OFFSET, SECTOR_SIZE
from core.models import FileSystemType, PartitionScheme, TargetSystem


def _build_real_iso9660(
    path: str,
    volume_label: str = "UBUNTU_24_04",
    files: dict[str, bytes] | None = None,
    hybrid_mbr: bool = False,
    efi_el_torito: bool = False,
) -> None:
    """Construct a real, valid ISO9660 binary image with optional Hybrid MBR & El Torito."""
    files = files or {"README.TXT": b"SmartBoot ISO9660 test payload\n"}
    # Sectors:
    # 0..15: system area (optional MBR)
    # 16: Primary Volume Descriptor
    # 17: El Torito Boot Record (if efi_el_torito) or Terminator
    # 18: Terminator (if efi_el_torito)
    # 19: El Torito Boot Catalog
    # 20: Root Directory
    # 21+: File extents
    root_sector = 20
    data_start_sector = 21

    dir_records = bytearray()
    # '.' and '..' entries
    for marker in (b"\x00", b"\x01"):
        rec = bytearray(34)
        rec[0] = 34
        struct.pack_into("<I", rec, 2, root_sector)
        struct.pack_into(">I", rec, 6, root_sector)
        struct.pack_into("<I", rec, 10, SECTOR_SIZE)
        struct.pack_into(">I", rec, 14, SECTOR_SIZE)
        rec[25] = 0x02  # dir
        rec[32] = 1
        rec[33] = marker[0]
        dir_records.extend(rec)

    cur_sector = data_start_sector
    file_extents: list[tuple[int, bytes]] = []
    for fname, content in files.items():
        name_bytes = f"{fname.upper()};1".encode("ascii")
        rec_len = 33 + len(name_bytes)
        if rec_len % 2 == 1:
            rec_len += 1
        rec = bytearray(rec_len)
        rec[0] = rec_len
        struct.pack_into("<I", rec, 2, cur_sector)
        struct.pack_into(">I", rec, 6, cur_sector)
        struct.pack_into("<I", rec, 10, len(content))
        struct.pack_into(">I", rec, 14, len(content))
        rec[25] = 0x00  # regular file
        rec[32] = len(name_bytes)
        rec[33 : 33 + len(name_bytes)] = name_bytes
        dir_records.extend(rec)

        sectors_needed = max(1, (len(content) + SECTOR_SIZE - 1) // SECTOR_SIZE)
        padded = content + b"\x00" * (sectors_needed * SECTOR_SIZE - len(content))
        file_extents.append((cur_sector, padded))
        cur_sector += sectors_needed

    total_sectors = max(cur_sector + 1, 24)
    image = bytearray(total_sectors * SECTOR_SIZE)

    if hybrid_mbr:
        # Write partition 1 entry with type 0x17 and 100 sectors + 0x55AA signature
        image[446 + 4] = 0x17
        struct.pack_into("<I", image, 446 + 12, 100)
        image[510:512] = b"\x55\xaa"

    # Sector 16: PVD
    pvd = bytearray(SECTOR_SIZE)
    pvd[0] = 1
    pvd[1:6] = b"CD001"
    pvd[6] = 1
    lbl = volume_label.encode("ascii")[:32].ljust(32, b" ")
    pvd[40:72] = lbl
    struct.pack_into("<I", pvd, 80, total_sectors)
    struct.pack_into(">I", pvd, 84, total_sectors)
    struct.pack_into("<H", pvd, 128, SECTOR_SIZE)
    struct.pack_into(">H", pvd, 130, SECTOR_SIZE)
    # Root directory record inside PVD at offset 156
    root_rec = bytearray(34)
    root_rec[0] = 34
    struct.pack_into("<I", root_rec, 2, root_sector)
    struct.pack_into(">I", root_rec, 6, root_sector)
    struct.pack_into("<I", root_rec, 10, SECTOR_SIZE)
    struct.pack_into(">I", root_rec, 14, SECTOR_SIZE)
    root_rec[25] = 0x02
    root_rec[32] = 1
    root_rec[33] = 0
    pvd[156 : 156 + 34] = root_rec
    image[PVD_OFFSET : PVD_OFFSET + SECTOR_SIZE] = pvd

    if efi_el_torito:
        br = bytearray(SECTOR_SIZE)
        br[0] = 0
        br[1:6] = b"CD001"
        br[6] = 1
        br[7:30] = b"EL TORITO SPECIFICATION"
        struct.pack_into("<I", br, 71, 19)
        image[17 * SECTOR_SIZE : 18 * SECTOR_SIZE] = br

        term = bytearray(SECTOR_SIZE)
        term[0] = 255
        term[1:6] = b"CD001"
        term[6] = 1
        image[18 * SECTOR_SIZE : 19 * SECTOR_SIZE] = term

        cat = bytearray(SECTOR_SIZE)
        cat[0] = 0x01  # Validation entry
        cat[1] = 0xEF  # EFI platform
        cat[32] = 0x88  # Bootable
        image[19 * SECTOR_SIZE : 20 * SECTOR_SIZE] = cat
    else:
        term = bytearray(SECTOR_SIZE)
        term[0] = 255
        term[1:6] = b"CD001"
        term[6] = 1
        image[17 * SECTOR_SIZE : 18 * SECTOR_SIZE] = term

    image[root_sector * SECTOR_SIZE : root_sector * SECTOR_SIZE + len(dir_records)] = dir_records
    for sec, data in file_extents:
        image[sec * SECTOR_SIZE : sec * SECTOR_SIZE + len(data)] = data

    with open(path, "wb") as f:
        f.write(image)


class TestISOManager(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.hist_file = os.path.join(self.tmp.name, "history.json")
        self.mgr = ISOManager(history_path=self.hist_file)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_inspect_linux_hybrid_efi_iso(self) -> None:
        iso_path = os.path.join(self.tmp.name, "ubuntu-24.04-desktop.iso")
        _build_real_iso9660(
            iso_path,
            volume_label="UBUNTU_24_04",
            files={"VMLINUZ": b"kernel", "README.TXT": b"hello"},
            hybrid_mbr=True,
            efi_el_torito=True,
        )
        info = self.mgr.inspect_image(iso_path)
        self.assertTrue(info.is_iso9660)
        self.assertTrue(info.is_hybrid)
        self.assertTrue(info.has_bios_boot)
        self.assertTrue(info.has_efi_boot)
        self.assertEqual(info.volume_label, "UBUNTU_24_04")
        self.assertEqual(info.os_type, "Linux")
        self.assertTrue(info.persistence_capable)
        self.assertEqual(info.recommended_target, TargetSystem.DUAL)
        self.assertEqual(info.recommended_fs, FileSystemType.FAT32)

    def test_inspect_freedos_iso(self) -> None:
        iso_path = os.path.join(self.tmp.name, "FD13LIVE.iso")
        _build_real_iso9660(
            iso_path,
            volume_label="FREEDOS",
            files={"KERNEL.SYS": b"MZfreedos"},
        )
        info = self.mgr.inspect_image(iso_path)
        self.assertEqual(info.os_type, "FreeDOS")
        self.assertEqual(info.recommended_scheme, PartitionScheme.MBR)
        self.assertEqual(info.recommended_target, TargetSystem.BIOS)

    def test_extract_iso9660_files(self) -> None:
        iso_path = os.path.join(self.tmp.name, "extract_test.iso")
        payload = b"SmartBoot extracted content 12345"
        _build_real_iso9660(iso_path, files={"HELLO.TXT": payload})
        out_dir = os.path.join(self.tmp.name, "extracted")
        count = self.mgr.extract_iso9660(iso_path, out_dir)
        self.assertEqual(count, 1)
        with open(os.path.join(out_dir, "HELLO.TXT"), "rb") as f:
            self.assertEqual(f.read(), payload)

    def test_compute_all_checksums(self) -> None:
        sample = os.path.join(self.tmp.name, "sample.iso")
        data = b"Rufus-structured SmartBoot!" * 2048
        with open(sample, "wb") as f:
            f.write(data)
        res = self.mgr.compute_all_checksums(sample)
        self.assertEqual(res.md5, hashlib.md5(data).hexdigest())
        self.assertEqual(res.sha1, hashlib.sha1(data).hexdigest())
        self.assertEqual(res.sha256, hashlib.sha256(data).hexdigest())
        self.assertEqual(res.sha512, hashlib.sha512(data).hexdigest())

    def test_history_roundtrip(self) -> None:
        self.mgr.add_to_history("/tmp/a.iso")
        self.mgr.add_to_history("/tmp/b.iso")
        hist = self.mgr.get_history()
        self.assertEqual([h["filename"] for h in hist], ["b.iso", "a.iso"])
        self.mgr.clear_history()
        self.assertEqual(self.mgr.get_history(), [])


if __name__ == "__main__":
    unittest.main()
