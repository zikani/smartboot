<#
.SYNOPSIS
    Lists Windows processes locking a given drive letter prior to dismount/format.
#>
param(
    [Parameter(Mandatory = $true)]
    [string]$DriveLetter
)

$clean = $DriveLetter.TrimEnd(':').ToUpper()
Get-Process | ForEach-Object {
    try {
        $mods = $_.Modules | Where-Object { $_.FileName -like "${clean}:*" }
        if ($mods) {
            [PSCustomObject]@{
                Id   = $_.Id
                Name = $_.ProcessName
                Path = $mods[0].FileName
            }
        }
    } catch { }
} | ConvertTo-Json -Compress
