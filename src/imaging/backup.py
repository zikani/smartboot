"""Streaming, cancellable USB drive backup supporting .img, fixed .vhd, .img.gz, .vhd.gz, and SHA-256 sidecar."""

from __future__ import annotations

import gzip
import hashlib
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from imaging.compressed import build_vhd_footer
from usb.devices import UsbDevice

BACKUP_CHUNK_SIZE = 1024 * 1024


@dataclass(frozen=True)
class BackupResult:
    dest_path: Path
    bytes_read: int
    bytes_written: int
    compressed: bool
    sha256: str
    checksum_file: Optional[Path]
    elapsed_seconds: float


class _HashingFile:
    """Wrap a writable binary stream to compute SHA-256 and final byte count simultaneously."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self._hasher = hashlib.sha256()
        self.bytes_written = 0

    def write(self, data: bytes) -> int:
        if not data:
            return 0
        self._hasher.update(data)
        n = self._inner.write(data)
        self.bytes_written += len(data)
        return n

    def flush(self) -> None:
        self._inner.flush()

    def hexdigest(self) -> str:
        return self._hasher.hexdigest()


def backup_device_to_image(
    device: UsbDevice,
    dest_path: Path,
    *,
    compress_gz: Optional[bool] = None,
    write_sha256_sidecar: bool = True,
    progress_cb: Optional[Callable[[int, str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> BackupResult:
    """Back up `device` to `.img`, `.vhd`, `.img.gz`, or `.vhd.gz` atomically with SHA-256."""
    dest_path = Path(dest_path)
    lower_name = dest_path.name.lower()
    if compress_gz is None:
        compress_gz = lower_name.endswith(".gz")
    is_vhd = lower_name.endswith(".vhd") or lower_name.endswith(".vhd.gz")

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_name(f".{dest_path.name}.part")
    total_expected = int(device.size or 0)
    bytes_read = 0
    t0 = time.monotonic()

    try:
        with open(device.device_id, "rb") as src:
            if total_expected <= 0:
                try:
                    cur = src.tell()
                    total_expected = src.seek(0, os.SEEK_END)
                    src.seek(cur, os.SEEK_SET)
                except OSError:
                    total_expected = 0

            with open(tmp_path, "wb") as raw_out:
                hashing_out = _HashingFile(raw_out)
                sink = gzip.GzipFile(fileobj=hashing_out, mode="wb", compresslevel=6) if compress_gz else hashing_out
                try:
                    last_pct = -1
                    while True:
                        if cancel_check and cancel_check():
                            raise InterruptedError("Backup cancelled.")
                        buf = src.read(BACKUP_CHUNK_SIZE)
                        if not buf:
                            break
                        sink.write(buf)
                        bytes_read += len(buf)
                        if progress_cb and total_expected > 0:
                            pct = min(98, int((bytes_read * 100) / total_expected))
                            if pct != last_pct:
                                elapsed = max(0.001, time.monotonic() - t0)
                                speed = bytes_read / (1024 * 1024) / elapsed
                                progress_cb(pct, f"Backing up… {pct}% ({speed:.1f} MB/s)")
                                last_pct = pct
                    if is_vhd and bytes_read > 0:
                        rem = bytes_read % 512
                        vhd_size = bytes_read
                        if rem:
                            pad = 512 - rem
                            sink.write(b"\x00" * pad)
                            vhd_size += pad
                        sink.write(build_vhd_footer(vhd_size))
                finally:
                    if compress_gz and sink is not hashing_out:
                        sink.close()
                hashing_out.flush()
                digest = hashing_out.hexdigest()
                final_size = hashing_out.bytes_written

        os.replace(tmp_path, dest_path)

        sidecar: Optional[Path] = None
        if write_sha256_sidecar:
            sidecar = dest_path.with_name(f"{dest_path.name}.sha256")
            sidecar.write_text(f"{digest}  {dest_path.name}\n", encoding="utf-8")

        elapsed = time.monotonic() - t0
        if progress_cb:
            progress_cb(100, f"Backup complete ({elapsed:.1f} s)")
        if log_cb:
            mode_str = "compressed gzip" if compress_gz else "raw"
            log_cb(
                f"Backed up {device.device_id} -> {dest_path.name} ({mode_str}, "
                f"{final_size:,} bytes, SHA-256 {digest})"
            )
            if sidecar is not None:
                log_cb(f"Saved backup checksum sidecar: {sidecar.name}")

        return BackupResult(
            dest_path=dest_path,
            bytes_read=bytes_read,
            bytes_written=final_size,
            compressed=bool(compress_gz),
            sha256=digest,
            checksum_file=sidecar,
            elapsed_seconds=elapsed,
        )
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
