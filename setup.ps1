# FireVision AI - complete setup for a Windows 10/11 64-bit PC (Windows PowerShell 5.1 or newer).
#
# Usage (in the project folder):   powershell -ExecutionPolicy Bypass -File .\setup.ps1
#   -NoStart    set everything up but do not start the application
#   -NoPause    do not wait for Enter at the end
#
# Installs only what is missing (Python 3.13, Visual C++ runtime, ODBC Driver 18, SQL Server 2022 Express), makes both
# virtual environments, creates .env, the database and its tables, checks everything, then runs start.ps1.
# Safe to run again at any time, also after an interrupted run: every step first looks at what is already there.
# It never deletes or changes an existing database, table, .env setting or secret, and never runs database\load.ps1.
# Running it accepts the licence terms of the Microsoft and Python installers it downloads.
#
# Administrator rights: run it as your normal user. Windows asks once (UAC), only when a program must be installed or the SQL
# Server service started. That part runs in a second window (-MachineSetup, internal), which never starts another one.
param(
    [switch]$NoStart,
    [switch]$NoPause,
    [switch]$MachineSetup,
    [string]$Need = '',
    [string]$SqlService = '',
    [string]$SqlAccount = ''
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'  # Windows PowerShell downloads many times slower with its progress bar
$Root = $PSScriptRoot
$Django = Join-Path $Root 'sentinel-django'
$AI = Join-Path $Root 'ai-service'
$Tools = Join-Path $Django 'tools'
$LogFolder = Join-Path $Root 'logs'
$MachineLog = Join-Path $LogFolder 'setup-machine.log'
$ExpressService = 'MSSQL$SQLEXPRESS'
$DefaultDriver = 'ODBC Driver 18 for SQL Server'

# Used when winget is missing or fails. Every download must carry a valid signature of the named publisher before it runs.
$PythonUrl = 'https://www.python.org/ftp/python/3.13.17/python-3.13.17-amd64.exe'
$VcUrl = 'https://aka.ms/vc14/vc_redist.x64.exe'
$OdbcUrl = 'https://go.microsoft.com/fwlink/?linkid=2378279'
$SqlUrl = 'https://download.microsoft.com/download/5/1/4/5145fe04-4d30-4b85-b0d1-39533663a2f1/SQL2022-SSEI-Expr.exe'

# ---------------------------------------------------------------- small helpers

function Write-Step([string]$Text) { Write-Host "`n== $Text" -ForegroundColor Cyan }
function Write-Ok([string]$Text) { Write-Host "[OK]  $Text" -ForegroundColor Green }
function Write-Note([string]$Text) { Write-Host "[..]  $Text" -ForegroundColor Yellow }

function Wait-Enter {
    if ($NoPause -or $MachineSetup -or [Console]::IsInputRedirected) { return }
    try { $null = Read-Host "`nPress Enter to close" } catch { }
}

function Stop-Setup([string]$Message) {
    Write-Host "`nERROR: $Message" -ForegroundColor Red
    if (-not $MachineSetup) { Write-Host "Nothing was deleted. Fix this, then run setup.ps1 again: it continues where it is needed." }
    Wait-Enter
    exit 1
}

# Runs a program and returns its exit code and output lines. Windows PowerShell turns a program's error output into a
# terminating error when $ErrorActionPreference is Stop, so that is switched off for the call.
function Invoke-Captured([string]$Program, [string[]]$Arguments) {
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $output = @(& $Program @Arguments 2>$null)
        return [pscustomobject]@{ Code = $LASTEXITCODE; Output = $output }
    } catch {
        return [pscustomobject]@{ Code = -1; Output = @() }
    } finally { $ErrorActionPreference = $previous }
}

# Runs a program with its output on the screen and returns only its exit code.
function Invoke-Shown([string]$Program, [string[]]$Arguments) {
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $Program @Arguments | Out-Host
        return $LASTEXITCODE
    } catch {
        Write-Host $_.Exception.Message -ForegroundColor Red
        return -1
    } finally { $ErrorActionPreference = $previous }
}

function Test-Administrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    return ([Security.Principal.WindowsPrincipal]$identity).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

# ---------------------------------------------------------------- installing: winget first, the publisher's download second

