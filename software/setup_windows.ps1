<#
.SYNOPSIS
    Set up Squid on Windows 10/11: Git, Python 3.12, the repository, its Python packages and a desktop shortcut.

.DESCRIPTION
    Windows counterpart of setup_22.04.sh / setup_24.04.sh. Keep the pip package lists in sync with those
    scripts (tests/test_setup_scripts.py checks it).

    Packages are installed into Python 3.12 itself, not a virtual environment, so `py -3.12 main_hcs.py` runs
    Squid. It is meant for a fresh computer; any other Python already installed is left untouched.

    Run it from PowerShell (no administrator rights needed; installing Git or Python with winget may ask):
        powershell -ExecutionPolicy Bypass -File .\setup_windows.ps1
    Run as administrator to also install the camera drivers: the Daheng Galaxy camera SDK (downloaded, 127 MB)
    and the Toupcam USB camera driver.

.PARAMETER RepoPath
    Where the repository is cloned when the script is not run from inside a checkout. Default: Desktop\Squid.

.PARAMETER SkipDahengSdk
    Do not download and install the Daheng Galaxy camera SDK (for a microscope without Daheng cameras).
#>
param(
    [string]$RepoPath = (Join-Path ([Environment]::GetFolderPath("Desktop")) "Squid"),
    [switch]$SkipDahengSdk
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version 2.0

$SquidRepoUrl = "https://github.com/Cephla-Lab/Squid.git"
$PythonVersion = "3.12"

function Invoke-Native {
    # Run a program and stop the script if it fails (PowerShell does not do that for programs by itself).
    param([string]$Exe, [string[]]$Arguments)
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "'$Exe $($Arguments -join ' ')' failed with exit code $LASTEXITCODE"
    }
}

function Invoke-Quiet {
    # Run a program for its output, ignoring its stderr and exit code; the caller checks $LASTEXITCODE.
    # In Windows PowerShell 5.1 a program's redirected stderr is an error record, which "Stop" would turn into a
    # terminating error (e.g. `py -3.12` printing "No suitable Python runtime found"), so relax it here.
    param([string]$Exe, [string[]]$Arguments)
    $ErrorActionPreference = "Continue"
    & $Exe @Arguments 2>$null
}

function Update-SessionPath {
    # Pick up PATH changes made by an installer in this session.
    $machine = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $user = [Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = "$machine;$user"
}

function Install-WithWinget {
    param([string]$Id, [string]$What, [string]$ManualUrl, [string]$InstallerArgs = "")
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        throw "$What is not installed and winget is not available. Install it from $ManualUrl and run this script again."
    }
    Write-Host "Installing $What with winget..."
    $wingetArgs = @("install", "--id", $Id, "--exact", "--source", "winget",
        "--accept-package-agreements", "--accept-source-agreements")
    if ($InstallerArgs) { $wingetArgs += @("--override", $InstallerArgs) }
    Invoke-Native winget $wingetArgs
    Update-SessionPath
}

function Find-Git {
    $cmd = Get-Command git -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    foreach ($candidate in @("$env:ProgramFiles\Git\cmd\git.exe", "$env:LOCALAPPDATA\Programs\Git\cmd\git.exe")) {
        if (Test-Path $candidate) { return $candidate }
    }
    return $null
}

function Find-Python {
    # The full path of Python 3.12's python.exe, or $null. Tries the py launcher, then the usual install folders.
    if (Get-Command py -ErrorAction SilentlyContinue) {
        $exe = Invoke-Quiet py @("-$PythonVersion", "-c", "import sys; print(sys.executable)")
        if ($LASTEXITCODE -eq 0 -and $exe) { return ([string]$exe).Trim() }
    }
    $folder = "Python" + $PythonVersion.Replace(".", "")
    foreach ($candidate in @("$env:LOCALAPPDATA\Programs\Python\$folder\python.exe", "$env:ProgramFiles\$folder\python.exe")) {
        if (Test-Path $candidate) { return $candidate }
    }
    return $null
}

