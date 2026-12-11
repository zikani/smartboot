# SmartBoot — Deep Source Audit & Remediation

**Audit scope:** Destructive write path, target-device protection, Linux raw backend, Linux partition/format command sequence, cancellation, verification and bootloader installation.  
**Safety:** No real USB or system disk was written. All proposed regression tests must use fake device backends, command mocks and temporary image files.

## Source evidence reviewed

| File | Blob SHA | Lines | Reviewed areas |
|---|---|---:|---|
| `src/imaging/writer.py` | `823bb4f8e27d71f46451dc49c7167c48f4c33a15` | 621 | write orchestration, raw DD, bad-block scan, zero wipe, verification, system-disk guard |
| `src/imaging/device.py` | `3f8b1ed08414d2f443c02ac071c1be12a497fdde` | 472 | Linux/macOS/Windows raw device backends and open/close paths |
| `src/imaging/formatter.py` | `a68a0ca32a25e70c2755f8f1328c1074473020cd` | 529 | Linux partition table and format subprocess sequence |
| `src/bootloader/installer.py` | current source fetched | — | bootloader install command path (partial review) |
| `src/usb/devices.py` | current source fetched | — | device enumeration and identity metadata (partial review) |
| `src/gui/worker.py` | current source fetched | — | QThread cancellation event wiring (partial review) |
| `tests/test_smartboot.py` | current source fetched | — | system-disk guard test and write-path feature tests |

## Confirmed findings

### SB-01 — System-disk protection relies on three hard-coded device names
**Severity: Critical**  
**Locations:** `src/imaging/writer.py:79–82, 617–620`; `src/imaging/device.py:51–63`; `src/imaging/formatter.py:203–207`

The top-level write path calls `_refuse_system_disk()` at writer.py 79–82. That helper rejects only paths ending in `physicaldrive0`, exactly `/dev/sda`, or exactly `/dev/disk0` (617–620). The Linux raw backend separately blocks only `/dev/sda` (device.py 54–59); Linux formatting also blocks only `/dev/sda` (formatter.py 203–207).

**Impact:** A host's system disk can be `/dev/nvme0n1`, `/dev/mmcblk0`, `/dev/vda`, a different `/dev/sdX`, or a non-zero Windows PhysicalDrive. Name matching does not establish whether the selected device contains the running OS, bootloader or EFI partition. This is a destructive safety boundary, not a cosmetic limitation.

**Required fix:** Resolve mounted OS root, boot and EFI volumes to canonical parent-device identities on each OS. Resolve the selected device to the same identity model. Refuse unresolved, ambiguous, removable/system-overlap or changing targets. Revalidate immediately before destructive open and before each destructive phase.

**Required tests:** Parameterize NVMe, MMC, SATA, virtio, non-zero PhysicalDrive and macOS system-disk fixtures. Mock mount/device topology and assert all system-disk aliases are rejected before unmount, wipefs, open, formatter or DD calls.

### SB-02 — Linux raw open wipes filesystem signatures before validating open success
**Severity: Critical**  
**Locations:** `src/imaging/device.py:51–73`

After path-pattern and existence checks, LinuxDeviceBackend unmounts partitions and invokes `wipefs -a` at lines 61–63. The subprocess return code is not checked. Only afterwards does it attempt `os.open(..., O_RDWR)` at 65–67.

**Impact:** The backend may erase filesystem signatures even if the subsequent raw open fails, and it can continue after wipefs itself reports an error. A failed setup is therefore not guaranteed to leave the target untouched.

**Required fix:** Move all non-destructive capability checks and successful exclusive-open validation ahead of any destructive command. Hold a stable handle and validate the device identity/geometry through that handle. Check every destructive command result and abort immediately on failure.

**Required tests:** Mock wipefs success/failure, permission denial and open failure; assert no destructive command runs before all preflight checks and failed commands never proceed to writes.

### SB-03 — Linux formatter ignores failures in destructive prerequisites and partition creation
**Severity: Critical**  
**Locations:** `src/imaging/formatter.py:220–227, 255–267`

The formatter ignores return codes for `wipefs`, optional `dd` zeroing, both persistence `mkpart` calls, standard `mkpart`, optional tail partition creation, partition flag setting and `partprobe`. Only `parted mklabel` is checked at 232–234. Execution continues to partition path construction and mkfs at 270–274.

