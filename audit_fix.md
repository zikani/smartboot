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