function Find-GalaxySdk {
    # The Daheng Galaxy SDK's 64-bit GxIAPI.dll, or $null. Looks in the folder its installer recorded (its uninstall
    # key, and GALAXY_IMAVISION_MER_SETUP_PATH, DAHENG_... in older versions, which points at its uninstaller),
    # then on the machine PATH, where control\gxipy finds it.
    $folders = @()
    foreach ($key in @("HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Galaxy SDK_is1",
            "HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\Galaxy SDK_is1")) {
        $entry = Get-ItemProperty -Path $key -ErrorAction SilentlyContinue
        if ($entry -and $entry.PSObject.Properties["InstallLocation"]) { $folders += "$(([string]$entry.InstallLocation).TrimEnd('\'))\APIDll\Win64" }
    }
    foreach ($name in @("GALAXY_IMAVISION_MER_SETUP_PATH", "DAHENG_IMAVISION_MER_SETUP_PATH")) {
        $uninstaller = [Environment]::GetEnvironmentVariable($name, "Machine")
        if ($uninstaller) { $folders += "$(Split-Path -Parent $uninstaller)\APIDll\Win64" }
    }
    $folders += ([string][Environment]::GetEnvironmentVariable("Path", "Machine")).Split(";")
    foreach ($folder in $folders) {
        # [IO.File]::Exists, unlike Test-Path, does not throw on a malformed PATH entry.
        if ($folder -and [IO.File]::Exists("$($folder.TrimEnd('\'))\GxIAPI.dll")) { return "$($folder.TrimEnd('\'))\GxIAPI.dll" }
    }
    return $null
}

function Get-VerifiedDownload {
    # Download the first of $Urls whose file has SHA-256 $Sha256 to $OutFile. Returns $true on success.
    param([string[]]$Urls, [string]$Sha256, [string]$OutFile)
    # Windows PowerShell 5.1 on an older .NET may not offer TLS 1.2 by default. Leave SystemDefault (0) alone: the
    # OS then picks, TLS 1.3 included, and or-ing Tls12 into it would allow TLS 1.2 only.
    if ([int][Net.ServicePointManager]::SecurityProtocol -ne 0) {
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    }
    # Invoke-WebRequest's progress bar slows a big download down a lot in Windows PowerShell 5.1.
    $ProgressPreference = "SilentlyContinue"
    foreach ($url in $Urls) {
        Write-Host "Downloading $url"
        try {
            Invoke-WebRequest -Uri $url -OutFile $OutFile -UseBasicParsing
        } catch {
            Write-Host "  failed ($($_.Exception.Message)); trying the next source."
            continue
        }
        $hash = (Get-FileHash -LiteralPath $OutFile -Algorithm SHA256).Hash
        if ($hash -eq $Sha256) {
            Write-Host "  SHA-256 matches."
            return $true
        }
        Write-Host "  its SHA-256 is $hash, not $Sha256 (an error page, or a different file); trying the next source."
        Remove-Item -LiteralPath $OutFile -Force
    }
    return $false
}

function Install-GalaxySdk {
    # Run the Galaxy SDK installer (Inno Setup) unattended and return its exit code: 0 done, 3010 done but Windows
    # wants a restart, 1 it did not start (it refuses to while a Galaxy SDK is installed).
    param([string]$Installer, [string]$LogFile)
    # /TASKS=desktopicon keeps its GalaxyView desktop icon and leaves out its other default task, "Enable NIC
    # JumboPacket", which changes the settings of every network adapter (only GigE cameras need it).
    $arguments = @("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-", "/TASKS=desktopicon",
        "/RESTARTEXITCODE=3010", "/LOG=`"$LogFile`"")
    $process = Start-Process -FilePath $Installer -ArgumentList $arguments -PassThru
    # Wait for the installer itself: Start-Process -Wait would also wait for any program it leaves running.
    $null = $process.Handle  # keeps ExitCode readable after the process exits
    $process.WaitForExit()
    return $process.ExitCode
}

function Update-SessionEnvironment {
    # Pick up what the Galaxy SDK installer set for the machine (GENICAM_GENTL64_PATH, GALAXY_*, PATH), so this
    # session and the programs it starts see it. Windows opened before the install still do not.
    $machine = [Environment]::GetEnvironmentVariables("Machine")
    foreach ($name in $machine.Keys) {
        if ($name -match '^(GENICAM_|GALAXY_)') { [Environment]::SetEnvironmentVariable($name, $machine[$name], "Process") }
    }
    Update-SessionPath
}

# --- Git and Python 3.12 -----------------------------------------------------------------------------------------
$Git = Find-Git
if (-not $Git) {
    Install-WithWinget "Git.Git" "Git" "https://git-scm.com/download/win"
    $Git = Find-Git
    if (-not $Git) { throw "Git was installed but cannot be found. Open a new PowerShell window and run this script again." }
}
Write-Host "Using Git: $Git"

$Python = Find-Python
if (-not $Python) {
    # python.org installer options: just for this user (no administrator rights), with the py launcher also
    # installed just for this user (its default, all users, needs administrator rights and a silent install can
    # skip it), and Python on PATH. The launcher runs the newest installed Python, so on a machine without
    # Python, or with only older ones, plain `py` then runs 3.12.
    Install-WithWinget "Python.Python.$PythonVersion" "Python $PythonVersion" "https://www.python.org/downloads/windows/" `
        "/quiet InstallAllUsers=0 Include_launcher=1 InstallLauncherAllUsers=0 PrependPath=1 Include_test=0"
    $Python = Find-Python
    if (-not $Python) { throw "Python $PythonVersion was installed but cannot be found. Open a new PowerShell window and run this script again." }
}
Write-Host "Using Python: $Python"

function Invoke-Pip {
    Invoke-Native $Python (@("-m", "pip") + $args)
}

# --- The repository ----------------------------------------------------------------------------------------------
# Make -RepoPath absolute (relative to the current folder) before anything changes the location; it may not exist yet.
$RepoPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($RepoPath)
# Run from inside a checkout (software\setup_windows.ps1), use that checkout; otherwise clone to -RepoPath.
if ($PSScriptRoot -and (Test-Path (Join-Path $PSScriptRoot "main_hcs.py"))) {
    $RepoPath = Split-Path -Parent $PSScriptRoot
    Write-Host "Using the repository this script is in: $RepoPath"
} elseif (Test-Path (Join-Path $RepoPath "software\main_hcs.py")) {
    Write-Host "Using the existing repository at $RepoPath"
} else {
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $RepoPath) | Out-Null
    Invoke-Native $Git @("clone", $SquidRepoUrl, $RepoPath)
}
$Software = Join-Path $RepoPath "software"
Set-Location $Software
New-Item -ItemType Directory -Force -Path (Join-Path $Software "cache") | Out-Null