**Impact:** A failed partition creation or table refresh can be followed by formatting a stale or wrong partition node. The final result may not reflect the actual on-disk layout. This is especially dangerous after a destructive label wipe.

**Required fix:** Wrap each command in a checked runner that records argv, exit status and stderr. Stop immediately when a prerequisite fails. Re-read the partition table and verify expected partition numbers, offsets and sizes before mkfs. Report partial destructive failure explicitly; do not claim success.

**Required tests:** Fail each command independently and assert later commands are not executed. Validate the actual partition map before formatting. Include short timeout and missing executable cases.

### SB-04 — Bad-block scan performs full-device pattern writes and does not restore original data
**Severity: High (destructive behaviour must be explicit)**  
**Location:** `src/imaging/writer.py:364–455`

The scan opens the selected device read/write where possible (382–384), iterates from offset zero through the reported device size (393–404), writes repeated test patterns (407 onward), flushes and reads them back. There is no backup or restoration of original sectors.

**Impact:** The “bad-block check” is not a read-only health scan. It overwrites existing data across the target device. Cancellation or an I/O failure can leave the device partially overwritten. This may be acceptable only as an explicitly destructive full-device test, never as a harmless preflight checkbox.

**Required fix:** Rename and label it as destructive write test; require a separate explicit confirmation immediately before execution; explain that all target data will be destroyed. Prefer a non-destructive read-only scan by default. If destructive mode is retained, never promise restoration and report exact completed range on cancellation/failure.

**Required tests:** Assert default scan never writes. Destructive scan requires an explicit capability/confirmation token; cancellation reports the exact last completed offset.

### SB-05 — Raw zeroing treats short writes as success
**Severity: High**  
**Location:** `src/imaging/writer.py:478–504`

`zero_mbr_gpt_sectors()` issues one `os.write` for the first MiB and one for the tail region (493–498), without checking that the returned byte count equals the requested length. It then logs “Zeroed” and returns True (501–503).

**Impact:** A short write can leave part of the partition metadata intact while the caller is told the wipe succeeded.

**Required fix:** Use a write-all loop; verify every byte range, fsync, and read back the affected ranges. Return failure if any byte count is short.

**Required tests:** Inject short writes and partial failures; assert no success log/result is emitted.

### SB-06 — File-tree verification proves readability, not equality with the source
**Severity: Medium**  
**Location:** `src/imaging/writer.py:458–475`

`verify_written_tree()` computes SHA-256 over each destination file and counts bytes, but does not compare those digests to an authoritative source manifest or source files.

**Impact:** It proves the destination files can be read, not that extraction copied the correct content. The UI wording must not imply source-to-target integrity verification.

**Required fix:** Compare destination hashes against hashes computed from the source ISO's extracted entries or a trusted manifest. Keep raw DD verification as a separate byte-for-byte mode.

**Required tests:** Corrupt one destination file after extraction and assert verification fails against source hashes.

## Additional risks requiring targeted tests

- `_extract_iso_to_mount()` and Windows To Go use long-running `subprocess.run()` calls. The cancellation event is checked before/after those calls, not while they run; user cancellation can be delayed up to the subprocess timeout.
- The Windows To Go `bcdboot` invocation must have its return code checked before logging successful configuration.
- Unmount helpers should report failures rather than silently proceeding when a mounted target remains busy.

## Priority

1. P0: SB-01 canonical system-disk identity.
2. P0: SB-02 and SB-03 no destructive work after failed preflight/command.
3. P1: SB-04 destructive bad-block test semantics.
4. P1: SB-05 exact write handling.
5. P2: SB-06 source-to-target verification.

## Audit limitations

This report traces the core destructive write path and cited backend/formatter sections. It does not claim every bootloader, GUI, downloader, resource-packaging or platform helper has been line-reviewed. Do not enable real-device writes on the strength of this report alone; complete the per-platform target-resolution and command-failure test matrix first.


## Update — current-main commit review (9 Dec 2026)

**New source commit reviewed:** `0522365f5b52f04df87975b7b1522298c5db1e12` — removes localization JSON assets and dynamic localization handling from the GUI. The commit changes `src/gui/dialogs.py`, `src/gui/main_window.py`, `src/gui/settings.py`, `src/resources.py`, `server.mjs`, resource manifests and UI tests. The imaging safety-critical blobs remain unchanged:

