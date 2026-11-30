"""
Core domain models, enums, and option structures matching Rufus workflows.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional


class BootSelection(str, Enum):
    ISO_OR_IMAGE = "iso"
    FREEDOS = "freedos"
    NON_BOOTABLE = "non_bootable"
    SYSLINUX = "syslinux"
    GRUB2 = "grub2"


class PartitionScheme(str, Enum):
    MBR = "MBR"
    GPT = "GPT"


class TargetSystem(str, Enum):
    BIOS = "BIOS (or UEFI-CSM)"
    UEFI = "UEFI (non CSM)"
    DUAL = "BIOS or UEFI (Dual)"


class FileSystemType(str, Enum):
    FAT32 = "FAT32"
    LARGE_FAT32 = "Large FAT32"
    NTFS = "NTFS"
    EXFAT = "exFAT"
    UDF = "UDF"
    EXT4 = "ext4"
    EXT3 = "ext3"
    EXT2 = "ext2"
    APFS = "APFS"
    HFS_PLUS = "HFS+"


class WriteMode(str, Enum):
    ISO = "iso"
    DD = "dd"


class WindowsImageOption(str, Enum):
    STANDARD = "Standard Windows installation"
    WINDOWS_TO_GO = "Windows To Go"


@dataclass
class USBDevice:
    """Represents a physical removable or USB block device."""

    name: str
    device_path: str
    friendly_name: str
    size_bytes: int
    size_display: str
    filesystem: str = "Unknown"
    mount_point: str = ""
    number: int = -1
    vendor: str = ""
    model: str = ""
    serial: str = ""
    usb_version: str = "Unknown"
    bus_type: str = "USB"
    removable: bool = True
    write_protected: bool = False
    partition_style: str = ""
    partitions: List[Dict[str, str]] = field(default_factory=list)
    size_warning: str = ""

    def label(self) -> str:
        mount = f" [{self.mount_point}]" if self.mount_point else ""
        return f"{self.friendly_name} ({self.size_display}){mount}"


@dataclass
class ISOInfo:
    """Metadata extracted by parsing real ISO9660 / Joliet / El Torito / Hybrid / UDF headers."""

    path: str
    filename: str
    size_bytes: int
    size_display: str
    os_type: str  # Windows | Linux | FreeDOS | Generic | Raw Image
    volume_label: str = ""
    publisher: str = ""
    application_id: str = ""
    is_iso9660: bool = False
    is_joliet: bool = False
    is_udf: bool = False
    is_hybrid: bool = False
    has_bios_boot: bool = False
    has_efi_boot: bool = False
    has_install_wim_over_4gb: bool = False
    persistence_capable: bool = False
    persistence_label: str = "writable"  # writable (Ubuntu 20+) | casper-rw | persistence (Debian)
    windows_version_hint: str = ""
    recommended_scheme: PartitionScheme = PartitionScheme.MBR
    recommended_target: TargetSystem = TargetSystem.BIOS
    recommended_fs: FileSystemType = FileSystemType.FAT32
    recommended_write_mode: WriteMode = WriteMode.ISO
    detected_files: List[str] = field(default_factory=list)


@dataclass
class WindowsCustomizeOptions:
    """Rufus-style Windows User Experience (WUE) customization flags."""

    enabled: bool = False
    bypass_tpm_ram_secureboot: bool = False
    bypass_online_account: bool = False
    disable_data_collection: bool = False
    disable_bitlocker: bool = False
    create_local_account: bool = False
    local_username: str = ""


@dataclass
class FormatOptions:
    """Disk partitioning and filesystem formatting configuration."""

    partition_scheme: PartitionScheme = PartitionScheme.MBR
    target_system: TargetSystem = TargetSystem.BIOS
    filesystem: FileSystemType = FileSystemType.FAT32
    volume_label: str = "SMARTBOOT"
    cluster_size: Optional[int] = None  # bytes, None = Default
    quick_format: bool = True
    extended_label_icon: bool = True
    bad_block_check: bool = False
    bad_block_passes: int = 1
    fix_old_bios: bool = False
    use_rufus_mbr: bool = True
    rufus_mbr_bios_id: str = "0x80"
    uefi_ntfs_helper: bool = False


@dataclass
class WriteJobOptions:
    """Complete job specification passed to the background CreationWorker."""

    boot_selection: BootSelection = BootSelection.ISO_OR_IMAGE
    iso_path: str = ""
    write_mode: WriteMode = WriteMode.ISO
    windows_image_option: WindowsImageOption = WindowsImageOption.STANDARD
    windows_customize: WindowsCustomizeOptions = field(
        default_factory=WindowsCustomizeOptions
    )
    persistent_size_mb: int = 0
    persistence_label: str = "writable"
    verify_after_write: bool = False
    format_options: FormatOptions = field(default_factory=FormatOptions)


@dataclass
class ChecksumResult:
    """Computed digest results for an image file."""

    path: str
    size_bytes: int
    md5: str
    sha1: str
    sha256: str
    sha512: str
    elapsed_seconds: float


@dataclass
class BadBlockReport:
    """Results of a device bad-block read/verify scan."""

    device_path: str
    passes_completed: int
    bytes_scanned: int
    bad_sectors: int
    elapsed_seconds: float
    passed: bool
    message: str = ""