# Squid needs machine_configs\illumination_channel_config.yaml, which is gitignored (each machine edits its own).
# Start from the example if it's missing; never overwrite an existing one.
$IlluminationConfig = Join-Path $Software "machine_configs\illumination_channel_config.yaml"
if (-not (Test-Path $IlluminationConfig)) {
    Copy-Item "$IlluminationConfig.example" $IlluminationConfig
    Write-Host "Created $IlluminationConfig from the example; check it matches this machine's hardware."
} else {
    Write-Host "Keeping the existing $IlluminationConfig"
}

# --- Python packages (keep in sync with setup_22.04.sh) -------------------------------------------------------
# Flags are quoted so PowerShell passes them on to pip instead of reading them as Invoke-Pip's own parameters.
Invoke-Pip install "--upgrade" pip

# See setup_22.04.sh for why each pin is there (napari/PyQt6 tested combination, mcp<2, no numpy<2).
Invoke-Pip install pyqtgraph qtpy pyserial pandas imageio crc==1.3.0 lxml numpy tifffile scipy pyreadline3
Invoke-Pip install opencv-python-headless opencv-contrib-python-headless
Invoke-Pip install "napari[pyqt6]==0.7.1" "PyQt6==6.11.0" "PyQt6-Qt6==6.11.2" "PyQt6-sip==13.12.0" scikit-image dask_image ome_zarr tensorstore pytest pytest-qt pytest-xvfb gitpython matplotlib pydantic_xml pyvisa pyvisa-py pyusb hidapi filelock lxml_html_clean psutil "mcp<2" ndv xarray

# Optional: PI V-308 / C-414 focus stage (USE_PI_FOCUS_STAGE).
try { Invoke-Pip install pipython } catch { Write-Warning "pipython install failed; continuing (only needed for USE_PI_FOCUS_STAGE)." }

# Fluidics library (RUN_FLUIDICS), the fluidics_v2 submodule. It declares PyQt5 as a dependency, so install it
# --no-deps to keep pip from adding PyQt5 next to PyQt6; its real runtime deps follow.
Invoke-Pip install cobs platformdirs ruamel.yaml pyyaml "pydantic>=2,<3"
try { Invoke-Pip install "--no-deps" "-e" fluidics_v2/software } catch { Write-Warning "fluidics library install failed; continuing (only needed for RUN_FLUIDICS)." }