- `src/imaging/writer.py`: 621 lines, blob `823bb4f8e27d71f46451dc49c7167c48f4c33a15`.
- `src/imaging/device.py`: 472 lines, blob `3f8b1ed08414d2f443c02ac071c1be12a497fdde`.
- `src/imaging/formatter.py`: 529 lines, blob `a68a0ca32a25e70c2755f8f1328c1074473020cd`.

The localization refactor does not fix or invalidate SB-01 through SB-06. The UI is now hard-coded to English in the changed test expectations; localization removal is a product-scope change, not a disk-write safety fix.

### New finding SB-07 — SmartBoot preview server exposes an unauthenticated remote desktop
**Severity: Critical when the preview port is publicly reachable**  
**Location:** `server.mjs:73, 117–123, 240–270`.

The dependency-bootstrap HTTP server binds to `0.0.0.0` (line 73). The preview runtime starts `x11vnc` with `-nopw` (line 248), then starts websockify on an explicit `0.0.0.0` listener (lines 264–270) and proxies it to the local VNC port. Binding x11vnc to localhost does not protect the proxied websockify endpoint: anyone who can reach the published preview port can potentially open noVNC and control the SmartBoot desktop without authentication. This is especially dangerous if the preview process is deployed on a public cloud host or shared development environment.

**Required fix:** Do not expose an unauthenticated VNC/noVNC endpoint. Bind the bridge to loopback and use an authenticated, access-controlled reverse proxy/tunnel; or add strong per-session authentication and origin protections before exposing it. Make preview mode explicit opt-in and keep it out of normal packaged/production startup. The temporary bootstrap page should also be protected or bound to loopback.

**Required tests:** Start the preview server in an isolated test environment and assert the listener is loopback-only or protected by authentication; unauthenticated websocket/VNC handshakes must fail; authorized session access must work; verify shutdown closes every child process and listener.

### New finding SB-08 — startup deletes X11 lock/socket files without checking whether the display is live
**Severity: High (shared-host reliability and process interference)**  
**Location:** `server.mjs:117–123, 219`.

`cleanupStaleXLock()` unconditionally unlinks `/tmp/.X99-lock` and `/tmp/.X11-unix/X99` when they exist. It does not parse the lock PID or verify that the process owning display :99 is dead. On a shared host or when another Xvfb instance is already running, this can remove live display coordination files and cause collisions or disrupt the other process.

**Required fix:** Read and validate the lock PID, verify process identity and display ownership, and only remove files when the owning process is confirmed dead. Prefer a per-process display number and private runtime directory over a global fixed :99.

**Required tests:** Simulate a live lock PID, stale PID, malformed lock file and concurrent startup; assert live display files are never removed and concurrent instances select distinct displays.

### Prior imaging findings remain open

SB-01 through SB-06 remain open until the device-protection, subprocess return-code, bad-block test semantics, short-write handling and source-to-target verification requirements in this report are implemented and covered by tests. The unchanged imaging blobs are evidence that the GUI/localization commit did not address those paths.

**Validation boundary:** This was a source review of the changed preview-server paths and current file-hash reconciliation. No public server was probed, no physical USB device was written, and no test suite was run as part of this documentation update.


## Update — pushed commit review (9 Dec 2026, second pass)

**Commit reviewed:** `695383991753e43dad80d57bf758d10ee720c720` — `build: add PyInstaller hook override for local usb package`.

### Change review

- Adds `packaging/hooks/hook-usb.py` with `hiddenimports = ["usb.devices"]` to prevent the upstream PyInstaller USB hook from importing external `pyusb` when this project uses its own `src/usb` package.
- Both CI and release PyInstaller invocations now pass `--additional-hooks-dir packaging/hooks`. The change is consistently applied to both workflows.

### Remaining verification items (not confirmed defects)

- Build each supported OS artifact and inspect the PyInstaller analysis/warnings to confirm the local `usb` package wins hook resolution and `usb.devices` is bundled from `src/usb`, not an installed third-party package.
- Launch the frozen binary in a clean environment and exercise USB device enumeration and the code paths that dynamically import USB backends. A successful PyInstaller build alone does not prove runtime imports work.
- Add a packaging regression test that inspects the frozen bundle or runs a smoke-test executable. Confirm hook behavior on Windows, Linux and macOS, including the workflow's onefile/onedir differences.

**Disposition:** The hook override is a plausible targeted packaging fix, but runtime correctness is not yet established by source inspection alone. The commit does not remediate SB-01 through SB-06 or the previously documented preview-server risk. No build or physical-device test was run as part of this static review.


