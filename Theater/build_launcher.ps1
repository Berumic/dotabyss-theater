$ErrorActionPreference = 'Stop'
$csc = 'C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if (-not (Test-Path $csc)) {
    throw "未找到 .NET Framework csc.exe: $csc"
}
$outExe = Join-Path (Split-Path $PSScriptRoot -Parent) '深渊剧场.exe'
& $csc /nologo /target:winexe /optimize /r:System.Windows.Forms.dll "/out:$outExe" "$PSScriptRoot\Launcher.cs"
exit $LASTEXITCODE
