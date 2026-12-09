# SmartBoot — Audit Fix Plan

**Audit baseline:** `main` at `14c82fc0b19c60fc0209799f06e49e0aad64addb` (8 Dec 2026)  
**Document status:** Safety-critical remediation plan.  
**Scope:** Target-device protection, raw writing, Linux formatting, subprocess cancellation, verification and packaging.

## Executive summary

The latest Windows and Ubuntu test jobs passed, but both packaging jobs failed. The previously retrieved packaging logs identified a PyInstaller hook import failure involving the `usb` module. The most important product risk is the system-disk protection strategy: hard-coded device names are not sufficient to identify the disk containing the running operating system.

Do not expand destructive disk-writing features until target identification and command-result handling are corrected.

## Findings and remediation

### SB-01 — System-disk protection relies on hard-coded device names

**Severity:** Critical  
**Primary files:** `src/imaging/writer.py`, `src/imaging/device.py`, `src/usb/devices.py`  
**Evidence:** The inspected protection logic recognises a small fixed set of identifiers such as `/dev/sda`, `/dev/disk0` and `PhysicalDrive0`.

**Risk:** System disks can have other names, including NVMe, MMC, secondary-numbered physical drives and platform-specific device paths. A fixed-name check can fail to recognise the active system disk.

**Fix**
1. Build a platform-specific system/boot-device resolver.
2. Resolve the OS root, boot, EFI and critical mounted volumes to their parent physical devices.
3. Resolve the selected target to a canonical device identity.
4. Compare identities, not just display names or path suffixes.
5. Revalidate immediately before opening the device for writing.
6. Refuse ambiguous, unresolved or changing device identities.
7. Keep removable-device detection separate from system-device protection.

**Acceptance tests**
- Linux fixtures for SATA, NVMe, MMC, USB and multi-disk root layouts.
- Windows fixtures for system volume on non-zero physical disk numbers.
- macOS fixtures if macOS support is retained.
- Device replacement/path-change between selection and write is rejected.
- Unknown system-device resolution fails closed.

### SB-02 — Destructive command return codes are not checked consistently

**Severity:** Critical  
**Primary files:** `src/imaging/formatter.py`, `src/imaging/device.py`  
**Evidence:** Several inspected Linux commands, including `wipefs`, some `parted` partition/flag operations and `partprobe`, are invoked without consistently validating their exit status. The raw-device path also invokes `wipefs -a` without checking its result.

**Risk:** A later formatting step may run against a stale or partially modified partition layout. The UI can report success despite a failed preparatory operation.

**Fix**
1. Centralise command execution in a helper that checks exit status, captures bounded output and enforces timeouts.
2. Mark every command as read-only or destructive.
3. Stop immediately on failed destructive prerequisites.
4. Re-read the partition table after changes and verify the expected layout.
5. Return structured partial-failure details; never report full success if any required step failed.
6. Avoid shell-string construction; pass argument arrays.

**Acceptance tests**
- Inject failure at every command boundary.
- Assert no subsequent destructive command runs after a prerequisite fails.
- Verify error output is surfaced without leaking sensitive paths unnecessarily.
- Confirm the final result cannot be success after a failed required command.

### SB-03 — Cancellation does not interrupt every blocking subprocess

**Severity:** High  
**Primary files:** `src/imaging/writer.py`, `src/imaging/formatter.py`, GUI worker/elevation code  
**Evidence:** Some operations use blocking subprocess calls while cancellation is checked outside the running child process.

**Fix**
1. Track child process handles for every long-running operation.
2. Use bounded `Popen` supervision rather than uninterruptible blocking calls where cancellation is required.
3. On cancellation, terminate the child, wait for a grace period, then kill if necessary.
4. Reconcile device state after cancellation; do not assume the operation was rolled back.
5. Report whether the target may be partially written.
6. Ensure cleanup runs in `finally` paths.

**Acceptance tests**
- Cancel during download, extraction, partition creation and image application.
- Verify child processes exit and the worker reports cancelled/partial accurately.
- Verify the UI remains responsive.
- Verify cancellation never produces a false success result.

### SB-04 — Tree verification does not establish equality with the source

**Severity:** High  
**Primary file:** `src/imaging/writer.py` — `verify_written_tree()`  
**Evidence:** The inspected tree verification reads destination files and computes hashes, but does not compare each destination hash with an authoritative source hash or manifest.

**Fix**
1. Build a source manifest before writing, containing relative path, size and SHA-256.
2. Verify destination file path, size and SHA-256 against that manifest.
3. Reject missing, extra or modified files according to the chosen copy policy.
4. Keep raw byte-for-byte verification as a separate, stronger mode.
5. Clearly distinguish read-back verification from source-equivalence verification.

**Acceptance tests**
- Alter, omit and add destination files; verification must fail.
- Test large files and interrupted reads.
- Verify symlink and path traversal handling.

### SB-05 — PyInstaller packaging fails on both supported CI platforms

**Severity:** High  
**Evidence:** Latest test jobs pass on Windows and Ubuntu, but both packaging jobs fail at “Package SmartBoot executable”. The previously retrieved logs identify `ImportErrorWhenRunningHook` for `__PyInstaller_hooks_0_usb` from the contributed `hook-usb.py`.

**Fix**
1. Reproduce packaging in a clean environment matching CI.
2. Inspect PyInstaller, pyinstaller-hooks-contrib and usb dependency versions.
3. Decide whether the hook is needed; if not, exclude the unnecessary hook/module safely.
4. If needed, pin compatible versions and include the required hidden imports/data.
5. Test the frozen executable on clean Windows and Ubuntu runners.
6. Do not mark release as successful until the packaged binary starts and performs a non-destructive device-discovery smoke test.

**Acceptance tests**
- Both packaging jobs produce artifacts.
- Frozen application starts on clean runners.
- USB discovery works in the packaged application.
- Release artifact checksums and metadata are generated consistently.

## Implementation order

1. **P0:** SB-01 system-device identification and fail-closed behaviour.
2. **P0:** SB-02 checked destructive command execution.
3. **P1:** SB-03 subprocess cancellation and truthful partial-state reporting.
4. **P1:** SB-05 packaging repair.
5. **P2:** SB-04 source-to-destination verification.

## Release gate

- [ ] System disk cannot be selected through normal destructive workflow.
- [ ] Ambiguous target identity fails closed.
- [ ] Every required destructive command checks its exit code.
- [ ] Cancellation and partial-write states are explicit.
- [ ] Tests pass on supported platforms.
- [ ] Windows and Linux frozen builds pass smoke tests.
- [ ] Documentation matches actual platform support; macOS must not be advertised unless tested and packaged.

**Audit limitation:** No physical USB device was written during this audit. The plan is based on source inspection and CI evidence, not hardware validation.