## Latest commit re-audit — 9 Dec 2026

**Commit:** `0c2e8ba90c3244d9423d46a5ffae78257617e805` — `test: enhance system disk safety validation tests`.

### Review

The test expands `test_system_disk_always_refused` to cover both a mounted Linux root partition and an empty mount list, while retaining Windows physical-drive and disk-path cases. The mocked `_read_proc_mounts` values are scoped to each case. This is a useful test improvement, but it changes tests only; it does not modify the production write guard.

**CI evidence:** All four unit-test matrix jobs passed (Windows/Linux, Python 3.11/3.12). Both packaging jobs failed at PyInstaller's `Package SmartBoot executable` step.

### New finding SB-07 — custom USB hook does not override the contrib hook in CI
**Severity: High (release build blocker)**  
**Locations:** `packaging/hooks/hook-usb.py`; `.github/workflows/ci.yml` and release workflow PyInstaller commands.

Although the local hook declares only `hiddenimports = ["usb.devices"]`, the captured Python 3.12 Linux and Windows build logs show PyInstaller processing `_pyinstaller_hooks_contrib/stdhooks/hook-usb.py`. That upstream hook imports `usb.core`, which is absent because this project uses its own `src/usb` package. PyInstaller then raises `ImportErrorWhenRunningHook`. The local hook directory being passed via `--additional-hooks-dir` has therefore not prevented the conflicting standard hook from running in the tested build configuration.

**Required fix:** Use a supported PyInstaller hook-priority/override mechanism or explicitly exclude/replace the conflicting upstream hook in a way verified against the installed PyInstaller and hooks-contrib versions. Do not simply add PyUSB as a dependency unless the project intentionally adopts PyUSB. Add build tests that inspect hook resolution and run a clean frozen executable smoke test on Linux and Windows.

**Required validation:** Re-run both Python 3.12 packaging jobs and the release workflow. A green unit-test matrix does not clear this packaging blocker.

**Disposition:** SB-07 is confirmed from CI logs. SB-01 through SB-06 and the preview-server finding remain open. No production code or local tests were run during this review.


---

# Comparative re-audit — SmartBoot vs Rufus (11 Dec 2026)

**SmartBoot revision reviewed:** 57c8f3bdd7a42bdf8e23d80670f4a3de3e9dfdf6 (main, 9 Dec 2026).  
**Rufus baseline:** official Rufus 4.16, released 17 Nov 2026.  
**Method:** static source comparison of current SmartBoot files and Rufus public README/source tree. No physical USB media was written, no BIOS/UEFI VM boot matrix was run, and this update did not execute tests or CI.

## 1. Executive comparison

SmartBoot's strongest differentiator is its intended Windows/Linux/macOS desktop support. Rufus is a mature Windows-focused USB formatting and boot-media utility with a substantially deeper boot-media ecosystem and hardware validation history.

Rufus's official feature list includes DOS media, BIOS/UEFI media including UEFI:NTFS, ISO and compressed disk images, Windows installation and Windows To Go media, persistent Linux partitions, checksums, bad-block testing, Windows ISO downloads and runtime UEFI media validation. It advertises 38 languages. References:
- https://rufus.ie/
- https://github.com/pbatard/rufus
- https://github.com/pbatard/rufus/blob/master/README.md
- https://github.com/pbatard/rufus/blob/master/ChangeLog.txt

Rufus's source tree includes dedicated native C modules for device access (src/drive.c), formatting (src/format.c), ISO handling (src/iso.c), bad-block testing (src/badblocks.c), and Syslinux integration (src/syslinux.c), as well as DOS and UEFI-related modules. SmartBoot has a modular Python/PyQt6 architecture and broader OS ambitions, but several of its bootloader payloads are generated demonstration programs rather than production bootloaders.

This is not a claim that Rufus is defect-free. The comparison is about maturity and scope visible in current public source and official feature documentation.

## 2. Feature comparison