function Get-Winget {
    $command = Get-Command winget.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $command) { return $null }
    if ((Invoke-Captured $command.Source @('--version')).Code -ne 0) { return $null }
    return $command.Source
}

# True when winget reports success. The caller never relies on that: it looks for the installed program itself.
function Install-WithWinget([string]$Id, [string[]]$Extra = @()) {
    $winget = Get-Winget
    if (-not $winget) { Write-Note 'winget is not available on this PC.'; return $false }
    $arguments = @('install', '--id', $Id, '-e', '--source', 'winget', '--silent',
                   '--accept-package-agreements', '--accept-source-agreements') + $Extra
    $code = Invoke-Shown $winget $arguments
    if ($code -eq 0) { return $true }
    Write-Note ('winget did not finish {0} (code 0x{1:X8}).' -f $Id, $code)
    return $false
}

function Install-FromPublisher([string]$Name, [string]$Url, [string]$Publisher, [string]$Arguments) {
    Write-Note "Downloading $Name from its publisher..."
    $folder = Join-Path ([IO.Path]::GetTempPath()) ('FireVisionSetup-' + [guid]::NewGuid().ToString('N'))
    $null = New-Item -ItemType Directory -Path $folder
    try {
        $file = Join-Path $folder 'download.bin'
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        try {
            Invoke-WebRequest -Uri $Url -OutFile $file -UseBasicParsing
        } catch {
            Write-Note "The download failed: $($_.Exception.Message) Check the internet connection."
            return $false
        }
        # An .msi file starts with D0 CF, an .exe with 4D 5A. Anything else (an error page) is not run.
        $stream = [IO.File]::OpenRead($file)
        try { $first = $stream.ReadByte(); $second = $stream.ReadByte() } finally { $stream.Dispose() }
        if ($first -eq 0xD0 -and $second -eq 0xCF) { $kind = 'msi' }
        elseif ($first -eq 0x4D -and $second -eq 0x5A) { $kind = 'exe' }
        else { Write-Note 'The download is not an installer.'; return $false }
        $installer = Join-Path $folder "setup.$kind"
        Move-Item -LiteralPath $file -Destination $installer
        $signature = Get-AuthenticodeSignature -LiteralPath $installer
        if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notlike "*O=$Publisher*") {
            Write-Note "The download is not signed by $Publisher, so it was not run."
            return $false
        }
        if ($kind -eq 'msi') {
            $process = Start-Process -FilePath 'msiexec.exe' -ArgumentList "/i `"$installer`" $Arguments" -Wait -PassThru
        } else {
            $process = Start-Process -FilePath $installer -ArgumentList $Arguments -Wait -PassThru
        }
        if ($process.ExitCode -in 0, 3010) { return $true }
        Write-Note "The $Name installer ended with code $($process.ExitCode)."
        return $false
    } finally { Remove-Item -LiteralPath $folder -Recurse -Force -ErrorAction SilentlyContinue }
}

# ---------------------------------------------------------------- what is on this PC (only looks)

function Get-PythonCandidates {
    foreach ($hive in 'HKCU:', 'HKLM:') {
        foreach ($version in '3.13', '3.12', '3.14', '3.11', '3.10') {
            $key = "$hive\Software\Python\PythonCore\$version\InstallPath"
            if (Test-Path $key) {
                $path = (Get-ItemProperty $key).ExecutablePath
                if (-not $path) { $path = (Get-ItemProperty $key).'(default)'; if ($path) { $path = Join-Path $path 'python.exe' } }
                $path
            }
        }
    }
    foreach ($version in '313', '312', '314', '311', '310') {
        foreach ($base in "$env:LOCALAPPDATA\Programs\Python", $env:ProgramFiles) { "$base\Python$version\python.exe" }
    }
    $launcher = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($launcher) {
        # Only the list: "py -3.12" on a PC with the new Python install manager could download that version.
        (Invoke-Captured $launcher.Source @('-0p')).Output | Select-String '([A-Za-z]:\\.*python\.exe)' |
            ForEach-Object { $_.Matches[0].Groups[1].Value }
    }
    Get-Command python.exe -All -CommandType Application -ErrorAction SilentlyContinue | ForEach-Object { $_.Source }
}

# The best Python for the project: 3.13 when there is one, else 3.12, 3.14, 3.11, 3.10. Only standard 64-bit (x64) builds that
# really run: not the Microsoft Store placeholder, a 32-bit, ARM64 or free-threaded build, or some project's virtual environment.
function Get-CompatiblePython {
    $probe = "import sys, sysconfig; print('%d.%d' % sys.version_info[:2], sysconfig.get_platform(), sysconfig.get_config_var('Py_GIL_DISABLED') or 0, int(sys.prefix != sys.base_prefix))"
    $usable = @{}
    foreach ($candidate in (Get-PythonCandidates | Where-Object { $_ } | Select-Object -Unique)) {
        if (-not (Test-Path -LiteralPath $candidate)) { continue }
        $found = Invoke-Captured $candidate @('-c', $probe)
        if ($found.Code -ne 0 -or -not $found.Output.Count) { continue }
        $facts = "$($found.Output[-1])".Split(' ')
        if ($facts.Count -ge 4 -and $facts[1] -eq 'win-amd64' -and $facts[2] -eq '0' -and $facts[3] -eq '0' -and -not $usable[$facts[0]]) {
            $usable[$facts[0]] = $candidate
            if ($facts[0] -eq '3.13') { break }
        }
    }
    foreach ($version in '3.13', '3.12', '3.14', '3.11', '3.10') { if ($usable[$version]) { return $usable[$version] } }
    return $null
}

function Test-VcRuntime {
    $key = 'HKLM:\SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64'
    if (-not (Test-Path $key)) { return $false }
    $runtime = Get-ItemProperty $key
    # 14.34 is the oldest one the ODBC Driver 18 supports; a newer one is never replaced or upgraded.
    return ($runtime.Installed -eq 1 -and $runtime.Major -eq 14 -and $runtime.Minor -ge 34 -and
            (Test-Path "$env:SystemRoot\System32\vcruntime140_1.dll"))
}

function Test-OdbcDriver([string]$Name) {
    $key = "HKLM:\SOFTWARE\ODBC\ODBCINST.INI\$Name"
    if (-not (Test-Path $key)) { return $false }
    $file = (Get-ItemProperty $key).Driver
    return [bool]($file -and (Test-Path -LiteralPath ([Environment]::ExpandEnvironmentVariables($file))))
}

function Get-ServiceState([string]$Name) {
    $service = Get-Service -Name $Name -ErrorAction SilentlyContinue
    if ($service) { return "$($service.Status)" }
    return 'Missing'
}

# ---------------------------------------------------------------- the administrator part (-MachineSetup)

# Windows 11 reports the real sector size of some NVMe disks; above 4 KB no SQL Server version starts.
function Assert-SectorSize {
    $info = Invoke-Captured 'fsutil.exe' @('fsinfo', 'sectorinfo', $env:SystemDrive)
    $sizes = @($info.Output | Select-String 'PhysicalBytesPerSectorFor\w+\s*:\s*(\d+)' | ForEach-Object { [int]$_.Matches[0].Groups[1].Value })
    if (@($sizes | Where-Object { $_ -gt 4096 }).Count) {
        Stop-Setup ("This disk reports sectors larger than 4 KB, and SQL Server cannot start on it (a known Windows 11 / NVMe problem). " +
            "Microsoft's fix is one registry value and a restart. It changes a storage driver setting, so setup does not do it by itself. " +
            "In PowerShell as administrator:`n`n" +
            '  New-ItemProperty -Path "HKLM:\SYSTEM\CurrentControlSet\Services\stornvme\Parameters\Device" -Name "ForcedPhysicalSectorSizeInBytes" -PropertyType MultiString -Force -Value "* 4095"' +
            "`n`nThen restart the PC and run setup.ps1 again. Details: " +
            "https://learn.microsoft.com/troubleshoot/sql/database-engine/database-file-operations/troubleshoot-os-4kb-disk-sector-size")
    }
}

function Show-SqlSetupSummary {
    $summary = Join-Path $env:ProgramFiles 'Microsoft SQL Server\160\Setup Bootstrap\Log\Summary.txt'
    if (Test-Path -LiteralPath $summary) {
        Write-Host "From $summary :"
        Get-Content -LiteralPath $summary | Select-String 'Final result|Exit code|Exit message|Error description|requires a (computer )?restart' |
            Select-Object -First 10 | ForEach-Object { Write-Host "  $($_.Line.Trim())" }
    }
}

# Only for the instance this setup has just installed: when the administrator who approved it is somebody else, the person who
# runs FireVision gets a login that may create its own database (dbcreator), nothing more.
function Grant-SqlAccount([string]$Account) {
    if (-not $Account -or $Account -eq [Security.Principal.WindowsIdentity]::GetCurrent().Name) { return }
    $quoted = '[' + $Account.Replace(']', ']]') + ']'
    $literal = "N'" + $Account.Replace("'", "''") + "'"
    $connection = New-Object System.Data.SqlClient.SqlConnection 'Server=localhost\SQLEXPRESS;Database=master;Integrated Security=true;TrustServerCertificate=true;Connect Timeout=60'
    $connection.Open()
    try {
        $command = $connection.CreateCommand()
        $command.CommandText = "IF SUSER_ID($literal) IS NULL CREATE LOGIN $quoted FROM WINDOWS; ALTER SERVER ROLE [dbcreator] ADD MEMBER $quoted;"
        $null = $command.ExecuteNonQuery()
    } finally { $connection.Dispose() }
    Write-Ok "$Account may create databases on this new SQL Server."
}

function Install-SqlExpress {
    Assert-SectorSize
    $free = (New-Object IO.DriveInfo $env:SystemDrive).AvailableFreeSpace / 1GB
    if ($free -lt 7) { Stop-Setup ('SQL Server needs about 6 GB on {0}; only {1:N1} GB is free.' -f $env:SystemDrive, $free) }
    Write-Note 'Installing SQL Server 2022 Express. It downloads the installer first; nothing moves on the screen for several minutes, so please wait...'
    $null = Install-WithWinget 'Microsoft.SQLServer.2022.Express'
    if ((Get-ServiceState $ExpressService) -eq 'Missing') {
        $null = Install-FromPublisher 'SQL Server 2022 Express' $SqlUrl 'Microsoft Corporation' '/IACCEPTSQLSERVERLICENSETERMS /ENU /ACTION=Install /QUIET'
    }
    if ((Get-ServiceState $ExpressService) -eq 'Missing') {
        Show-SqlSetupSummary
        Stop-Setup 'SQL Server 2022 Express was not installed (the SQLEXPRESS instance is not there). If Windows is waiting for a restart, restart the PC first.'
    }
    Start-SqlService $ExpressService
    Grant-SqlAccount $SqlAccount
}

function Start-SqlService([string]$Name) {
    $service = Get-Service -Name $Name
    if ($service.StartType -eq 'Disabled') { Stop-Setup "The service $Name is disabled on this PC. Somebody chose that, so setup does not change it: enable it in services.msc." }
    if ($service.Status -ne 'Running') {
        if ($service.Status -ne 'StartPending') { try { Start-Service -Name $Name } catch { Write-Note $_.Exception.Message } }
        try { $service.WaitForStatus('Running', [TimeSpan]::FromSeconds(120)) } catch { }
    }
    if ((Get-ServiceState $Name) -ne 'Running') {
        Stop-Setup "The service $Name does not start. See the newest 'ERRORLOG' file under $env:ProgramFiles\Microsoft SQL Server\MSSQL*\MSSQL\Log."
    }
    Write-Ok "$Name is running."
}

# Reached only elevated. It installs, verifies and ends; it never asks for elevation, so there can be no loop.
function Invoke-MachineSetup {
    if (-not (Test-Administrator)) { Stop-Setup 'The administrator part did not get administrator rights.' }
    $items = $Need.Split(',')
    if ($items -contains 'vc') {
        Write-Step 'Microsoft Visual C++ runtime (x64)'
        if (-not (Test-VcRuntime)) { $null = Install-WithWinget 'Microsoft.VCRedist.2015+.x64' }
        if (-not (Test-VcRuntime)) { $null = Install-FromPublisher 'the Visual C++ runtime' $VcUrl 'Microsoft Corporation' '/install /quiet /norestart' }
        if (-not (Test-VcRuntime)) { Stop-Setup "The Visual C++ runtime was not installed. Install it from $VcUrl" }
        Write-Ok 'Visual C++ runtime installed.'
    }
    if ($items -contains 'odbc') {
        Write-Step $DefaultDriver
        if (-not (Test-OdbcDriver $DefaultDriver)) { $null = Install-WithWinget 'Microsoft.msodbcsql.18' }
        if (-not (Test-OdbcDriver $DefaultDriver)) {
            $null = Install-FromPublisher $DefaultDriver $OdbcUrl 'Microsoft Corporation' '/quiet /norestart IACCEPTMSODBCSQLLICENSETERMS=YES'
        }
        if (-not (Test-OdbcDriver $DefaultDriver)) {
            Stop-Setup "$DefaultDriver was not installed. Install the x64 version from https://learn.microsoft.com/sql/connect/odbc/download-odbc-driver-for-sql-server"
        }
        Write-Ok "$DefaultDriver installed."
    }
    if ($items -contains 'sql') {
        Write-Step 'SQL Server 2022 Express'
        if ((Get-ServiceState $ExpressService) -eq 'Missing') { Install-SqlExpress } else { Start-SqlService $ExpressService }
    }
    if ($items -contains 'service') {
        Write-Step "SQL Server service $SqlService"
        Start-SqlService $SqlService
    }
}

if ($MachineSetup) {
    $null = New-Item -ItemType Directory -Force -Path $LogFolder
    try { $null = Start-Transcript -Path $MachineLog -Force } catch { }
    try { Invoke-MachineSetup } catch { Stop-Setup $_.Exception.Message } finally { try { $null = Stop-Transcript } catch { } }
    exit 0
}

# ---------------------------------------------------------------- the steps of a normal run

function Get-MissingParts($Target) {
    $parts = @()
    if (-not (Test-VcRuntime)) { $parts += 'vc' }
    if ($Target.driver -eq $DefaultDriver -and -not (Test-OdbcDriver $DefaultDriver)) { $parts += 'odbc' }
    if ($Target.kind -eq 'service') {
        $state = Get-ServiceState $Target.service
        if ($state -eq 'Missing') { $parts += 'sql' } elseif ($state -ne 'Running') { $parts += 'service' }
    }
    return $parts
}

function Install-MachineParts([string[]]$Parts, $Target) {
    $account = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $script:Need = $Parts -join ','
    $script:SqlService = $Target.service
    $script:SqlAccount = $account
    if (Test-Administrator) { Invoke-MachineSetup; return }
    Write-Note 'Windows will now ask for administrator permission. Choose Yes. A second window does the installation.'
    $powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -MachineSetup -Need $script:Need -SqlService `"$($Target.service)`" -SqlAccount `"$account`""
    try {
        $process = Start-Process -FilePath $powershell -ArgumentList $arguments -Verb RunAs -Wait -PassThru
    } catch {
        Stop-Setup "Administrator permission was not given, so this could not be installed: $script:Need. Run setup.ps1 again and choose Yes, or ask the administrator of this PC."
    }
    if ($process.ExitCode) {
        if (Test-Path -LiteralPath $MachineLog) {
            Write-Host "`nLast lines of logs\setup-machine.log:"
            Get-Content -LiteralPath $MachineLog -Tail 25 | ForEach-Object { Write-Host "  $_" }
        }
        Stop-Setup 'The installation in the administrator window did not finish (see above).'
    }
}

function Initialize-Venv([string]$Name) {
    Write-Step "$Name\.venv"
    $folder = Join-Path $Root $Name
    $venv = Join-Path $folder '.venv'
    $venvPython = Join-Path $venv 'Scripts\python.exe'
    $requirements = Join-Path $folder 'requirements.txt'
    if (-not (Test-Path -LiteralPath $requirements)) { Stop-Setup "$Name\requirements.txt is missing." }

    $works = $false
    if (Test-Path -LiteralPath $venvPython) {
        $check = "import sys, sysconfig, pip; sys.exit(0 if (3, 10) <= sys.version_info[:2] <= (3, 14) and sysconfig.get_platform() == 'win-amd64' else 1)"
        $works = (Invoke-Captured $venvPython @('-c', $check)).Code -eq 0
    }
    if ($works) {
        Write-Ok 'The environment exists and works.'
    } else {
        # --clear empties only this .venv folder: one that was half made, copied from another PC, or lost its Python.
        if (Test-Path -LiteralPath $venv) { Write-Note 'The environment is unusable (interrupted, or copied from another PC): making it again.' }
        if ((Invoke-Shown $Python @('-m', 'venv', '--clear', $venv)) -ne 0 -or -not (Test-Path -LiteralPath $venvPython)) {
            Stop-Setup "Could not create $Name\.venv. Is FireVision still running (.\stop.ps1), the disk full, or the folder read-only?"
        }
        Write-Ok 'Environment created.'
    }

    $checker = Join-Path $Tools 'setup_check.py'
    if ((Invoke-Captured $Python @($checker, 'packages', $Name)).Code -eq 0) { Write-Ok 'All packages are installed and load.'; return }
    $pip = @('-m', 'pip', 'install', '--disable-pip-version-check', '--prefer-binary', '--retries', '10', '--timeout', '60', '-r', $requirements)
    Write-Note 'Installing the packages (needs the internet)...'
    if ((Invoke-Shown $venvPython $pip) -ne 0) {
        Stop-Setup "pip could not install $Name\requirements.txt (see above). Check the internet connection; packages already installed are kept."
    }
    if ((Invoke-Captured $Python @($checker, 'packages', $Name)).Code -ne 0) {
        Write-Note 'Some packages are damaged (an interrupted installation?): installing them again...'
        $null = Invoke-Shown $venvPython ($pip + @('--force-reinstall', '--no-cache-dir'))
        if ((Invoke-Shown $Python @($checker, 'packages', $Name)) -ne 0) { Stop-Setup "$Name packages do not work (see above)." }
    }
    Write-Ok 'All packages are installed and load.'
}

function Invoke-Setup {
    Write-Host "`n FIREVISION AI - SETUP" -ForegroundColor Green

    Write-Step 'Windows and project files'
    $checker = Join-Path $Tools 'setup_check.py'
    foreach ($path in $checker, (Join-Path $Tools 'provision.py'), (Join-Path $Tools 'control.py'), (Join-Path $Tools 'supervisor.py'),
                      (Join-Path $Django 'schema\sentinel.sql'), (Join-Path $AI 'models\models.json'), (Join-Path $Root 'start.ps1')) {
        if (-not (Test-Path -LiteralPath $path)) {
            Stop-Setup "$(Split-Path $path -Leaf) is missing ($path). Extract the whole project ZIP and run setup.ps1 from the project folder."
        }
    }
    if (-not [Environment]::Is64BitOperatingSystem -or $env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { Stop-Setup '64-bit (x64) Windows 10 or 11 is needed.' }
    if (-not [Environment]::Is64BitProcess) { Stop-Setup 'This is the 32-bit PowerShell. Open the normal "Windows PowerShell" and run setup.ps1 there.' }
    if ([Environment]::OSVersion.Version.Major -lt 10) { Stop-Setup 'Windows 10 or 11 is needed.' }
    Write-Ok 'Windows x64, project files complete.'

    Write-Step 'Python'
    $script:Python = Get-CompatiblePython
    if (-not $script:Python) {
        Write-Note 'No 64-bit Python 3.10 to 3.14 found: installing Python 3.13 for this user...'
        $null = Install-WithWinget 'Python.Python.3.13' @('--scope', 'user')
        $script:Python = Get-CompatiblePython
        if (-not $script:Python) {
            $null = Install-FromPublisher 'Python 3.13' $PythonUrl 'Python Software Foundation' '/quiet InstallAllUsers=0 PrependPath=1 Include_launcher=1 InstallLauncherAllUsers=0 Include_test=0'
            $script:Python = Get-CompatiblePython
        }
        if (-not $script:Python) { Stop-Setup 'Python 3.13 was not installed. Check the internet connection, or install the 64-bit Python 3.13 from https://www.python.org/downloads/windows/' }
    }
    Write-Ok "Python: $script:Python"

    Write-Step '.env'
    $provision = Join-Path $Tools 'provision.py'
    if ((Invoke-Shown $script:Python @($provision, 'env')) -ne 0) { Stop-Setup 'The .env file could not be prepared (see above).' }

    Write-Step 'Visual C++ runtime, ODBC driver, SQL Server'
    $answer = Invoke-Captured $script:Python @($provision, 'target')
    if ($answer.Code -ne 0) { Stop-Setup 'ConnectionStrings__Sentinel in .env could not be read.' }
    $target = $answer.Output[-1] | ConvertFrom-Json
    $parts = @(Get-MissingParts $target)
    if ($parts -contains 'sql' -and $target.service -ne $ExpressService) {
        $present = @(Get-Service -Name 'MSSQLSERVER', 'MSSQL$*' -ErrorAction SilentlyContinue | ForEach-Object { $_.Name }) -join ', '
        if (-not $present) { $present = 'none' }
        Stop-Setup ("ConnectionStrings__Sentinel in .env names the SQL Server instance '$($target.instance)', which is not on this PC (installed: $present). " +
            "Setup does not change your setting. Put the right instance after Server= in .env; with Server=localhost\SQLEXPRESS setup installs SQL Server Express itself.")
    }
    if ($target.driver -ne $DefaultDriver -and -not (Test-OdbcDriver $target.driver)) {
        Stop-Setup "SENTINEL_ODBC_DRIVER in .env names '$($target.driver)', which is not installed. Remove that line to use $DefaultDriver."
    }
    if ($parts.Count) {
        Write-Note "Needed: $($parts -join ', ')"
        Install-MachineParts $parts $target
        $parts = @(Get-MissingParts $target)  # looked at again, whatever the installers said
        if ($parts.Count) { Stop-Setup "Still missing after the installation: $($parts -join ', '). Restart the PC and run setup.ps1 again." }
    }
    Write-Ok 'Visual C++ runtime and ODBC driver are installed.'
    if ($target.kind -eq 'service') { Write-Ok "SQL Server service $($target.service) is running." }
    else { Write-Note "SQL Server ($($target.kind)) is not a service on this PC: it is checked by connecting to it." }

    Initialize-Venv 'sentinel-django'
    Initialize-Venv 'ai-service'

    Write-Step 'AI models'
    $person = Join-Path $AI 'models\yolox_tiny.onnx'
    if (-not (Test-Path -LiteralPath $person)) {
        Write-Note 'yolox_tiny.onnx is missing: downloading it (sha256-checked)...'
        $null = Invoke-Shown (Join-Path $AI '.venv\Scripts\python.exe') @((Join-Path $AI 'tools\download_models.py'))
    }
    Write-Ok 'The model files are verified in the final check.'

    Write-Step 'Database'
    if ((Invoke-Shown (Join-Path $Django '.venv\Scripts\python.exe') @($provision, 'database')) -ne 0) { Stop-Setup 'The database is not ready (see above).' }

    Write-Step 'Final check of everything'
    if ((Invoke-Shown $script:Python @($checker)) -ne 0) { Stop-Setup 'The final check found something to fix (see above). The application was not started.' }

    # A new Windows blocks .ps1 files. That is this PC's own security setting, so setup explains it and does not change it.
    $policy = @('MachinePolicy', 'UserPolicy', 'CurrentUser', 'LocalMachine' | ForEach-Object { Get-ExecutionPolicy -Scope $_ } | Where-Object { $_ -ne 'Undefined' })[0]
    $downloaded = Get-Item -LiteralPath (Join-Path $Root 'start.ps1') -Stream 'Zone.Identifier' -ErrorAction SilentlyContinue
    if (-not $policy -or $policy -in 'Restricted', 'AllSigned' -or ($policy -eq 'RemoteSigned' -and $downloaded)) {
        Write-Note 'This PC blocks PowerShell scripts, so .\start.ps1 alone will not run. Use these commands:'
        Write-Host '      powershell -ExecutionPolicy Bypass -File .\start.ps1'
        Write-Host '      powershell -ExecutionPolicy Bypass -File .\stop.ps1'
    }

    if ($NoStart) { Write-Ok 'Setup is complete. Start: .\start.ps1'; return }
    Write-Step 'Starting FireVision AI'
    & (Join-Path $Root 'start.ps1')
    if ($LASTEXITCODE -ne 0) { Stop-Setup 'Setup is complete, but the application did not start (see above).' }
    Write-Host "`nSetup is complete and FireVision AI is running." -ForegroundColor Green
}

$mutex = New-Object Threading.Mutex($false, 'Local\FireVisionSetup')
try { $alone = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $alone = $true }  # an earlier run was closed
if (-not $alone) { Stop-Setup 'setup.ps1 is already running in another window.' }
try { Invoke-Setup } catch { Stop-Setup "$($_.Exception.Message) (setup.ps1 line $($_.InvocationInfo.ScriptLineNumber))" } finally { $mutex.ReleaseMutex() }
Wait-Enter
exit 0
