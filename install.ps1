<#
.SYNOPSIS
llmanifold installer for Windows.

.DESCRIPTION
Installs llmanifold into a private Python environment for this user, adds the
`llmanifold` command and a Start Menu shortcut, and starts it with its tray icon.
The first start opens the Setup page, which finds the agent CLIs on this computer
(Claude Code, Codex, OpenCode) and adds their models. No administrator rights.

Run it again to upgrade: the config and data are never overwritten.

    irm https://raw.githubusercontent.com/Bake-Ware/llmanifold/main/install.ps1 | iex

It installs to %LOCALAPPDATA%\llmanifold; llmanifold itself keeps its config in
%APPDATA%\llmanifold\config.yaml and its data in %LOCALAPPDATA%\llmanifold\data.

Each option is a parameter when the script is run from a file, or an environment
variable when it is piped to iex.

.PARAMETER Ref
Branch, tag or commit to install ($env:LLMANIFOLD_REF, default main).

.PARAMETER Source
Install from a local checkout instead of GitHub ($env:LLMANIFOLD_SOURCE).

.PARAMETER Prefix
Where to install ($env:LLMANIFOLD_PREFIX, default %LOCALAPPDATA%\llmanifold).

.PARAMETER Autostart
Also start llmanifold each time you sign in ($env:LLMANIFOLD_AUTOSTART=1). The Setup
page and the tray menu can switch this later.

.PARAMETER NoStart
Don't start it now ($env:LLMANIFOLD_NO_START=1).

.PARAMETER NoShortcuts
Skip the Start Menu shortcut and leave PATH alone ($env:LLMANIFOLD_NO_SHORTCUTS=1).

.PARAMETER Uninstall
Remove the program, its shortcut and its PATH entry. Config and data are kept.
#>
param(
    [string]$Ref = $env:LLMANIFOLD_REF,
    [string]$Source = $env:LLMANIFOLD_SOURCE,
    [string]$Prefix = $env:LLMANIFOLD_PREFIX,
    [switch]$Autostart,
    [switch]$NoStart,
    [switch]$NoShortcuts,
    [switch]$Uninstall
)

$ErrorActionPreference = 'Stop'
$Repo = 'https://github.com/Bake-Ware/llmanifold'
if (-not $Ref) { $Ref = 'main' }
if (-not $Prefix) { $Prefix = Join-Path $env:LOCALAPPDATA 'llmanifold' }
if ($env:LLMANIFOLD_AUTOSTART) { $Autostart = $true }
if ($env:LLMANIFOLD_NO_START) { $NoStart = $true }
if ($env:LLMANIFOLD_NO_SHORTCUTS) { $NoShortcuts = $true }

$Venv = Join-Path $Prefix 'venv'
$Bin = Join-Path $Prefix 'bin'
$Py = Join-Path $Venv 'Scripts\python.exe'
$Exe = Join-Path $Venv 'Scripts\llmanifold.exe'
$ExeW = Join-Path $Venv 'Scripts\llmanifoldw.exe'
$Shortcut = Join-Path ([Environment]::GetFolderPath('Programs')) 'llmanifold.lnk'
$RunKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'

function Say([string]$Text) { Write-Host $Text }
function Die([string]$Text) { throw "install.ps1: $Text" }     # not exit: piped to iex, that would close the window