| Capability | Rufus 4.16 | SmartBoot main | Audit conclusion |
|---|---|---|---|
| Native desktop platform | Windows | Windows/Linux/macOS advertised | SmartBoot's main differentiator; all three OS paths still need hardware validation. |
| ISO file-copy and raw DD modes | Supported | Implemented | SmartBoot has both paths; compressed raw capacity enforcement remains open (SB-09). |
| Compressed disk images | Supported | gzip/xz/bz2/zstd/zip/VHD stream handling | SmartBoot preflight size can be the compressed container size, not expanded output size. |
| FreeDOS/MS-DOS boot media | Advertised and integrated | Demo payload fallback; host FreeDOS may be copied on some Linux hosts | Not parity. Do not promise functional DOS without genuine, licensed DOS binaries and boot tests. |
| Syslinux | Integrated upstream code | Generated placeholder ldlinux.sys/menu.c32; optional host syslinux | Not parity; current installer can log success without proving installation. |
| GRUB2 | Integrated | Optional host grub-install; demo boot-sector fallback | Host-dependent and unsafe to describe as a complete fallback. |
| UEFI:NTFS | Supported | Generated EFI application prints a message; no NTFS driver implementation established | Not parity; helper does not establish NTFS boot support. |
| UEFI Shell | Not listed as a headline feature in current README | Generated EFI message application | SmartBoot's generated app is not a full interactive UEFI Shell. |
| Windows installation media / WUE | Supported, including current setup customizations | WUE/autounattend and bypass assets implemented | Similar product intent; validate generated answer files against supported Windows ISO versions. |
| Windows To Go | Supported | DISM/wimlib path implemented | Needs Windows-version and physical boot validation. |
| Linux persistence | Supported | Partition/config generation implemented | Needs distro-specific boot and persistence tests. |
| Bad-block checks | Advertised, including fake-drive detection | Read-only default plus explicit destructive write mode | SmartBoot default is safer for existing data, but read-only scanning cannot establish write integrity or fake capacity. |
| Image checksum calculation | MD5/SHA-1/SHA-256/SHA-512 | Same algorithms in one pass | Good functional overlap; checksum authenticity still depends on a trusted expected digest. |
| Post-write verification | Runtime media validation and mature write workflows | Raw uncompressed DD compares bytes; filesystem mode compares SHA-256 when a source manifest exists | SmartBoot compressed raw DD skips byte-for-byte verification; manifest-unavailable file copy falls back to readability only. |
| Drive capture/export | DD, VHD/VHDX/FFU and ISO-related options advertised | Raw IMG backup | Rufus has broader capture formats. |
| Windows ISO/UEFI Shell downloads | Official download workflows | Generic HTTP/HTTPS downloader | SmartBoot needs a maintained, verified image catalogue for equivalent convenience. |
| Localization | 38 languages advertised | English GUI currently; localization JSON assets remain | Product regression / orphaned resources to resolve. |
| Logs and diagnostics | Extensive operation log and Windows debug support | Live log and error reporting | Good base; logs should include stable device identity, command stage and partial-destructive status. |

Rufus feature references: official README and website above. Its FAQ explains that USB hard disks are hidden by default because selecting a backup drive by mistake can destroy data: https://github.com/pbatard/rufus/wiki/FAQ

## 3. SmartBoot findings that remain open or need qualification

### SB-01 to SB-06 — prior findings reconciled against current main

The earlier sections above describe these as open. That status is superseded by the current source and regression tests:

| Finding | Current evidence | Current disposition |
|---|---|---|
| SB-01 — simplistic system-disk name checks | src/imaging/safety.py:690–821; canonical identity resolution and overlap checks; tests/test_smartboot.py:test_sb01_canonical_system_disk_protection | **Implemented in source and regression test.** Keep platform hardware validation open; Windows/macOS still have a check-to-open race to assess (SB-12). |
| SB-02 — Linux wipefs before successful raw open | src/imaging/device.py:69–242; exclusive handle acquired and validated before wipefs; wipefs failure checked; test_sb02_linux_open_order_and_wipefs_failure | **Implemented in source and regression test.** |
| SB-03 — unchecked Linux formatter commands | src/imaging/formatter.py:92–140, 328–570; checked command runner and on-disk partition-map validation; test_sb03_checked_formatter_and_partition_map_verify | **Implemented in source and regression test.** |
| SB-04 — destructive bad-block scan presented as harmless | src/imaging/writer.py:566–690; read-only by default, destructive mode requires explicit token and records cancellation offset; test_sb04_bad_block_scan_safety_and_cancel_offset | **Implemented in source and regression test.** Validate GUI wording and actual confirmation flow end-to-end. |
| SB-05 — short writes reported as successful | src/imaging/writer.py:86–119; write-all loop, fsync and read-back verification; test_sb05_zero_mbr_gpt_short_write_and_readback_failure | **Implemented in source and regression test.** |
| SB-06 — file-tree verification did not compare source | src/imaging/writer.py:736–805; SHA-256 manifest comparison when available; test_sb06_source_to_target_integrity_and_additional_risks | **Partially resolved by design.** Source hashes are compared when a manifest exists. When unavailable, code explicitly falls back to readability checks; raw compressed DD verification is skipped. Keep the UI distinction explicit. |