# --- Toupcam USB camera driver (needs administrator rights) ----------------------------------------------------
# Squid loads toupcam.dll from the repository; Windows still needs the USB driver to see the camera.
$ToupcamInf = Join-Path $Software "drivers and libraries\toupcam\windows\drivers\usb\x64\toupcam.inf"
$IsAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if ($IsAdmin) {
    & pnputil /add-driver "$ToupcamInf" /install
    if ($LASTEXITCODE -ne 0) { Write-Warning "Installing the Toupcam USB driver failed (exit code $LASTEXITCODE)." }
} else {
    Write-Host "Not running as administrator, so the Toupcam USB driver was not installed. If this microscope has a"
    Write-Host "Toupcam camera, run in an administrator PowerShell:"
    Write-Host "    pnputil /add-driver `"$ToupcamInf`" /install"
}

# --- Daheng Galaxy camera SDK (needs administrator rights) -----------------------------------------------------
# Squid's Daheng camera support (control\gxipy; the laser autofocus camera and most main cameras) needs the Galaxy
# SDK: GxIAPI.dll on PATH, and GENICAM_GENTL64_PATH. Its installer is too big for the repository (127 MB), so it is
# downloaded from the first of these sources that works, and run only if its SHA-256 matches (it is not signed).
$GalaxySdkVersion = "2.3.2412.9241"
$GalaxySdkSha256 = "46ADD4C13E67A427B235B0206134B1408985F66C8B85E52FC8195F91DC5C4E84"
$GalaxySdkUrls = @(
    # A release asset of this repository (Daheng's license allows redistributing the SDK). Until that release
    # exists, this source fails and the next one is used.
    "https://github.com/Cephla-Lab/Squid/releases/download/daheng-galaxy-sdk-$GalaxySdkVersion/Galaxy_Windows_EN_32bits-64bits_$GalaxySdkVersion.exe",
    # The Google Drive folder README.md links to: the installer, then a byte-identical copy of it named .txt.
    # confirm=t skips the page Google shows instead of a file too big to scan for viruses.
    "https://drive.usercontent.google.com/download?id=1EaLCMzza9TQU4UEWAr2xm0264XeJ2vg4&export=download&confirm=t",
    "https://drive.usercontent.google.com/download?id=1ivpTa98h3rep0rr5lM7RwuQc--aKpfYt&export=download&confirm=t"
)
$GalaxySdkManualUrl = "https://drive.google.com/drive/folders/1wq0QocIqeD-ZyYgHUPIJ1efOPiPq-fom"
$GalaxyDll = Find-GalaxySdk
if ($GalaxyDll) {
    Write-Host "The Daheng Galaxy camera SDK is already installed ($GalaxyDll)."
} elseif ($SkipDahengSdk) {
    Write-Host "Not installing the Daheng Galaxy camera SDK (-SkipDahengSdk)."
} elseif (-not $IsAdmin) {
    Write-Host "Not running as administrator, so the Daheng Galaxy camera SDK was not installed. Most Squids have Daheng"
    Write-Host "cameras (the laser autofocus camera, and often the main camera); to download and install it, run this script"
    Write-Host "again from an administrator PowerShell."
} else {
    $GalaxyDir = Join-Path $env:TEMP "squid-galaxy-sdk"
    $GalaxyInstaller = Join-Path $GalaxyDir "Galaxy_Windows_EN_32bits-64bits_$GalaxySdkVersion.exe"
    $GalaxyLog = Join-Path $GalaxyDir "install.log"
    $GalaxyVerified = $false
    $GalaxyInstalled = $false
    # The rest of the setup does not need the SDK, so an error anywhere in this step (a temp folder that cannot be
    # written, an installer that antivirus locks or removes before it is hashed) only warns: the desktop shortcut and
    # the closing instructions still follow.
    try {
        New-Item -ItemType Directory -Force -Path $GalaxyDir | Out-Null
        if (-not (Get-VerifiedDownload $GalaxySdkUrls $GalaxySdkSha256 $GalaxyInstaller)) {
            Remove-Item -LiteralPath $GalaxyDir -Recurse -Force -ErrorAction SilentlyContinue
            Write-Warning "Could not download the Daheng Galaxy camera SDK. Install it by hand from $GalaxySdkManualUrl, then restart the computer."
        } else {
            $GalaxyVerified = $true
            Write-Host "Installing the Daheng Galaxy camera SDK $GalaxySdkVersion (a few minutes)..."
            try {
                $GalaxyExitCode = Install-GalaxySdk $GalaxyInstaller $GalaxyLog
            } catch {
                Write-Warning "Could not start the Galaxy SDK installer: $($_.Exception.Message)"
                $GalaxyExitCode = -1
            }
            if ($GalaxyExitCode -ne 0 -and $GalaxyExitCode -ne 3010) {
                if ($GalaxyExitCode -eq 1) {
                    Write-Warning "The Galaxy SDK installer did not start; it refuses to while another Galaxy SDK is installed. Uninstall that in Settings > Apps, then run this script again."
                }
                Write-Warning "Installing the Daheng Galaxy camera SDK failed (exit code $GalaxyExitCode); see $GalaxyLog. To install it by hand, run $GalaxyInstaller."
            } else {
                # From here on the SDK is installed, so running the installer again needs it uninstalled first.
                $GalaxyInstalled = $true
                if ($GalaxyExitCode -eq 3010) {
                    Write-Host "The Galaxy SDK installer finished (exit code 3010): restart the computer to finish installing it."
                } else {
                    Write-Host "The Galaxy SDK installer finished (exit code 0)."
                }
                # Check that Python can load the SDK the way Squid does, in a new process that has its environment.
                Update-SessionEnvironment
                $GalaxyDll = Find-GalaxySdk
                Invoke-Quiet $Python @("-c", "import control.gxipy") | Out-Null
                if ($GalaxyDll -and $LASTEXITCODE -eq 0) {
                    Write-Host "Installed the Daheng Galaxy camera SDK ($GalaxyDll)."
                    Remove-Item -LiteralPath $GalaxyDir -Recurse -Force -ErrorAction SilentlyContinue
                } else {
                    Write-Warning "The Daheng Galaxy camera SDK installer finished, but Python cannot load GxIAPI.dll; see $GalaxyLog. Restart the computer and try Squid; if it still fails, uninstall the Galaxy SDK in Settings > Apps, then run $GalaxyInstaller."
                }
                Write-Host "Installing its driver restarts the USB cameras. If a Daheng camera is not found, plug it into a USB 3 port"
                Write-Host "(blue, or marked SS) and check that GalaxyView sees it. Start Squid from a new PowerShell window or the desktop"
                Write-Host "shortcut: windows opened before the install do not see the SDK."
            }
        }
    } catch {
        # Keep $GalaxyDir: a verified installer in it can be run by hand.
        Write-Warning "Installing the Daheng Galaxy camera SDK stopped: $($_.Exception.Message)"
        if ($GalaxyInstalled) {
            Write-Warning "The installer itself finished. Restart the computer and try Squid; if it still fails, uninstall the Galaxy SDK in Settings > Apps, then run $GalaxyInstaller."
        } elseif ($GalaxyVerified -and (Test-Path -LiteralPath $GalaxyInstaller)) {
            Write-Warning "To install it by hand, run $GalaxyInstaller, then restart the computer."
        } else {
            Write-Warning "Install it by hand from $GalaxySdkManualUrl, then restart the computer."
        }
    }
}

# --- Desktop shortcut --------------------------------------------------------------------------------------------
# python.exe rather than pythonw.exe: the console window shows Squid's log, as the Linux shortcut's terminal does.
$Shortcut = Join-Path ([Environment]::GetFolderPath("Desktop")) "Squid.lnk"
$Link = (New-Object -ComObject WScript.Shell).CreateShortcut($Shortcut)
$Link.TargetPath = $Python
$Link.Arguments = "`"$(Join-Path $Software 'main_hcs.py')`""
$Link.WorkingDirectory = $Software
$Link.IconLocation = Join-Path $Software "icon\cephla_logo.ico"
$Link.Save()
Write-Host "Desktop shortcut created at: $Shortcut"

# Report which Python a plain `py` runs: it is the newest installed one, unless PY_PYTHON or py.ini says otherwise.
$DefaultPy = $null
if (Get-Command py -ErrorAction SilentlyContinue) {
    $DefaultPy = Invoke-Quiet py @("-c", "import sys; print(sys.executable)")
    if ($LASTEXITCODE -ne 0 -or -not $DefaultPy) { $DefaultPy = $null } else { $DefaultPy = ([string]$DefaultPy).Trim() }
}
$RunCommand = "py -$PythonVersion"
if ($DefaultPy -and ((Resolve-Path $DefaultPy).Path -eq (Resolve-Path $Python).Path)) {
    $RunCommand = "py"
    Write-Host "py runs Python $PythonVersion ($Python)."
} elseif ($DefaultPy) {
    Write-Warning "py runs $DefaultPy, not Python $PythonVersion (a newer Python, or PY_PYTHON / py.ini). Start Squid with: py -$PythonVersion main_hcs.py"
} else {
    # PowerShell runs a quoted path only after the call operator &.
    Write-Warning "The py launcher is not available; start Squid with: & `"$Python`" main_hcs.py"
    $RunCommand = "& `"$Python`""
}

Write-Host ""
Write-Host "Done. Before the first start:"
Write-Host "  1. Copy this microscope's configuration_*.ini from $Software\configurations into $Software."
Write-Host "  2. Make sure this microscope's camera drivers are installed (Daheng and Toupcam: run this script as administrator;"
Write-Host "     other cameras: see README.md), then restart the computer."
Write-Host "To try Squid without hardware: $RunCommand main_hcs.py --simulation (from $Software)"
