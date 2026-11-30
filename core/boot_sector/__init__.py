"""Cross-platform boot sector and bootloader installation backends."""

from core.boot_sector.base import BaseBootSector
from core.boot_sector.manager import BootSectorManager

__all__ = ["BaseBootSector", "BootSectorManager"]