The tests exist in the current test file, but their presence is not evidence that they passed in this audit. Re-run the full matrix before release.

### SB-09 — Compressed raw image can exceed target capacity after preflight
**Severity: Critical**  
**Locations:** src/imaging/iso.py:41–55; src/imaging/compressed.py:28–80; src/imaging/writer.py:193–260.

open_image_stream() reports size 0 for gzip, bzip2, xz and zstd streams. probe_image() then falls back to path.stat().st_size, which is the compressed container size. ImageWriter.run() compares that value to target capacity. _write_raw_dd() streams decompressed chunks and increments written, but has no independent written + chunk_length <= target_capacity guard.

**Impact:** A small compressed image that expands beyond USB capacity can pass the initial size check and run out of space partway through a destructive raw write.

**Required fix:**
1. Treat decompressed size as unknown unless obtained from a trustworthy format header or complete preflight scan.
2. Enforce target capacity inside the streaming loop before every write, using capacity captured from the canonical target identity.
3. Stop before writing a chunk that would exceed the device; report exact offset and partial-write status.
4. Where possible, preflight expanded stream size before opening the target for destructive access.
5. Add gzip/xz/bz2/zstd tests where the compressed file is smaller than the target but expanded stream is larger; assert no out-of-range write is attempted.

### SB-10 — ISO extractor path traversal and recursive directory cycles
**Severity: High**  
**Locations:** src/imaging/iso.py:180–260, 290–340.

The pure-Python ISO walker recursively follows directory records without a visited-extent set or recursion-depth/entry-count limit. It strips leading/trailing slash and backslash characters, but checks .. only after splitting on /. An internal Windows backslash sequence such as ..\\outside is therefore not rejected by that check, even though Windows path handling treats backslash as a separator.

The extractor joins the parsed name to the destination path and creates parent directories. Directory traversal also needs cycle protection for malformed images whose directory records point back to an already visited extent.

**Impact:** A crafted ISO may cause recursive resource exhaustion or path escape when extracted on Windows. Malformed/truncated file extents also need to fail closed rather than silently producing a partial file and successful extraction status.

**Required fix:**
1. Normalize ISO names to one canonical separator before validation.
2. Reject absolute paths, drive prefixes, UNC paths, . and .. components, NULs, and platform-specific reserved names.
3. Resolve each output path and assert it remains under the extraction root before creating or opening it.
4. Track visited directory extents and cap recursion depth, record count, total expanded bytes and per-file size.
5. Validate every extent (LBA * sector_size + length) against ISO size, and fail if any file read is shorter than its declared length.
6. Add malicious ISO fixtures for backslash traversal, absolute paths, self-referential directories, repeated extents, oversized records and truncated files.

### SB-11 — Bootloader installer can report success without a working bootloader
**Severity: Critical for advertised boot options**  
**Locations:** src/bootloader/installer.py:301–430, 477–520; res/freedos/build_dos.py:1–128; res/uefi/build_uefi_ntfs.py:1–239; res/syslinux/ldlinux.sys; res/syslinux/menu.c32; res/grub2/boot.img; res/uefi/uefi-ntfs.img.

The current DOS builder explicitly generates tiny 16-bit message/prompt programs for KERNEL.SYS and COMMAND.COM, plus demo payloads for ldlinux.sys, menu.c32 and grub2/boot.img. These are not upstream FreeDOS, Syslinux or GRUB binaries. The generated UEFI PE applications display a message; the source does not implement an NTFS filesystem driver or a complete UEFI shell.

The installer can also log a successful Syslinux/GRUB installation when the external installer is unavailable, the target partition path is absent, or the command failed (the failure is logged but the final success message still follows).

**Impact:** UI choices and logs can imply a bootloader is installed when the media is not bootable.

