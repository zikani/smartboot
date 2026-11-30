# Changelog

## [2.0.0] — Complete Rufus-Aligned Rebuild

### Added
- **Rufus-structured PyQt5 UI** (`gui/main_window.py`, `gui/dialogs.py`):
  - *Drive Properties* group with Device, Boot selection, dynamic *Image option* (Windows), dynamic *Persistent partition size* slider (Linux Live), Partition scheme, Target system, and collapsible *Advanced drive properties* (*List USB Hard Drives*, *Add fixes for old BIOSes*, *Use Rufus MBR with BIOS ID*).
  - *Format Options* group with Volume label, File system, Cluster size, and collapsible *Advanced format options* (*Quick format*, *Extended label and icon files*, *Verify written files*, *Check device for bad blocks* with 1–4 pass selector).
  - *Status* progress bar and Rufus-style bottom bar (*Log*, *About*, *START*, *CLOSE*/*CANCEL*).
  - **Checksums dialog** (`#`): Single-pass MD5, SHA1, SHA256, SHA512 with Copy buttons and instant expected-hash verification.
  - **ISOHybrid Write Mode dialog**: Prompts for ISO Image mode vs. DD Image mode.
  - **Windows User Experience dialog**: Generates `autounattend.xml` for TPM/RAM/SecureBoot bypass, MSA bypass (`BypassNRO`), telemetry opt-out, BitLocker disable, and local account creation.
  - **Live Log dialog**: Real-time log stream with Save, Copy, and Clear actions.
- **Pure-Python ISO9660 / El Torito / Hybrid / UDF analyzer & extractor** (`core/iso_manager.py`).
- **Typed domain models** (`core/models.py`) replacing untyped dictionary payloads.
- **Complete test suite** (`tests/`) testing binary ISO parsing/extraction, checksums, DD write/verify, `autounattend.xml` generation, bad-block scans, MBR/PE-COFF UEFI helpers, and GUI construction.
- **noVNC web display integration** (`server.mjs`, `package.json`) for headless environments.

### Fixed
- Eliminated legacy `BootSectorManager` import mismatches, Windows `'drive'` vs `'mount_point'` key errors, missing `resources/icons.py`, and missing device path validation.
- Removed all simulated/dummy device fallbacks; hardware enumeration strictly reflects actual attached OS devices.
