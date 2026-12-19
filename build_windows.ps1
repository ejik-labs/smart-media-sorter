param(
    [switch]$Clean
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

if ($Clean) {
    Remove-Item -Recurse -Force build, release -ErrorAction SilentlyContinue
}

python -c "import PyInstaller" 2>$null
if ($LASTEXITCODE -ne 0) {
    python -m pip install pyinstaller
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

python -m PyInstaller --noconfirm --clean --distpath release SmartMediaSorter.spec
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$Version = python -c "from photosort import __version__; print(__version__)"
$Archive = "release\SmartMediaSorter-$Version-windows-x64.zip"
Remove-Item $Archive -Force -ErrorAction SilentlyContinue
$Stage = "release\SmartMediaSorter-$Version-windows-x64"
Remove-Item -Recurse -Force $Stage -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Path $Stage | Out-Null
Copy-Item "release\SmartMediaSorter.exe", LICENSE, README.md -Destination $Stage
Compress-Archive -Path "$Stage\*" -DestinationPath $Archive
Remove-Item -Recurse -Force $Stage

Write-Host "Built: release\SmartMediaSorter.exe"
Write-Host "Built: $Archive"