**Required fix:**
1. Stop using generated demo payloads as fallback bootloaders.
2. Bundle or obtain genuine upstream bootloader components with pinned versions, verified hashes, provenance and compatible licensing.
3. If a required installer or binary is missing, fail the operation and clearly mark the selected boot mode unsupported; never log success.
4. Validate Syslinux/GRUB command exit codes and confirm expected boot files/sector installation before success.
5. Treat UEFI:NTFS as incomplete until a real NTFS driver and EFI chainloader are integrated and validated.
6. Add QEMU/OVMF BIOS and UEFI boot tests for every advertised boot option, including a real DOS command prompt, Syslinux menu, GRUB menu and NTFS UEFI boot.

### SB-12 — Windows/macOS raw-device identity can change between guard and open
**Severity: High; destructive race condition**  
**Locations:** src/imaging/device.py:245–410; src/imaging/safety.py:755–821.

The Darwin and Windows backends perform canonical safety checks before unmount/dismount and then open the raw device. Unlike the Linux backend, current code does not establish the same post-open identity/geometry validation sequence on the opened handle before subsequent destructive work.

**Required fix:** Query the opened handle's device number, size and stable identity; compare it with the preflight identity before any write. Revalidate after unmount/dismount and immediately before the first destructive operation. Fail closed if identity cannot be proven. Add device-removal/re-enumeration tests for Windows and macOS.

### SB-13 — GUI still force-terminates active threads on shutdown
**Severity: High during active writes**  
**Location:** src/gui/main_window.py:1329–1344.

closeEvent() sets the cancellation event and waits five seconds, but calls thread.terminate() if the worker has not exited. Forced thread termination can interrupt Python/native I/O while a raw device or subprocess is active.

**Required fix:** Do not force-terminate a write worker. Disable closing or present a controlled wait state until the writer reaches a safe cancellation point, closes its device handle and reports completion. Track child processes and terminate them through the cancellable subprocess helper. Add GUI tests for close during raw write, format, extraction, verification and download.

