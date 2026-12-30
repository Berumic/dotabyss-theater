param([string]$Game = 'D:\Games\dotabyss_x_cl')
$ErrorActionPreference='Stop'
$compiler = Get-ChildItem 'C:\Program Files\dotnet\sdk\*\Roslyn\bincore\csc.dll' | Sort-Object FullName -Descending | Select-Object -First 1
$refs = Get-ChildItem "$Game\dotnet\*.dll","$Game\BepInEx\core\*.dll","$Game\BepInEx\interop\*.dll" |
    Where-Object { $_.Name -notmatch '^(dobby|clretwrc|clrjit|coreclr|mscordaccore.*|mscordbi|hostpolicy|dbgshim|sos|msquic|mscorrc|.*\.Native.*)\.dll$' } |
    Sort-Object Name -Unique | ForEach-Object { "/r:$($_.FullName)" }
& dotnet $compiler.FullName /nologo /nostdlib /target:library /optimize "/out:$PSScriptRoot\TheaterBridge.dll" $refs "$PSScriptRoot\Bridge.cs"
exit $LASTEXITCODE
