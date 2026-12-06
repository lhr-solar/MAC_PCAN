# One-step install for Windows. Safe to run again (it updates in place).
#
#   setup.bat                 (or: powershell -ExecutionPolicy Bypass -File setup.ps1)
#   setup.bat -Uninstall
#   setup.bat -AddToPath      (add the commands to PATH without asking, e.g. in CI)
#
# Uses the Python launcher (py) or python on PATH, 3.9 or newer. To pick another: $env:PYTHON="C:\...\python.exe"
param([switch]$Uninstall, [switch]$AddToPath)
# Not "Stop": Windows PowerShell 5.1 turns any stderr line from pip into a fatal error when it's
# redirected. Native commands are checked through $LASTEXITCODE instead.
$ErrorActionPreference = "Continue"

$Here = $PSScriptRoot
$Venv = Join-Path $Here ".venv"
$Scripts = Join-Path $Venv "Scripts"
$Bin = Join-Path $HOME ".local\bin"
$Cmds = @("canui", "canrecv", "bustest")

function Say($msg) { Write-Host "== $msg" }
function Die($msg) { Write-Host "Error: $msg" -ForegroundColor Red; exit 1 }
function UserPath { [Environment]::GetEnvironmentVariable("Path", "User") }
function OnUserPath { ((UserPath) -split ";") -contains $Bin }

if ($Uninstall) {
    foreach ($c in $Cmds) {
        $shim = Join-Path $Bin "$c.cmd"
        if ((Test-Path $shim) -and ((Get-Content $shim -Raw) -like "*$Scripts*")) {
            Remove-Item $shim; Write-Host "removed $shim"
        }
    }
    if (Test-Path $Venv) { Remove-Item -Recurse -Force $Venv; Write-Host "removed $Venv" }
    exit 0
}

# ---- Python ------------------------------------------------------------------------------
if ($env:PYTHON) { $PyExe = $env:PYTHON; $PyArgs = @() }
elseif (Get-Command py -ErrorAction SilentlyContinue) { $PyExe = "py"; $PyArgs = @("-3") }
elseif (Get-Command python -ErrorAction SilentlyContinue) { $PyExe = "python"; $PyArgs = @() }
else { Die "Python not found. Install it from https://www.python.org/downloads/ and run this again." }

# The Microsoft Store placeholder 'python' only opens the Store, so check that a real one answers.
$ver = & $PyExe @PyArgs -c "import sys; print('%d.%d.%d' % sys.version_info[:3])" 2>$null
if ($LASTEXITCODE -ne 0 -or -not $ver) {
    Die "Python not found (only the Microsoft Store placeholder?). Install it from https://www.python.org/downloads/ and run this again."
}
if ([version]$ver -lt [version]"3.9") { Die "Python $ver is too old; need 3.9 or newer (https://www.python.org/downloads/)." }
Say "Using Python $ver"

# ---- virtual environment -----------------------------------------------------------------
$VenvPy = Join-Path $Scripts "python.exe"
$have = $null
if (Test-Path $VenvPy) { $have = & $VenvPy -c "import sys; print('%d.%d.%d' % sys.version_info[:3])" 2>$null }
if ($have -ne $ver) {
    if (Test-Path $Venv) { Say "Rebuilding .venv (was $(if ($have) { $have } else { 'broken' }))"; Remove-Item -Recurse -Force $Venv }
    & $PyExe @PyArgs -m venv $Venv
    if ($LASTEXITCODE -ne 0) { Die "could not create a virtual environment" }
}

Say "Installing (pyusb, libusb, cantools, python-can)"
$Log = Join-Path $Venv "install.log"
Set-Content -Path $Log -Value ""
function PipInstall {
    & $VenvPy -m pip install --disable-pip-version-check @args *>> $Log
    if ($LASTEXITCODE -ne 0) {
        Get-Content $Log -Tail 25
        Die "install failed (full log: $Log). Are you online?"
    }
}
PipInstall --upgrade pip
PipInstall --editable $Here

# ---- commands on PATH --------------------------------------------------------------------
New-Item -ItemType Directory -Force -Path $Bin | Out-Null
foreach ($c in $Cmds) {
    $exe = Join-Path $Scripts "$c.exe"
    Set-Content -Path (Join-Path $Bin "$c.cmd") -Value "@`"$exe`" %*" -Encoding ASCII
}
$added = $false
if (-not (OnUserPath)) {
    $ans = "n"                                   # nobody to ask (CI, piped input): leave PATH alone
    if ($AddToPath) { $ans = "y" }
    elseif (-not [Console]::IsInputRedirected) {
        $ans = Read-Host "Add $Bin to your PATH so 'canui' works in any terminal? [Y/n]"
    }
    if ($ans -notmatch "^[Nn]") {
        $p = UserPath
        $new = if ($p) { "$($p.TrimEnd(';'));$Bin" } else { $Bin }
        [Environment]::SetEnvironmentVariable("Path", $new, "User")
        $added = $true
        Write-Host "   added to your user PATH"
    }
}

# ---- check -------------------------------------------------------------------------------
$pcanBasic = Test-Path (Join-Path $env:WINDIR "System32\PCANBasic.dll")
Say "Looking for adapters"
& (Join-Path $Scripts "canrecv.exe") --list

Write-Host ""
Say "Done. Commands: canui (browser monitor), canrecv (command line), bustest (dev board test)"
if ($added) { Write-Host "   Open a new terminal window first (this one doesn't have the new PATH yet)." }
elseif (-not (OnUserPath)) { Write-Host "   $Bin isn't on your PATH, so run them as $Scripts\canui.exe etc." }
if (-not $pcanBasic) {
    Write-Host ""
    Write-Host "   PEAK's driver isn't installed. It's the easiest way to use the PCAN-USB on Windows:" -ForegroundColor Yellow
    Write-Host "   download the Windows device driver setup from https://www.peak-system.com (Support > Drivers)," -ForegroundColor Yellow
    Write-Host "   and the PCAN-Basic API if 'canrecv --list' still says it's missing." -ForegroundColor Yellow
}
Write-Host "   Try it without hardware:  canui --demo"
Write-Host "   With your board:          cd <folder with your .dbc files>; canui --bitrate 500k"