### SB-14 — README and resource claims are stale or overstate capabilities
**Severity: Medium**  
**Locations:** README.md; res/loc/*.json; src/bootloader/installer.py; res/manifest.json.

The README still describes system-disk protection using hard-coded names (PhysicalDrive0, /dev/sda, /dev/disk0) although current source now uses canonical identity resolution. It also describes DOS, Syslinux, GRUB2 and UEFI:NTFS options more strongly than the bundled demo payloads justify. Localization JSON files remain although the GUI localization feature was removed.

**Required fix:** Update README to describe only tested functionality, distinguish real bootloader integration from experimental/demo modes, document platform-specific filesystem limitations, and either restore localization or remove unused assets. Ensure the resource manifest and packed archive are regenerated from the final supported resource set.

### SB-15 — Preview server exposes noVNC without authentication
**Severity: Critical when the port is network reachable**  
**Location:** server.mjs:73, 117–123, 240–270 (same finding as the earlier SB-07 preview-server entry).

The bootstrap server binds to 0.0.0.0; x11vnc is started with -nopw; websockify exposes a network listener. A reachable preview port may therefore provide unauthenticated remote desktop access.

**Required fix:** Loopback-only by default, or a properly authenticated access-controlled proxy; explicit opt-in for external binding; no unauthenticated VNC endpoint. Add unauthenticated handshake tests.

### SB-16 — X11 startup deletes fixed display lock/socket without checking owner
**Severity: High on shared hosts**  
**Location:** server.mjs:117–123, 219.

cleanupStaleXLock() removes the fixed :99 lock/socket whenever present, without confirming that the recorded PID is dead or that the socket belongs to a stale server.

**Required fix:** Use a per-process display and private runtime directory. Parse and validate lock PID/process ownership; only clean files after confirming the owner is gone. Add concurrent-startup and live-lock tests.

### SB-17 — PyInstaller USB hook remains a historical build blocker pending fresh CI
**Severity: High if reproduced**  
**Locations:** packaging/hooks/hook-usb.py; .github/workflows/ci.yml; .github/workflows/release.yml.

The earlier 9 Dec CI evidence recorded the contrib hook-usb.py importing usb.core despite SmartBoot using its own src/usb package. The custom additional hook did not prevent the contrib hook from running in those builds.

**Disposition:** Keep this as unverified pending a fresh build, not as a newly reproduced failure. Re-run Windows/Linux/macOS packaging and inspect hook resolution. A green unit-test job does not establish that the frozen executable starts or enumerates USB devices correctly.

## 4. What SmartBoot should adopt from Rufus — and what not to copy blindly

1. **Real bootloader supply chain:** pin upstream versions, verify checksums/signatures, preserve licenses and provenance, and fail closed when bootloader installation is unavailable.
2. **Explicit image-mode decision:** make ISO file-copy versus raw DD mode clear, explain trade-offs, and retain a deliberate user override for hybrid images.
3. **Device-selection safeguards:** show model, serial/unique ID, bus type, size and removable status; keep non-removable USB HDDs opt-in; show the exact target in destructive confirmation.
4. **Write correctness:** enforce expanded-size bounds, robust partial-write handling, flush and read-back verification, and clear partial-failure reporting.
5. **Real media validation:** boot produced media in BIOS and UEFI virtual machines and on a physical-device test matrix; verify Secure Boot/UEFI:NTFS only when the actual chain is implemented.
6. **Diagnostics:** provide a persistent, exportable log with selected device identity, source image hash, command stages, errors and verification result.
7. **Localization and accessibility:** restore translations as a maintained feature or remove orphaned translation assets.
8. **OS-specific capability model:** disable unavailable filesystem/bootloader choices per host OS rather than silently substituting a different filesystem or relying on host tools without confirmation.

Do not copy Rufus source or binary assets without reviewing its GPL-3.0 licensing obligations and the licenses of bundled third-party components. Prefer documented upstream integration with pinned versions and appropriate notices.

## 5. Updated priority order

| Priority | Work item | Finding |
|---|---|---|
| P0 | Enforce expanded compressed-image size against target capacity | SB-09 |
| P0 | Replace fake/demo bootloader payloads and stop false success reporting | SB-11 |
| P0 | Harden ISO extraction path validation and recursive traversal | SB-10 |
| P0 | Remove unauthenticated noVNC exposure | SB-15 |
| P1 | Validate Windows/macOS opened-device identity before writes | SB-12 |
| P1 | Remove forceful QThread termination during disk operations | SB-13 |
| P1 | Resolve fixed X11 lock cleanup and concurrent sessions | SB-16 |
| P1 | Re-run packaging matrix and resolve USB hook if still failing | SB-17 |
| P2 | Reconcile README, localization and feature claims | SB-14 |
| P2 | Expand BIOS/UEFI and physical-hardware test matrix | SB-11, SB-12 |

The earlier SB-01 through SB-05 fixes should be retained and regression-tested; do not revert them. SB-06 should remain accurately described as source-manifest verification when available, with readability-only fallback explicitly labelled.

## 6. Validation boundary and source references

Current SmartBoot file revisions inspected in this comparison:
- src/imaging/writer.py — ee1d9e38f7b1ece05f2c088de8e81d217cd278bf
- src/imaging/device.py — 7717936729dc5bc41165049d0336db82da6e0036
- src/imaging/safety.py — c996117e9c0476414c1c076fc543cf5d2a39a017
- src/imaging/formatter.py — 4dd16e2897051b9794649a6bf2413e8ade21acec
- src/imaging/iso.py — 0263ee15a087af40160b0b8f974bc219d0e4ed61
- src/bootloader/installer.py — 235137053dcd6386fb6afc3659d11a14a49bb611
- src/gui/main_window.py — 45c328ba185860dd4a8e24c57277fe6a5827da6b
- server.mjs — 69144a73379db50d52636bb1e69df0048410f090
- res/freedos/build_dos.py — 3378fc89238abb3e2dfd682819d8827409bb1fa2
- res/uefi/build_uefi_ntfs.py — 68c68b10f0ed137dcd210ff5850b4b59aa18b081
- tests/test_smartboot.py — c973ebcbdaf8574f3360e250090eddebd7ff2832

Rufus source references:
- https://github.com/pbatard/rufus/blob/master/src/drive.c
- https://github.com/pbatard/rufus/blob/master/src/format.c
- https://github.com/pbatard/rufus/blob/master/src/iso.c
- https://github.com/pbatard/rufus/blob/master/src/badblocks.c
- https://github.com/pbatard/rufus/blob/master/src/syslinux.c
- https://github.com/pbatard/rufus/blob/master/README.md

**Final status:** Static comparative review only. No code fixes were made in this update. No physical media was written, no BIOS/UEFI VM boot test was run, and no CI/test suite was executed. Treat all new findings as requiring regression tests before release.
