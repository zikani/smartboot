# SmartBoot MBR Boot Assets

Place custom 440-byte raw x86 bootstrap payloads here (`mbr.bin`).
When present, `BootloaderInstaller` writes `mbr.bin` directly into bytes `0..439` of the target device's MBR while preserving the existing partition table (`446..509`) and `0x55AA` signature (`510..511`).
