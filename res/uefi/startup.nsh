@echo -off
echo SmartBoot UEFI Shell fallback initialized.
for %d in fs0 fs1 fs2 fs3
  if exist %d:\efi\boot\bootx64.efi then
    %d:\efi\boot\bootx64.efi
  endif
endfor