function Stop-Running {
    # pip can't replace a program that is running, and an uninstall can't remove one
    $mine = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
        Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith("$Venv\", [StringComparison]::OrdinalIgnoreCase) }
    if (-not $mine) { return $false }
    Say 'Stopping the running llmanifold'
    $mine | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Seconds 1
    return $true
}

function Get-UserPath {      # as it is written, with any %VAR% in it left alone
    (Get-Item 'HKCU:\Environment').GetValue('Path', '', 'DoNotExpandEnvironmentNames')
}

function Set-OnPath([bool]$On) {
    $parts = @((Get-UserPath) -split ';' | Where-Object { $_ -and ($_.TrimEnd('\') -ne $Bin.TrimEnd('\')) })
    if ($On) { $parts += $Bin }
    Set-ItemProperty -Path 'HKCU:\Environment' -Name 'Path' -Value ($parts -join ';') -Type ExpandString
    # setting a variable this way is what tells running programs that the environment changed
    [Environment]::SetEnvironmentVariable('LLMANIFOLD_PATH_CHANGED', $null, 'User')
}

if ($Uninstall) {
    [void](Stop-Running)
    # only what points at this install: another copy may have its own
    $run = (Get-ItemProperty -Path $RunKey -ErrorAction SilentlyContinue).llmanifold
    if ($run -and $run.ToLower().Contains("$Venv\".ToLower())) {
        Remove-ItemProperty -Path $RunKey -Name 'llmanifold' -ErrorAction SilentlyContinue
    }
    if (Test-Path $Shortcut) {
        $target = (New-Object -ComObject WScript.Shell).CreateShortcut($Shortcut).TargetPath
        if ($target -and $target.ToLower().StartsWith("$Venv\".ToLower())) { Remove-Item $Shortcut -Force }
    }
    if (((Get-UserPath) -split ';') -contains $Bin) { Set-OnPath $false }
    foreach ($dir in @($Venv, $Bin)) {
        if (Test-Path $dir) { Remove-Item $dir -Recurse -Force }
    }
    $icon = Join-Path $Prefix 'llmanifold.ico'
    if (Test-Path $icon) { Remove-Item $icon -Force }
    Say "llmanifold removed. Kept: $(Join-Path $env:APPDATA 'llmanifold') and $(Join-Path $Prefix 'data')"
    return
}

# ---- python 3.11+ (or uv, which brings its own)
function Test-Python([string]$Command, [string[]]$Arguments) {
    try {
        & $Command @Arguments -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>$null
        return $LASTEXITCODE -eq 0
    } catch { return $false }
}

$Upgrade = Test-Path $Exe
$WasRunning = $false
if ($Upgrade) { $WasRunning = Stop-Running }

Say "Installing llmanifold into $Venv"
New-Item -ItemType Directory -Force -Path $Prefix | Out-Null
$uv = Get-Command uv -ErrorAction SilentlyContinue
if (-not (Test-Path $Py)) {
    $made = $false
    foreach ($try in @(@('py', '-3'), @('python'), @('python3'))) {
        $cmd = $try[0]
        $pre = @($try | Select-Object -Skip 1)
        if ((Get-Command $cmd -ErrorAction SilentlyContinue) -and (Test-Python $cmd $pre)) {
            & $cmd @pre -m venv $Venv
            if ($LASTEXITCODE -eq 0) { $made = $true; break }
        }
    }
    if (-not $made -and $uv) {
        & $uv.Source venv --quiet --seed --python 3.12 $Venv
        $made = ($LASTEXITCODE -eq 0)
    }
    if (-not $made) {
        Die 'Python 3.11 or newer is required. Install it with: winget install Python.Python.3.12'
    }
}

# ---- package (with the tray app)
if ($Source) {
    if (-not (Test-Path (Join-Path $Source 'pyproject.toml'))) { Die "$Source is not a llmanifold checkout" }
    $Spec = "$((Resolve-Path $Source).Path)[tray]"
} else {
    # a source archive, so git isn't needed
    $Spec = "llmanifold[tray] @ $Repo/archive/$Ref.zip"
}
& $Py -m pip install --quiet --disable-pip-version-check --upgrade pip
& $Py -m pip install --quiet --disable-pip-version-check --upgrade $Spec
$ok = $LASTEXITCODE -eq 0
if ($ok -and $Upgrade) {      # pip leaves an install of the same version number as it is, even when the code differs
    & $Py -m pip install --quiet --disable-pip-version-check --force-reinstall --no-deps $Spec
    $ok = $LASTEXITCODE -eq 0
}
if (-not $ok) {
    if ($WasRunning -and (Test-Path $ExeW)) { Start-Process -FilePath $ExeW }      # the old version, still there
    Die 'the install failed (see the messages above)'
}
$Version = (& $Exe --version)

# ---- the command, and a Start Menu shortcut
$Icon = Join-Path $Prefix 'llmanifold.ico'
& $Py -c 'import sys; from llmanifold import icon; icon.write_ico(sys.argv[1])' $Icon
if (-not $NoShortcuts) {
    New-Item -ItemType Directory -Force -Path $Bin | Out-Null
    # shims, so the environment's own python and pip stay off PATH
    Set-Content -Path (Join-Path $Bin 'llmanifold.cmd') -Encoding Oem -Value "@`"$Exe`" %*"
    Set-Content -Path (Join-Path $Bin 'llmanifoldw.cmd') -Encoding Oem -Value "@start `"`" `"$ExeW`" %*"
    $OnPath = ((Get-UserPath) -split ';') -contains $Bin
    if (-not $OnPath) { Set-OnPath $true }
    $link = (New-Object -ComObject WScript.Shell).CreateShortcut($Shortcut)
    $link.TargetPath = $ExeW
    $link.WorkingDirectory = $Prefix
    $link.Description = 'llmanifold: one front door for many LLM endpoints'
    if (Test-Path $Icon) { $link.IconLocation = $Icon }
    $link.Save()
}

if ($Autostart) {
    & $Py -c 'from llmanifold import host; host.set_autostart(True)'
}

# ---- start it: the tray icon appears, and a first start opens the Setup page
$Started = $false
if (-not $NoStart) {
    Start-Process -FilePath $ExeW
    $Started = $true
}

Say ''
Say "$Version installed."
Say "  program    $Venv"
Say "  config     $(Join-Path $env:APPDATA 'llmanifold\config.yaml')  (written on the first start)"
if (-not $NoShortcuts) {
    Say "  command    llmanifold  (in $Bin)"
    if (-not $OnPath) { Say '             open a new terminal for PATH to pick it up' }
}
if ($Started) {
    Say 'Running: look for the llmanifold icon by the clock (it may be under the ^ arrow).'
    Say 'The dashboard is at http://127.0.0.1:1240 and the API at http://127.0.0.1:1234/v1'
    if (-not $Upgrade) { Say 'The Setup page opens in your browser: tick the models to add.' }
} elseif ($NoShortcuts) {
    Say "Start it with: $ExeW"
} else {
    Say 'Start it from the Start Menu, or with: llmanifold tray'
}
if (-not $Autostart) {
    Say 'To start it each time you sign in, switch that on in the Setup page or the tray menu.'
}
